package com.quant.terminal

import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import com.getcapacitor.JSArray
import com.getcapacitor.JSObject
import com.getcapacitor.Plugin
import com.getcapacitor.PluginCall
import com.getcapacitor.PluginMethod
import com.getcapacitor.annotation.CapacitorPlugin
import java.lang.ref.WeakReference

/**
 * Full Capacitor UnifiedPush plugin bridging distributor discovery, registration lifecycle,
 * registration status, Android 15 post-force-stop reconciliation, and live message events into
 * `apps/terminal/src/platform/pushClient.ts` (`Capacitor.Plugins.UnifiedPush`).
 */
@CapacitorPlugin(name = "UnifiedPush")
class QuantUnifiedPushPlugin : Plugin() {
    override fun load() {
        activeInstance = WeakReference(this)
    }

    override fun handleOnDestroy() {
        if (activeInstance?.get() === this) {
            activeInstance = null
        }
    }

    @PluginMethod
    fun getDistributors(call: PluginCall) {
        val distributors = discoverDistributors()
        val arr = JSArray()
        for ((pkg, label) in distributors) {
            arr.put(
                JSObject()
                    .put("packageName", pkg)
                    .put("label", label),
            )
        }
        call.resolve(JSObject().put("distributors", arr))
    }

    @PluginMethod
    fun register(call: PluginCall) {
        val requestedDistributor = call.getString("distributor")?.trim()?.takeIf { it.isNotEmpty() }
        val discovered = discoverDistributors()
        val chosen = requestedDistributor
            ?: QuantUnifiedPushState.savedDistributor(context)?.takeIf { saved ->
                discovered.any { it.first == saved }
            }
            ?: discovered.firstOrNull()?.first

        if (chosen.isNullOrEmpty()) {
            call.reject("NO_DISTRIBUTOR_FOUND")
            return
        }

        val (installationId, token) = QuantUnifiedPushState.beginRegistration(context, chosen)
        val registerIntent = Intent(ACTION_DISTRIBUTOR_REGISTER).apply {
            setPackage(chosen)
            putExtra(EXTRA_APPLICATION, context.packageName)
            putExtra(EXTRA_TOKEN, token)
            putExtra(EXTRA_MESSAGE_FOR_DISTRIB, "QUANT Terminal UnifiedPush")
        }
        context.sendBroadcast(registerIntent)

        val result = JSObject()
            .put("status", QuantUnifiedPushState.STATUS_PENDING)
            .put("installation_id", installationId)
            .put("distributor", chosen)
            .put("token_prefix", QuantUnifiedPushState.tokenPrefix(token))
        call.resolve(result)
    }

    @PluginMethod
    fun unregister(call: PluginCall) {
        val distributor = QuantUnifiedPushState.savedDistributor(context)
        val token = QuantUnifiedPushState.activeToken(context)
        if (!distributor.isNullOrEmpty() && !token.isNullOrEmpty()) {
            val unregisterIntent = Intent(ACTION_DISTRIBUTOR_UNREGISTER).apply {
                setPackage(distributor)
                putExtra(EXTRA_TOKEN, token)
            }
            context.sendBroadcast(unregisterIntent)
        }
        val nowMs = System.currentTimeMillis()
        QuantUnifiedPushState.recordUnregistered(context, nowMs)
        QuantUnifiedPushReceiver.enqueueRegistrationSync(
            context,
            QuantRegistrationSyncWorker.ACTION_UNREGISTER,
        )
        emitUnregistered(nowMs)
        call.resolve(JSObject().put("unregistered", true))
    }

    @PluginMethod
    fun getRegistrationStatus(call: PluginCall) {
        val snap = QuantUnifiedPushState.snapshot(context)
        val result = JSObject()
            .put("registered", snap.registered)
            .put("status", snap.status)
            .put("installation_id", snap.installationId)
            .put("distributor", snap.distributor)
            .put("endpoint_hash", snap.endpointHash)
            .put("endpoint_redacted", snap.endpointRedacted)
            .put("token_prefix", snap.tokenPrefix)
            .put("permission_granted", snap.permissionGranted)
            .put("last_error", snap.lastError)
            .put("last_receipt_ms", if (snap.lastReceiptMs > 0L) snap.lastReceiptMs else JSObject.NULL)
            .put("updated_ms", if (snap.updatedMs > 0L) snap.updatedMs else JSObject.NULL)
            .put("pending_reconcile_count", snap.pendingReconcileCount)
        call.resolve(result)
    }

