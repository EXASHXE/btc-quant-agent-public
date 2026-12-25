package com.quant.terminal;

import android.content.SharedPreferences;
import android.os.Bundle;
import android.view.View;
import androidx.core.graphics.Insets;
import androidx.core.view.ViewCompat;
import androidx.core.view.WindowCompat;
import androidx.core.view.WindowInsetsCompat;
import androidx.core.view.WindowInsetsControllerCompat;
import com.getcapacitor.BridgeActivity;

public class MainActivity extends BridgeActivity {
    private static final int OUROBOROS_DARK_BASE = 0xFF080D0B;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        registerPlugin(QuantUnifiedPushPlugin.class);
        registerPlugin(QuantSystemUiPlugin.class);
        super.onCreate(savedInstanceState);

        if (getBridge() != null && getBridge().getWebView() != null) {
            float fontScale = getResources().getConfiguration().fontScale;
            int clampedZoom = Math.round(Math.max(100f, Math.min(115f, fontScale * 100f)));
            getBridge().getWebView().getSettings().setTextZoom(clampedZoom);
        }

        SharedPreferences prefs = getSharedPreferences(QuantSystemUiPlugin.PREFS_NAME, MODE_PRIVATE);
        int barColor = prefs.getInt(QuantSystemUiPlugin.KEY_COLOR, OUROBOROS_DARK_BASE);
        boolean isLightBars = prefs.getBoolean(QuantSystemUiPlugin.KEY_IS_LIGHT, false);

        View root = findViewById(android.R.id.content);
        if (root != null) {
            root.setBackgroundColor(barColor);
            ViewCompat.setOnApplyWindowInsetsListener(root, (v, windowInsets) -> {
                Insets insets = windowInsets.getInsets(
                    WindowInsetsCompat.Type.systemBars() | WindowInsetsCompat.Type.displayCutout()
                );
                v.setPadding(insets.left, insets.top, insets.right, insets.bottom);
                return WindowInsetsCompat.CONSUMED;
            });
            ViewCompat.requestApplyInsets(root);
        }

        getWindow().getDecorView().setBackgroundColor(barColor);
        applyLegacySystemBarColors(barColor);

        WindowInsetsControllerCompat controller = WindowCompat.getInsetsController(
            getWindow(),
            getWindow().getDecorView()
        );
        if (controller != null) {
            controller.setAppearanceLightStatusBars(isLightBars);
            controller.setAppearanceLightNavigationBars(isLightBars);
        }
    }

    @SuppressWarnings("deprecation")
    private void applyLegacySystemBarColors(int color) {
        getWindow().setStatusBarColor(color);
        getWindow().setNavigationBarColor(color);
    }
}
