package com.quant.terminal

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.os.Build
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat
import java.net.URI
import java.security.MessageDigest
import java.security.SecureRandom
import java.util.Locale

data class PendingReceiptRecord(
    val dedupeKey: String,
    val revision: Int,
    val evidenceId: String,
)

data class UnifiedPushStatusSnapshot(
    val registered: Boolean,
    val status: String,
    val installationId: String,
    val distributor: String?,
    val endpointHash: String?,
    val endpointRedacted: String?,
    val tokenPrefix: String?,
    val permissionGranted: Boolean,
    val lastError: String?,
    val lastReceiptMs: Long,
    val updatedMs: Long,
    val pendingReconcileCount: Int,
)

/**
 * Persistence and pure validation helpers for UnifiedPush registration state,
 * idempotent duplicate suppression, and pending-receipt tracking.
 *
 * Security invariant: raw UnifiedPush endpoint URLs and tokens are kept strictly in
 * MODE_PRIVATE SharedPreferences and are NEVER written to Logcat or returned to UI.
 */
object QuantUnifiedPushState {
    const val PREFS_NAME = "QuantUnifiedPushState"
    const val STATUS_UNREGISTERED = "UNREGISTERED"
    const val STATUS_PENDING = "PENDING"
    const val STATUS_REGISTERED = "REGISTERED"
    const val STATUS_REGISTRATION_FAILED = "REGISTRATION_FAILED"
    const val MAX_SEEN_ENTRIES = 256
    const val MAX_PENDING_ENTRIES = 128

    private const val KEY_INSTALLATION_ID = "installation_id"
    private const val KEY_INSTANCE_TOKEN = "instance_token"
    private const val KEY_DISTRIBUTOR = "distributor"
    private const val KEY_ENDPOINT_URL = "endpoint_url"
    private const val KEY_ENDPOINT_HASH = "endpoint_sha256"
    private const val KEY_ENDPOINT_REDACTED = "endpoint_redacted"
    private const val KEY_STATUS = "registration_status"
    private const val KEY_UPDATED_MS = "updated_ms"
    private const val KEY_LAST_ERROR = "last_error"
    private const val KEY_LAST_RECEIPT_MS = "last_receipt_ms"
    private const val KEY_PERMISSION_GRANTED = "last_permission_granted"
    private const val KEY_SEEN_DELIVERIES = "seen_deliveries"
    private const val KEY_PENDING_RECEIPTS = "pending_receipts"
    private const val KEY_REMOTE_PENDING_COUNT = "remote_pending_reconcile_count"

    private val LOOPBACK_HOSTS = setOf("127.0.0.1", "localhost", "::1", "[::1]")
    private val SECURE_RANDOM = SecureRandom()

    fun sha256Hex(value: String): String {
        val digest = MessageDigest.getInstance("SHA-256").digest(value.toByteArray(Charsets.UTF_8))
        val sb = StringBuilder(digest.size * 2)
        for (b in digest) {
            sb.append(String.format(Locale.US, "%02x", b.toInt() and 0xff))
        }
        return sb.toString()
    }

    fun generateSecureToken(prefix: String, byteLen: Int = 16): String {
        val bytes = ByteArray(byteLen)
        SECURE_RANDOM.nextBytes(bytes)
        val sb = StringBuilder(prefix.length + byteLen * 2)
        sb.append(prefix)
        for (b in bytes) {
            sb.append(String.format(Locale.US, "%02x", b.toInt() and 0xff))
        }
        return sb.toString()
    }

    fun tokenPrefix(token: String?): String? {
        val t = token?.trim().orEmpty()
        if (t.isEmpty()) return null
        return if (t.length <= 8) t else "${t.substring(0, 8)}..."
    }

    fun tokenMatches(expectedToken: String?, incomingToken: String?): Boolean {
        if (expectedToken.isNullOrEmpty() || incomingToken.isNullOrEmpty()) return false
        return MessageDigest.isEqual(
            expectedToken.toByteArray(Charsets.UTF_8),
            incomingToken.toByteArray(Charsets.UTF_8),
        )
    }