    @PluginMethod
    fun reconcilePendingReceipts(call: PluginCall) {
        val pending = QuantUnifiedPushState.listPendingReceipts(context)
        for (item in pending) {
            QuantUnifiedPushReceiver.enqueueReceiptByFields(
                context,
                item.dedupeKey,
                item.revision,
                item.evidenceId,
            )
        }
        QuantUnifiedPushReceiver.enqueueRegistrationSync(
            context,
            QuantRegistrationSyncWorker.ACTION_RECONCILE,
        )
        val snap = QuantUnifiedPushState.snapshot(context)
        val result = JSObject()
            .put("triggered", true)
            .put("installation_id", snap.installationId)
            .put("requeued_local_receipts", pending.size)
            .put("pending_reconcile_count", snap.pendingReconcileCount)
        call.resolve(result)
    }

    private fun discoverDistributors(): List<Pair<String, String>> {
        val pm = context.packageManager
        val intent = Intent(ACTION_DISTRIBUTOR_REGISTER)
        val resolves = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            pm.queryBroadcastReceivers(intent, PackageManager.ResolveInfoFlags.of(0))
        } else {
            @Suppress("DEPRECATION")
            pm.queryBroadcastReceivers(intent, 0)
        }
        val seen = LinkedHashMap<String, String>()
        for (ri in resolves) {
            val pkg = ri.activityInfo?.packageName ?: continue
            if (pkg == context.packageName) continue
            val label = runCatching { ri.loadLabel(pm)?.toString() }.getOrNull()
                ?.takeIf { it.isNotBlank() }
                ?: pkg
            seen.putIfAbsent(pkg, label)
        }
        return seen.entries
            .sortedBy { it.key }
            .map { it.key to it.value }
    }

    companion object {
        const val ACTION_DISTRIBUTOR_REGISTER = "org.unifiedpush.android.distributor.REGISTER"
        const val ACTION_DISTRIBUTOR_UNREGISTER = "org.unifiedpush.android.distributor.UNREGISTER"
        const val EXTRA_APPLICATION = "application"
        const val EXTRA_TOKEN = "token"
        const val EXTRA_MESSAGE_FOR_DISTRIB = "messageForDistrib"

        @Volatile
        private var activeInstance: WeakReference<QuantUnifiedPushPlugin>? = null

        fun emitIfActive(push: ParsedQuantPush) {
            val plugin = activeInstance?.get() ?: return
            val payload = JSObject()
                .put("dedupe_key", push.dedupeKey)
                .put("revision", push.revision)
                .put("evidence_id", push.evidenceId)
                .put("message", push.body)
            if (push.episodeId != null) {
                payload.put("episode_id", push.episodeId)
            }
            plugin.notifyListeners("pushNotificationReceived", payload)
        }

        fun emitEndpointUpdated(
            installationId: String,
            distributor: String,
            endpointHash: String,
            endpointRedacted: String,
            updatedMs: Long,
        ) {
            val plugin = activeInstance?.get() ?: return
            val payload = JSObject()
                .put("installation_id", installationId)
                .put("distributor", distributor)
                .put("endpoint_hash", endpointHash)
                .put("endpoint_redacted", endpointRedacted)
                .put("updated_ms", updatedMs)
            plugin.notifyListeners("unifiedPushEndpointUpdated", payload)
        }

        fun emitUnregistered(updatedMs: Long) {
            val plugin = activeInstance?.get() ?: return
            val payload = JSObject().put("updated_ms", updatedMs)
            plugin.notifyListeners("unifiedPushUnregistered", payload)
        }

        fun emitRegistrationFailed(reason: String) {
            val plugin = activeInstance?.get() ?: return
            val payload = JSObject().put("reason", reason)
            plugin.notifyListeners("unifiedPushRegistrationFailed", payload)
        }
    }
}
