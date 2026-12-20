package com.quant.terminal

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.work.BackoffPolicy
import androidx.work.Constraints
import androidx.work.Data
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import java.util.concurrent.TimeUnit

/**
 * Full UnifiedPush Android Connector BroadcastReceiver (zero Firebase / zero GMS).
 *
 * Handles all 4 connector actions per the UnifiedPush Android specification:
 *  - NEW_ENDPOINT: validates installation token + private HTTPS/loopback URL, persists state,
 *    emits `unifiedPushEndpointUpdated`, and enqueues background registration sync.
 *  - UNREGISTERED: validates token, clears persisted endpoint state, syncs unregister,
 *    and emits `unifiedPushUnregistered`.
 *  - REGISTRATION_FAILED: validates token, records sanitized reason, emits `unifiedPushRegistrationFailed`.
 *  - MESSAGE: validates token, parses payload, suppresses duplicates idempotently, checks actual
 *    Android 13+ POST_NOTIFICATIONS permission, enqueues WorkManager DEVICE_RECEIPT, and forwards to WebView.
 */
class QuantUnifiedPushReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        when (intent.action) {
            ACTION_NEW_ENDPOINT -> handleNewEndpoint(context, intent)
            ACTION_UNREGISTERED -> handleUnregistered(context, intent)
            ACTION_REGISTRATION_FAILED -> handleRegistrationFailed(context, intent)
            ACTION_MESSAGE -> handleMessage(context, intent)
            else -> return
        }
    }

    private fun handleNewEndpoint(context: Context, intent: Intent) {
        val incomingToken = intent.getStringExtra(EXTRA_TOKEN)
        val expectedToken = QuantUnifiedPushState.activeToken(context)
        if (!QuantUnifiedPushState.tokenMatches(expectedToken, incomingToken)) {
            Log.w(TAG, "Ignoring NEW_ENDPOINT with mismatched registration token")
            return
        }
        val rawEndpoint = intent.getStringExtra(EXTRA_ENDPOINT)
        val validatedEndpoint = QuantUnifiedPushState.validateEndpointUrl(rawEndpoint)
        if (validatedEndpoint == null) {
            val reason = QuantUnifiedPushState.recordRegistrationFailed(context, "INVALID_PUSH_ENDPOINT")
            QuantUnifiedPushPlugin.emitRegistrationFailed(reason)
            return
        }
        val nowMs = System.currentTimeMillis()
        val (installationId, endpointHash, endpointRedacted) = QuantUnifiedPushState.recordNewEndpoint(
            context = context,
            endpointUrl = validatedEndpoint,
            token = expectedToken!!,
            nowMs = nowMs,
        )
        val distributor = QuantUnifiedPushState.savedDistributor(context) ?: "unknown"
        enqueueRegistrationSync(context, QuantRegistrationSyncWorker.ACTION_REGISTER)
        QuantUnifiedPushPlugin.emitEndpointUpdated(
            installationId = installationId,
            distributor = distributor,
            endpointHash = endpointHash,
            endpointRedacted = endpointRedacted,
            updatedMs = nowMs,
        )
    }

    private fun handleUnregistered(context: Context, intent: Intent) {
        val incomingToken = intent.getStringExtra(EXTRA_TOKEN)
        val expectedToken = QuantUnifiedPushState.activeToken(context)
        if (expectedToken == null || !QuantUnifiedPushState.tokenMatches(expectedToken, incomingToken)) {
            Log.w(TAG, "Ignoring UNREGISTERED with mismatched registration token")
            return
        }
        val nowMs = System.currentTimeMillis()
        QuantUnifiedPushState.recordUnregistered(context, nowMs)
        enqueueRegistrationSync(context, QuantRegistrationSyncWorker.ACTION_UNREGISTER)
        QuantUnifiedPushPlugin.emitUnregistered(nowMs)
    }

    private fun handleRegistrationFailed(context: Context, intent: Intent) {
        val incomingToken = intent.getStringExtra(EXTRA_TOKEN)
        val expectedToken = QuantUnifiedPushState.activeToken(context)
        if (expectedToken == null || !QuantUnifiedPushState.tokenMatches(expectedToken, incomingToken)) {
            Log.w(TAG, "Ignoring REGISTRATION_FAILED with mismatched registration token")
            return
        }
        val rawReason = intent.getStringExtra(EXTRA_MESSAGE)
            ?: intent.getStringExtra(EXTRA_REASON)
            ?: "REGISTRATION_FAILED"
        val safeReason = QuantUnifiedPushState.recordRegistrationFailed(context, rawReason)
        QuantUnifiedPushPlugin.emitRegistrationFailed(safeReason)
    }

    private fun handleMessage(context: Context, intent: Intent) {
        val expectedToken = QuantUnifiedPushState.activeToken(context)
        val incomingToken = intent.getStringExtra(EXTRA_TOKEN)
        if (expectedToken == null || !QuantUnifiedPushState.tokenMatches(expectedToken, incomingToken)) {
            Log.w(TAG, "Ignoring MESSAGE with mismatched registration token")
            return
        }
        val raw = intent.getByteArrayExtra(EXTRA_BYTES_MESSAGE)?.toString(Charsets.UTF_8)
            ?: intent.getStringExtra(EXTRA_MESSAGE)
            ?: return
        val parsed = QuantNtfyParser.parse(raw) ?: return

        // Idempotent duplicate suppression: never re-fire duplicate notifications or duplicate receipts.
        if (!QuantUnifiedPushState.markDeliverySeen(context, parsed.dedupeKey, parsed.revision)) {
            Log.i(TAG, "Suppressed duplicate delivery key=${parsed.dedupeKey} rev=${parsed.revision}")
            return
        }

        QuantUnifiedPushState.addPendingReceipt(
            context,
            parsed.dedupeKey,
            parsed.revision,
            parsed.evidenceId,
        )
        enqueueReceipt(context, parsed)
        showNotificationIfPermitted(context, parsed)
        QuantUnifiedPushPlugin.emitIfActive(parsed)
    }

    private fun showNotificationIfPermitted(context: Context, push: ParsedQuantPush) {
        if (!QuantUnifiedPushState.hasNotificationPermission(context)) {
            Log.w(TAG, "Notification permission not granted; recorded truthful state without posting alert")
            return
        }
        try {
            showNotification(context, push)
        } catch (se: SecurityException) {
            Log.w(TAG, "Notification blocked by SecurityException: ${se.javaClass.simpleName}")
        }
    }

    private fun showNotification(context: Context, push: ParsedQuantPush) {
        val mgr = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        val channelId = if (push.severity == "CRITICAL") CHANNEL_CRITICAL else CHANNEL_DEFAULT
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val importance = if (push.severity == "CRITICAL") {
                NotificationManager.IMPORTANCE_HIGH
            } else {
                NotificationManager.IMPORTANCE_DEFAULT
            }
            mgr.createNotificationChannel(NotificationChannel(channelId, "QUANT $channelId", importance))
        }
        val tapIntent = if (push.episodeId != null) {
            Intent(Intent.ACTION_VIEW, Uri.parse("quant://opportunity/${push.episodeId}"))
        } else {
            context.packageManager.getLaunchIntentForPackage(context.packageName) ?: Intent()
        }.apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        val pi = PendingIntent.getActivity(
            context,
            push.dedupeKey.hashCode(),
            tapIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        val notif = NotificationCompat.Builder(context, channelId)
            .setSmallIcon(android.R.drawable.ic_dialog_info)
            .setContentTitle(push.title)
            .setContentText(push.body)
            .setPriority(
                if (push.severity == "CRITICAL") NotificationCompat.PRIORITY_MAX
                else NotificationCompat.PRIORITY_DEFAULT
            )
            .setAutoCancel(true)
            .setContentIntent(pi)
            .build()
        mgr.notify("${push.dedupeKey}:${push.revision}".hashCode(), notif)
    }

    companion object {
        private const val TAG = "QuantUPReceiver"
        const val ACTION_MESSAGE = "org.unifiedpush.android.connector.MESSAGE"
        const val ACTION_NEW_ENDPOINT = "org.unifiedpush.android.connector.NEW_ENDPOINT"
        const val ACTION_UNREGISTERED = "org.unifiedpush.android.connector.UNREGISTERED"
        const val ACTION_REGISTRATION_FAILED = "org.unifiedpush.android.connector.REGISTRATION_FAILED"

        const val EXTRA_TOKEN = "token"
        const val EXTRA_ENDPOINT = "endpoint"
        const val EXTRA_MESSAGE = "message"
        const val EXTRA_REASON = "reason"
        const val EXTRA_BYTES_MESSAGE = "bytesMessage"

        const val CHANNEL_CRITICAL = "quant_critical"
        const val CHANNEL_DEFAULT = "quant_updates"

        fun enqueueReceipt(context: Context, push: ParsedQuantPush) {
            enqueueReceiptByFields(context, push.dedupeKey, push.revision, push.evidenceId)
        }

        fun enqueueReceiptByFields(
            context: Context,
            dedupeKey: String,
            revision: Int,
            evidenceId: String,
        ) {
            val data = Data.Builder()
                .putString(QuantReceiptWorker.KEY_DEDUPE_KEY, dedupeKey)
                .putInt(QuantReceiptWorker.KEY_REVISION, revision)
                .putString(QuantReceiptWorker.KEY_EVIDENCE_ID, evidenceId)
                .build()
            val req = OneTimeWorkRequestBuilder<QuantReceiptWorker>()
                .setInputData(data)
                .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build())
                .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 10, TimeUnit.SECONDS)
                .build()
            WorkManager.getInstance(context.applicationContext).enqueueUniqueWork(
                "quant-rcpt-$dedupeKey-$revision",
                ExistingWorkPolicy.KEEP,
                req,
            )
        }

        fun enqueueRegistrationSync(context: Context, action: String) {
            val data = Data.Builder()
                .putString(QuantRegistrationSyncWorker.KEY_ACTION, action)
                .build()
            val req = OneTimeWorkRequestBuilder<QuantRegistrationSyncWorker>()
                .setInputData(data)
                .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build())
                .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 10, TimeUnit.SECONDS)
                .build()
            WorkManager.getInstance(context.applicationContext).enqueueUniqueWork(
                "quant-up-sync-$action",
                ExistingWorkPolicy.REPLACE,
                req,
            )
        }
    }
}
