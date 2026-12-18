package com.quant.terminal

import com.getcapacitor.JSObject
import com.getcapacitor.Plugin
import com.getcapacitor.annotation.CapacitorPlugin
import java.lang.ref.WeakReference

/**
 * Thin Capacitor plugin bridging live UnifiedPush/ntfy deliveries into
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

    companion object {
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
    }
}