    /**
     * Strict private HTTPS / loopback HTTP endpoint validator matching backend registry.py.
     * Rejects public HTTP, credentials-in-URL, query/fragment, control chars, traversal, or bare host.
     */
    fun validateEndpointUrl(rawEndpoint: String?): String? {
        val candidate = rawEndpoint?.trim().orEmpty()
        if (candidate.isEmpty() || candidate.length > 1024) return null
        if (candidate.any { it.isWhitespace() || it.code < 32 }) return null
        val uri = runCatching { URI(candidate) }.getOrNull() ?: return null
        val scheme = uri.scheme?.lowercase(Locale.US) ?: return null
        val host = uri.host?.lowercase(Locale.US) ?: return null
        val isLoopbackHttp = scheme == "http" && host in LOOPBACK_HOSTS
        if (scheme != "https" && !isLoopbackHttp) return null
        if (!uri.rawUserInfo.isNullOrEmpty()) return null
        if (!uri.rawQuery.isNullOrEmpty() || !uri.rawFragment.isNullOrEmpty()) return null
        val path = uri.rawPath.orEmpty().trimEnd('/')
        val segments = path.split('/').filter { it.isNotEmpty() }
        if (segments.isEmpty() || segments.any { it == "." || it == ".." }) return null
        return candidate.trimEnd('/')
    }

    /**
     * Strict HTTPS or loopback HTTP validator for quant-api base URLs before sending Bearer auth.
     * Matches frontend apiClient.ts validateBase(): allows bare host (no path required),
     * rejects public cleartext HTTP, credentials-in-URL, query/fragment, control chars, or traversal.
     */
    fun validateApiBaseUrl(rawBaseUrl: String?): String? {
        val candidate = rawBaseUrl?.trim().orEmpty()
        if (candidate.isEmpty() || candidate.length > 1024) return null
        if (candidate.any { it.isWhitespace() || it.code < 32 }) return null
        val uri = runCatching { URI(candidate) }.getOrNull() ?: return null
        val scheme = uri.scheme?.lowercase(Locale.US) ?: return null
        val host = uri.host?.lowercase(Locale.US) ?: return null
        val isLoopbackHttp = scheme == "http" && host in LOOPBACK_HOSTS
        if (scheme != "https" && !isLoopbackHttp) return null
        if (!uri.rawUserInfo.isNullOrEmpty()) return null
        if (!uri.rawQuery.isNullOrEmpty() || !uri.rawFragment.isNullOrEmpty()) return null
        val path = uri.rawPath.orEmpty().trimEnd('/')
        val segments = path.split('/').filter { it.isNotEmpty() }
        if (segments.any { it == "." || it == ".." }) return null
        return candidate.trimEnd('/')
    }

    fun redactEndpoint(endpointUrl: String): String {
        val uri = runCatching { URI(endpointUrl) }.getOrNull() ?: return "***"
        val scheme = uri.scheme ?: "https"
        val authority = uri.rawAuthority ?: uri.host ?: "unknown"
        val tail = uri.rawPath.orEmpty().trimEnd('/').substringAfterLast('/', "")
        val suffix = if (tail.length > 4) tail.takeLast(4) else ""
        return "$scheme://$authority/***$suffix"
    }

    /**
     * Pure ring-buffer deduplication check.
     * Returns (isNew, updatedList). Duplicate entries are rejected without mutating order.
     */
    fun updateRingBuffer(
        existing: List<String>,
        entry: String,
        maxSize: Int = MAX_SEEN_ENTRIES,
    ): Pair<Boolean, List<String>> {
        if (entry in existing) return false to existing
        val next = ArrayList<String>(minOf(existing.size + 1, maxSize))
        val dropCount = if (existing.size >= maxSize) existing.size - maxSize + 1 else 0
        for (i in dropCount until existing.size) {
            next.add(existing[i])
        }
        next.add(entry)
        return true to next
    }

    fun sanitizeErrorReason(raw: String?): String {
        val cleaned = raw?.trim().orEmpty()
            .replace(Regex("""[\r\n\t]+"""), " ")
            .take(120)
        return cleaned.ifEmpty { "REGISTRATION_FAILED" }
    }

