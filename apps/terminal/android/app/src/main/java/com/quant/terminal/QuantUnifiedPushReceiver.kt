package com.quant.terminal

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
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
 * UnifiedPush BroadcastReceiver handling self-hosted ntfy messages without Firebase/GMS.
 * Enqueues WorkManager DEVICE_RECEIPT, shows native Android alert, and forwards to WebView if active.
 */
class QuantUnifiedPushReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action != ACTION_MESSAGE) return
        val raw = intent.getByteArrayExtra(EXTRA_BYTES_MESSAGE)?.toString(Charsets.UTF_8)
            ?: intent.getStringExtra(EXTRA_MESSAGE)
            ?: return
        val parsed = QuantNtfyParser.parse(raw) ?: return

        enqueueReceipt(context, parsed)
        showNotification(context, parsed)
        QuantUnifiedPushPlugin.emitIfActive(parsed)
    }

    private fun enqueueReceipt(context: Context, push: ParsedQuantPush) {
        val data = Data.Builder()
            .putString(QuantReceiptWorker.KEY_DEDUPE_KEY, push.dedupeKey)
            .putInt(QuantReceiptWorker.KEY_REVISION, push.revision)
            .putString(QuantReceiptWorker.KEY_EVIDENCE_ID, push.evidenceId)
            .build()
        val req = OneTimeWorkRequestBuilder<QuantReceiptWorker>()
            .setInputData(data)
            .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build())
            .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 10, TimeUnit.SECONDS)
            .build()
        WorkManager.getInstance(context).enqueueUniqueWork(
            "quant-rcpt-${push.dedupeKey}-${push.revision}",
            ExistingWorkPolicy.KEEP,
            req,
        )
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
        const val ACTION_MESSAGE = "org.unifiedpush.android.connector.MESSAGE"
        const val EXTRA_MESSAGE = "message"
        const val EXTRA_BYTES_MESSAGE = "bytesMessage"
        const val CHANNEL_CRITICAL = "quant_critical"
        const val CHANNEL_DEFAULT = "quant_updates"
    }
}
