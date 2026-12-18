package com.quant.terminal

import org.json.JSONObject

data class ParsedQuantPush(
    val dedupeKey: String,
    val revision: Int,
    val evidenceId: String,
    val severity: String,
    val episodeId: String?,
    val title: String,
    val body: String,
)

/** Parses opaque `key=<dedupe_key> rev=<revision>` from self-hosted ntfy / UnifiedPush payloads. */
object QuantNtfyParser {
    private val KEY_RE = Regex("""\bkey=([A-Za-z0-9_.:-]{1,128})\b""")
    private val REV_RE = Regex("""\brev=([1-9][0-9]{0,9})\b""")
    private val EP_RE = Regex("""\bepisode=([A-Za-z0-9_.:-]{1,128})\b""")

    fun parse(rawPayload: String, fallbackId: String = "android-rcpt-${System.currentTimeMillis()}"): ParsedQuantPush? {
        val trimmed = rawPayload.trim()
        if (trimmed.isEmpty()) return null
        var message = trimmed
        var title = "QUANT"
        var ntfyId: String? = null
        if (trimmed.startsWith("{")) {
            runCatching {
                val obj = JSONObject(trimmed)
                message = obj.optString("message", trimmed)
                title = obj.optString("title", "QUANT").ifBlank { "QUANT" }
                ntfyId = obj.optString("id", "").ifBlank { null }
            }
        }
        val key = KEY_RE.find(message)?.groupValues?.get(1) ?: return null
        val rev = REV_RE.find(message)?.groupValues?.get(1)?.toIntOrNull() ?: return null
        if (rev < 1) return null
        val ep = EP_RE.find(message)?.groupValues?.get(1)
        val severity = message.substringBefore(" ").ifBlank { "INFO" }
        val evidenceId = ntfyId?.let { "up-$it" } ?: fallbackId
        return ParsedQuantPush(
            dedupeKey = key,
            revision = rev,
            evidenceId = evidenceId,
            severity = severity,
            episodeId = ep,
            title = title,
            body = message,
        )
    }
}