    private fun prefs(context: Context) =
        context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    @Synchronized
    fun getOrCreateInstallationId(context: Context): String {
        val p = prefs(context)
        val existing = p.getString(KEY_INSTALLATION_ID, null)
        if (!existing.isNullOrBlank()) return existing
        val created = generateSecureToken("android-", 12)
        p.edit().putString(KEY_INSTALLATION_ID, created).apply()
        return created
    }

    @Synchronized
    fun beginRegistration(context: Context, distributor: String, nowMs: Long = System.currentTimeMillis()): Pair<String, String> {
        val installationId = getOrCreateInstallationId(context)
        val token = generateSecureToken("up-", 16)
        prefs(context).edit()
            .putString(KEY_DISTRIBUTOR, distributor)
            .putString(KEY_INSTANCE_TOKEN, token)
            .putString(KEY_STATUS, STATUS_PENDING)
            .putLong(KEY_UPDATED_MS, nowMs)
            .remove(KEY_LAST_ERROR)
            .apply()
        return installationId to token
    }

    @Synchronized
    fun activeToken(context: Context): String? = prefs(context).getString(KEY_INSTANCE_TOKEN, null)

    @Synchronized
    fun savedDistributor(context: Context): String? = prefs(context).getString(KEY_DISTRIBUTOR, null)

    @Synchronized
    fun savedEndpointUrl(context: Context): String? = prefs(context).getString(KEY_ENDPOINT_URL, null)

    @Synchronized
    fun recordNewEndpoint(
        context: Context,
        endpointUrl: String,
        token: String,
        distributorOverride: String? = null,
        nowMs: Long = System.currentTimeMillis(),
    ): Triple<String, String, String> {
        val p = prefs(context)
        val installationId = getOrCreateInstallationId(context)
        val dist = distributorOverride?.takeIf { it.isNotBlank() }
            ?: p.getString(KEY_DISTRIBUTOR, null)
            ?: "unknown"
        val hash = sha256Hex(endpointUrl)
        val redacted = redactEndpoint(endpointUrl)
        p.edit()
            .putString(KEY_DISTRIBUTOR, dist)
            .putString(KEY_INSTANCE_TOKEN, token)
            .putString(KEY_ENDPOINT_URL, endpointUrl)
            .putString(KEY_ENDPOINT_HASH, hash)
            .putString(KEY_ENDPOINT_REDACTED, redacted)
            .putString(KEY_STATUS, STATUS_REGISTERED)
            .putLong(KEY_UPDATED_MS, nowMs)
            .remove(KEY_LAST_ERROR)
            .apply()
        return Triple(installationId, hash, redacted)
    }

    @Synchronized
    fun recordUnregistered(context: Context, nowMs: Long = System.currentTimeMillis()) {
        prefs(context).edit()
            .remove(KEY_ENDPOINT_URL)
            .remove(KEY_ENDPOINT_HASH)
            .remove(KEY_ENDPOINT_REDACTED)
            .remove(KEY_INSTANCE_TOKEN)
            .remove(KEY_LAST_ERROR)
            .putString(KEY_STATUS, STATUS_UNREGISTERED)
            .putLong(KEY_UPDATED_MS, nowMs)
            .apply()
    }

    @Synchronized
    fun recordRegistrationFailed(context: Context, reason: String?, nowMs: Long = System.currentTimeMillis()): String {
        val safeReason = sanitizeErrorReason(reason)
        prefs(context).edit()
            .putString(KEY_STATUS, STATUS_REGISTRATION_FAILED)
            .putString(KEY_LAST_ERROR, safeReason)
            .putLong(KEY_UPDATED_MS, nowMs)
            .apply()
        return safeReason
    }

    @Synchronized
    fun markDeliverySeen(context: Context, dedupeKey: String, revision: Int): Boolean {
        val p = prefs(context)
        val raw = p.getString(KEY_SEEN_DELIVERIES, "").orEmpty()
        val existing = if (raw.isEmpty()) emptyList() else raw.split('\n').filter { it.isNotEmpty() }
        val entry = "$dedupeKey:$revision"
        val (isNew, updated) = updateRingBuffer(existing, entry, MAX_SEEN_ENTRIES)
        if (!isNew) return false
        p.edit().putString(KEY_SEEN_DELIVERIES, updated.joinToString("\n")).apply()
        return true
    }

