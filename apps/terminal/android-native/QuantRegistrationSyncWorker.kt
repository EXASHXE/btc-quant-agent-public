package com.quant.terminal

import android.content.Context
import android.util.Log
import androidx.work.Worker
import androidx.work.WorkerParameters
import org.json.JSONObject
import java.io.BufferedReader
import java.io.InputStreamReader
import java.io.OutputStreamWriter
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder

/**
 * WorkManager worker synchronizing UnifiedPush endpoint registration/rotation/unregistration
 * and Android 15 post-force-stop relaunch reconciliation with quant-api even when WebView is backgrounded.
 *
 * Security invariant: NEVER logs raw endpoint URLs or Bearer tokens.
 */
class QuantRegistrationSyncWorker(
    context: Context,
    params: WorkerParameters,
) : Worker(context, params) {

    override fun doWork(): Result {
        val action = inputData.getString(KEY_ACTION) ?: return Result.failure()
        val prefs = applicationContext.getSharedPreferences(
            QuantReceiptWorker.CAPACITOR_PREFS,
            Context.MODE_PRIVATE,
        )
        val rawBaseUrl = prefs.getString(QuantReceiptWorker.PREF_API_BASE_URL, null)
            ?: return Result.retry()
        val baseUrl = QuantUnifiedPushState.validateApiBaseUrl(rawBaseUrl)
        if (baseUrl == null) {
            Log.w(TAG, "Refusing registration sync to disallowed API base URL")
            return Result.failure()
        }
        val token = prefs.getString(QuantReceiptWorker.PREF_API_TOKEN, null)?.trim().orEmpty()
        val installationId = QuantUnifiedPushState.getOrCreateInstallationId(applicationContext)

        return when (action) {
            ACTION_REGISTER -> syncRegister(baseUrl, token, installationId)
            ACTION_UNREGISTER -> syncUnregister(baseUrl, token, installationId)
            ACTION_RECONCILE -> syncReconcile(baseUrl, token, installationId)
            else -> Result.failure()
        }
    }

    private fun syncRegister(baseUrl: String, token: String, installationId: String): Result {
        val endpointUrl = QuantUnifiedPushState.savedEndpointUrl(applicationContext) ?: return Result.success()
        val distributor = QuantUnifiedPushState.savedDistributor(applicationContext) ?: "unknown"
        val body = JSONObject()
            .put("installation_id", installationId)
            .put("distributor", distributor)
            .put("endpoint_url", endpointUrl)
            .toString()
        return executeJsonRequest(
            method = "POST",
            url = "$baseUrl/v1/push/installations/register",
            token = token,
            body = body,
            label = "register",
        ).first
    }

    private fun syncUnregister(baseUrl: String, token: String, installationId: String): Result {
        val encodedId = URLEncoder.encode(installationId, "UTF-8")
        return executeJsonRequest(
            method = "DELETE",
            url = "$baseUrl/v1/push/installations/$encodedId",
            token = token,
            body = null,
            label = "unregister",
        ).first
    }

    private fun syncReconcile(baseUrl: String, token: String, installationId: String): Result {
        val body = JSONObject()
            .put("installation_id", installationId)
            .put("include_expired", false)
            .put("limit", 100)
            .toString()
        val (result, responseBody) = executeJsonRequest(
            method = "POST",
            url = "$baseUrl/v1/push/reconcile",
            token = token,
            body = body,
            label = "reconcile",
        )
        if (result == Result.success() && !responseBody.isNullOrBlank()) {
            runCatching {
                val json = JSONObject(responseBody)
                val pendingCount = json.optInt("pending_count", 0)
                QuantUnifiedPushState.setRemotePendingReconcileCount(applicationContext, pendingCount)
            }
        }
        return result
    }

    private fun executeJsonRequest(
        method: String,
        url: String,
        token: String,
        body: String?,
        label: String,
    ): Pair<Result, String?> {
        val validatedUrl = QuantUnifiedPushState.validateEndpointUrl(url)
        if (validatedUrl == null) {
            Log.w(TAG, "Refusing sync action=$label to disallowed transport URL")
            return Result.failure() to null
        }
        var conn: HttpURLConnection? = null
        return try {
            conn = (URL(validatedUrl).openConnection() as HttpURLConnection).apply {
                requestMethod = method
                connectTimeout = 8_000
                readTimeout = 8_000
                setRequestProperty("Accept", "application/json")
                if (token.isNotEmpty()) {
                    setRequestProperty("Authorization", "Bearer $token")
                }
                if (body != null) {
                    doOutput = true
                    setRequestProperty("Content-Type", "application/json")
                }
            }
            if (body != null) {
                OutputStreamWriter(conn.outputStream, Charsets.UTF_8).use { it.write(body) }
            }
            val code = conn.responseCode
            val payload = if (code in 200..299) {
                runCatching {
                    BufferedReader(InputStreamReader(conn.inputStream, Charsets.UTF_8)).use { it.readText() }
                }.getOrNull()
            } else {
                Log.w(TAG, "sync action=$label status=$code")
                null
            }
            val result = when {
                code in 200..299 -> Result.success()
                code in 400..499 -> Result.failure()
                else -> Result.retry()
            }
            result to payload
        } catch (e: Exception) {
            Log.w(TAG, "sync action=$label error=${e.javaClass.simpleName}")
            Result.retry() to null
        } finally {
            conn?.disconnect()
        }
    }

    companion object {
        private const val TAG = "QuantRegSyncWorker"
        const val KEY_ACTION = "action"
        const val ACTION_REGISTER = "REGISTER"
        const val ACTION_UNREGISTER = "UNREGISTER"
        const val ACTION_RECONCILE = "RECONCILE"
    }
}
