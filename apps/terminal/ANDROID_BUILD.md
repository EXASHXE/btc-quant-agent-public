# QUANT Terminal — Capacitor Android Build & Qualification Guide (`INFRA-2`)

This document describes how to package `apps/terminal` (`Vite + React + TypeScript` R4.2 TOTK UI) into a native Android APK via **Capacitor** with self-hosted **ntfy / UnifiedPush** (zero Firebase/GMS dependency) and complete Owner physical-device qualification.

## 1. Offline-Verified Scaffolding (Included in Repository)
- [`capacitor.config.ts`](./capacitor.config.ts): Capacitor app identity (`com.quant.terminal`), `webDir: "dist"`, `https://localhost` WebView origin (matching `apps/quant_api` CORS allowlist `https://localhost` & `capacitor://localhost`).
- [`src/platform/pushClient.ts`](./src/platform/pushClient.ts): `CapacitorPushClient` + `parseQuantPushMessage()` parsing opaque `key=<dedupe_key> rev=<revision>` from `ntfy` / UnifiedPush payloads and posting authentic `DEVICE_RECEIPT` evidence to `POST /v1/notifications/receipt` (Web UI never fabricates `DEVICE_RECEIPT`).
- [`src/platform/secureStorage.ts`](./src/platform/secureStorage.ts) & [`src/App.tsx`](./src/App.tsx): Persists `quant_api_base_url` and `quant_personal_api_token` in Capacitor `Preferences` (`CapacitorStorage` `SharedPreferences`) so native background workers and post-reboot launches reconnect automatically.
- [`android-native/`](./android-native/): Drop-in native Kotlin UnifiedPush/`ntfy` receiver templates (`QuantNtfyParser.kt`, `QuantReceiptWorker.kt`, `QuantUnifiedPushReceiver.kt`, `QuantUnifiedPushPlugin.kt`, `AndroidManifest.snippet.xml`) that post `DEVICE_RECEIPT` via Android `WorkManager` even during Doze, force-stop, or after device reboot when the WebView is not running.
- [`src/platform/confirmAction.ts`](./src/platform/confirmAction.ts) & [`src/platform/stepUpAuth.ts`](./src/platform/stepUpAuth.ts): Lean explicit-confirmation guard (`confirm: true` + `idempotency_key`) for high-impact `SIMULATION` commands.
- [`src/platform/appLifecycle.ts`](./src/platform/appLifecycle.ts): `CapacitorLifecycle` native `appStateChange` resume hook triggering authoritative REST snapshot + SSE reconnect on foreground resume.

## 2. Online Android APK Build Steps (WSL / OpenJDK 21 / Hybrid Android SDK)
On a WSL build host with OpenJDK 21 (`JAVA_HOME=/usr/lib/jvm/java-21-openjdk-amd64`) and an existing Windows Android SDK, avoid re-downloading multi-GB platforms by symlinking `platforms/` and `licenses/` and installing only Linux `build-tools;35.0.0`:

```bash
# One-time hybrid Linux SDK setup in WSL (reuses Windows platforms & licenses)
mkdir -p /root/android-sdk/cmdline-tools
ln -sfn /mnt/c/Users/<win-user>/AppData/Local/Android/Sdk/platforms /root/android-sdk/platforms
ln -sfn /mnt/c/Users/<win-user>/AppData/Local/Android/Sdk/licenses  /root/android-sdk/licenses
# After placing Linux cmdline-tools in /root/android-sdk/cmdline-tools/latest:
export JAVA_HOME=/usr/lib/jvm/java-21-openjdk-amd64
export ANDROID_HOME=/root/android-sdk
"$ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager" --sdk_root="$ANDROID_HOME" "build-tools;35.0.0" "platform-tools"
```

Then build the Capacitor Android APK (no Firebase / `@capacitor/push-notifications` needed):

```bash
cd apps/terminal
npm run build
npm install @capacitor/core @capacitor/cli @capacitor/android @capacitor/app @capacitor/preferences @capacitor/local-notifications
npx cap add android

# Copy native Kotlin UnifiedPush/ntfy receiver & WorkManager receipt poster into android project:
cp android-native/*.kt android/app/src/main/java/com/quant/terminal/
# Merge android-native/AndroidManifest.snippet.xml into android/app/src/main/AndroidManifest.xml
# Add `implementation "androidx.work:work-runtime:2.9.1"` in android/app/build.gradle
# Register QuantUnifiedPushPlugin in MainActivity.java/kt
# Set `org.gradle.jvmargs=-Xmx2048m` in android/gradle.properties (8 GB WSL R5 safety)

npx cap sync android
cd android && ./gradlew assembleDebug
```

Generated APK path: `apps/terminal/android/app/build/outputs/apk/debug/app-debug.apk`.
Sideload from WSL via Windows `adb.exe install -r apps/terminal/android/app/build/outputs/apk/debug/app-debug.apk`.

## 3. Private `ntfy` Runtime Wiring (`SIMULATION` Qualification Host)
Start `quant-api` (or `quant-execution-worker`) with explicit private HTTPS `ntfy` flags (token read strictly from environment variable, never CLI argv; default stays `OfflineNoopPushAdapter` when `--ntfy-base-url` is omitted):

```bash
export QUANT_NTFY_TOKEN="<private-ntfy-bearer-token>"
quant-api \
  --state-root /tmp/quant-sim-qual \
  --host 127.0.0.1 --port 8765 \
  --trade-mode SIMULATION \
  --api-token "<personal-api-token>" \
  --ntfy-base-url https://<private-ntfy-host> \
  --ntfy-token-env QUANT_NTFY_TOKEN \
  --ntfy-topic-critical quant-critical \
  --ntfy-topic-opportunity quant-opportunity \
  --ntfy-topic-info quant-info
```

## 4. Target-Device Qualification Checklist (`T1–T6`, Owner Sign-Off Required Before Legacy Feishu Retirement)
1. **T1 · Foreground `CRITICAL`:** Trigger `ARM_KILL_SWITCH` (`confirm: true`); verify `ATTEMPTED -> PROVIDER_ACK -> DEVICE_RECEIPT` automatically and `HUMAN_ACTION` on UI tap.
2. **T2 · Android Doze / Standby:** Force Doze (`adb shell dumpsys deviceidle force-idle`), trigger `CRITICAL`; verify `DEVICE_RECEIPT` arrives without unlocking/opening the app.
3. **T3 · App Force-Stopped + Deep Link:** `adb shell am force-stop com.quant.terminal`, trigger `OPPORTUNITY`; verify `DEVICE_RECEIPT` posts in background and notification tap opens the target `episode_id`.
4. **T4 · Post-Reboot Persistence:** `adb reboot`, unlock SIM/PIN without opening `QUANT Terminal`, trigger `CRITICAL`; verify automatic `DEVICE_RECEIPT` using persisted `quant_api_base_url` + token.
5. **T5 · Wi-Fi ↔ Cellular Roaming:** Switch to cellular + Tailscale/WireGuard VPN, trigger `DISARM` + `ARM`, then foreground app; verify receipts + `LIVE_SSE` reconnect.
6. **T6 · Airplane Mode (Negative Control):** Enable Airplane Mode, trigger short-expiry `OPPORTUNITY` + `CRITICAL`; verify SQLite stops at `PROVIDER_ACK` (**zero fabricated `DEVICE_RECEIPT`**) and expired opportunity moves to `MANUAL_REVIEW`.
7. **Legacy Bridge Retirement Gate:** Only after Owner physical Android qualification sign-off is `packages/quant_agent_bridge/` archived to `archive/infra-1.0-feishu-final`.