    @Synchronized
    fun addPendingReceipt(context: Context, dedupeKey: String, revision: Int, evidenceId: String) {
        val p = prefs(context)
        val current = listPendingReceipts(context).toMutableList()
        if (current.any { it.dedupeKey == dedupeKey && it.revision == revision }) return
        if (current.size >= MAX_PENDING_ENTRIES) {
            current.removeAt(0)
        }
        current.add(PendingReceiptRecord(dedupeKey, revision, evidenceId))
        p.edit().putString(
            KEY_PENDING_RECEIPTS,
            current.joinToString("\n") { "${it.dedupeKey}|${it.revision}|${it.evidenceId}" },
        ).apply()
    }

    @Synchronized
    fun markReceiptDelivered(
        context: Context,
        dedupeKey: String,
        revision: Int,
        nowMs: Long = System.currentTimeMillis(),
    ) {
        val p = prefs(context)
        val remaining = listPendingReceipts(context)
            .filterNot { it.dedupeKey == dedupeKey && it.revision == revision }
        p.edit()
            .putString(
                KEY_PENDING_RECEIPTS,
                remaining.joinToString("\n") { "${it.dedupeKey}|${it.revision}|${it.evidenceId}" },
            )
            .putLong(KEY_LAST_RECEIPT_MS, maxOf(p.getLong(KEY_LAST_RECEIPT_MS, 0L), nowMs))
            .apply()
    }

    @Synchronized
    fun listPendingReceipts(context: Context): List<PendingReceiptRecord> {
        val raw = prefs(context).getString(KEY_PENDING_RECEIPTS, "").orEmpty()
        if (raw.isEmpty()) return emptyList()
        return raw.split('\n').mapNotNull { line ->
            val parts = line.split('|')
            if (parts.size != 3) return@mapNotNull null
            val rev = parts[1].toIntOrNull() ?: return@mapNotNull null
            if (parts[0].isEmpty() || rev < 1 || parts[2].isEmpty()) return@mapNotNull null
            PendingReceiptRecord(parts[0], rev, parts[2])
        }
    }

    @Synchronized
    fun setRemotePendingReconcileCount(context: Context, count: Int) {
        prefs(context).edit().putInt(KEY_REMOTE_PENDING_COUNT, maxOf(0, count)).apply()
    }

    fun hasNotificationPermission(context: Context): Boolean {
        val granted = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            ContextCompat.checkSelfPermission(
                context,
                Manifest.permission.POST_NOTIFICATIONS,
            ) == PackageManager.PERMISSION_GRANTED
        } else {
            NotificationManagerCompat.from(context).areNotificationsEnabled()
        }
        prefs(context).edit().putBoolean(KEY_PERMISSION_GRANTED, granted).apply()
        return granted
    }

    @Synchronized
    fun snapshot(context: Context): UnifiedPushStatusSnapshot {
        val p = prefs(context)
        val installationId = getOrCreateInstallationId(context)
        val status = p.getString(KEY_STATUS, STATUS_UNREGISTERED) ?: STATUS_UNREGISTERED
        val endpointHash = p.getString(KEY_ENDPOINT_HASH, null)
        val endpointRedacted = p.getString(KEY_ENDPOINT_REDACTED, null)
        val localPending = listPendingReceipts(context).size
        val remotePending = p.getInt(KEY_REMOTE_PENDING_COUNT, 0)
        return UnifiedPushStatusSnapshot(
            registered = status == STATUS_REGISTERED && !endpointHash.isNullOrEmpty(),
            status = status,
            installationId = installationId,
            distributor = p.getString(KEY_DISTRIBUTOR, null),
            endpointHash = endpointHash,
            endpointRedacted = endpointRedacted,
            tokenPrefix = tokenPrefix(p.getString(KEY_INSTANCE_TOKEN, null)),
            permissionGranted = hasNotificationPermission(context),
            lastError = p.getString(KEY_LAST_ERROR, null),
            lastReceiptMs = p.getLong(KEY_LAST_RECEIPT_MS, 0L),
            updatedMs = p.getLong(KEY_UPDATED_MS, 0L),
            pendingReconcileCount = localPending + remotePending,
        )
    }
}
