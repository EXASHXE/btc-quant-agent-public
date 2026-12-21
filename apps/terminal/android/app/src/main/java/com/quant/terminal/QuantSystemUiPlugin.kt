package com.quant.terminal

import android.content.Context
import android.graphics.Color
import android.view.View
import androidx.core.view.WindowCompat
import com.getcapacitor.JSObject
import com.getcapacitor.Plugin
import com.getcapacitor.PluginCall
import com.getcapacitor.PluginMethod
import com.getcapacitor.annotation.CapacitorPlugin

/**
 * Syncs Android system status/navigation bar color, content backdrop, and icon polarity
 * with the active terminal theme, persisting the last choice for flash-free cold start.
 */
@CapacitorPlugin(name = "QuantSystemUi")
class QuantSystemUiPlugin : Plugin() {
    @PluginMethod
    fun setSystemBars(call: PluginCall) {
        val rawColor = call.getString("color")?.trim()
        if (rawColor.isNullOrEmpty() || !HEX_COLOR_PATTERN.matches(rawColor)) {
            call.reject("INVALID_COLOR")
            return
        }
        val parsed = try {
            Color.parseColor(rawColor)
        } catch (_: IllegalArgumentException) {
            call.reject("INVALID_COLOR")
            return
        }
        val isLight = call.getBoolean("isLight", false) ?: false

        context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            .edit()
            .putInt(KEY_COLOR, parsed)
            .putBoolean(KEY_IS_LIGHT, isLight)
            .apply()

        val currentActivity = activity
        if (currentActivity == null) {
            call.resolve(JSObject().put("color", rawColor).put("isLight", isLight))
            return
        }

        currentActivity.runOnUiThread {
            val window = currentActivity.window
            currentActivity.findViewById<View>(android.R.id.content)?.setBackgroundColor(parsed)
            window.decorView.setBackgroundColor(parsed)
            @Suppress("DEPRECATION")
            window.statusBarColor = parsed
            @Suppress("DEPRECATION")
            window.navigationBarColor = parsed
            WindowCompat.getInsetsController(window, window.decorView)?.apply {
                isAppearanceLightStatusBars = isLight
                isAppearanceLightNavigationBars = isLight
            }
            call.resolve(JSObject().put("color", rawColor).put("isLight", isLight))
        }
    }

    companion object {
        const val PREFS_NAME = "quant_system_ui"
        const val KEY_COLOR = "color"
        const val KEY_IS_LIGHT = "isLight"
        private val HEX_COLOR_PATTERN = Regex("^#[0-9a-fA-F]{6}$")
    }
}
