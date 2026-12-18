package com.quant.terminal

import android.content.Context
import androidx.work.Worker
import androidx.work.WorkerParameters
import org.json.JSONObject
import java.io.OutputStreamWriter
import java.net.HttpURLConnection
import java.net.URL

/**
 * WorkManager worker posting authentic DEVICE_RECEIPT to quant-api even during Doze,
 * force-stop, or post-reboot without launching the WebView.
 */
class QuantReceiptWorker(
    context: Context,
    params: WorkerParameters,
) : Worker(context, params) {

    override fun doWork(): Result {
        val dedupeKey = inputData.getString(KEY_DEDUPE_KEY) ?: return Result.failure()
        val revision = inputData.getInt(KEY_REVISION, 0)
        val evidenceId = inputData.getString(KEY_EVIDENCE_ID) ?: return Result.failure()
        if (revision < 1) return Result.failure()

        val prefs = applicationContext.getSharedPreferences(CAPACITOR_PREFS, Context.MODE_PRIVATE)
        val baseUrl = prefs.getString(PREF_API_BASE_URL, null)?.trim()?.trimEnd('/') ?: return Result.retry()
        val token = prefs.getString(PREF_API_TOKEN, null)?.trim().orEmpty()

        val body = JSONObject()
            .put("dedupe_key", dedupeKey)
            .put("revision", revision)
            .put("state", "DEVICE_RECEIPT")
            .put("evidence_id", evidenceId)
            .toString()

        val conn = (URL("$baseUrl/v1/notifications/receipt").openConnection() as HttpURLConnection).apply {
            requestMethod = "POST"
            connectTimeout = 8_000
            readTimeout = 8_000
            doOutput = true
            setRequestProperty("Content-Type", "application/json")
            if (token.isNotEmpty()) {
                setRequestProperty("Authorization", "Bearer $token")
            }
        }
        return try {
            OutputStreamWriter(conn.outputStream, Charsets.UTF_8).use { it.write(body) }
            val code = conn.responseCode
            when {
                code in 200..299 || code == 409 -> Result.success()
                code in 400..499 -> Result.failure()
                else -> Result.retry()
            }
        } catch (_: Exception) {
            Result.retry()
        } finally {
            conn.disconnect()
        }
    }

    companion object {
        const val CAPACITOR_PREFS = "CapacitorStorage"
        const val PREF_API_BASE_URL = "quant_api_base_url"
        const val PREF_API_TOKEN = "quant_personal_api_token"
        const val KEY_DEDUPE_KEY = "dedupe_key"
        const val KEY_REVISION = "revision"
        const val KEY_EVIDENCE_ID = "evidence_id"
    }
}
