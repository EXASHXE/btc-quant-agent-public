package com.quant.terminal;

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
        super.onCreate(savedInstanceState);

        if (getBridge() != null && getBridge().getWebView() != null) {
            float fontScale = getResources().getConfiguration().fontScale;
            int clampedZoom = Math.round(Math.max(100f, Math.min(115f, fontScale * 100f)));
            getBridge().getWebView().getSettings().setTextZoom(clampedZoom);
        }

        View root = findViewById(android.R.id.content);
        if (root != null) {
            root.setBackgroundColor(OUROBOROS_DARK_BASE);
            ViewCompat.setOnApplyWindowInsetsListener(root, (v, windowInsets) -> {
                Insets insets = windowInsets.getInsets(
                    WindowInsetsCompat.Type.systemBars() | WindowInsetsCompat.Type.displayCutout()
                );
                v.setPadding(insets.left, insets.top, insets.right, insets.bottom);
                return WindowInsetsCompat.CONSUMED;
            });
            ViewCompat.requestApplyInsets(root);
        }

        WindowInsetsControllerCompat controller = WindowCompat.getInsetsController(
            getWindow(),
            getWindow().getDecorView()
        );
        if (controller != null) {
            controller.setAppearanceLightStatusBars(false);
            controller.setAppearanceLightNavigationBars(false);
        }
    }
}
