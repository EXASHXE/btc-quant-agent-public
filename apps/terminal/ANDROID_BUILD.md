# QUANT Terminal — Capacitor Android Build & Qualification Guide (`INFRA-2`)

This document describes how to package `apps/terminal` (`Vite + React + TypeScript` R4.2 TOTK UI) into a native Android APK via **Capacitor** and complete Owner target-device qualification.

## 1. Offline-Verified Scaffolding (Included in Repository)
- [`capacitor.config.ts`](./capacitor.config.ts): Capacitor app identity (`com.quant.terminal`), `webDir: "dist"`, `https://localhost` WebView origin (matching `apps/quant_api` CORS allowlist `https://localhost` & `capacitor://localhost`), and notification plugin config.
- [`src/platform/pushClient.ts`](./src/platform/pushClient.ts): `CapacitorPushClient` bridge for native Android Push / UnifiedPush delivery events that posts authentic `DEVICE_RECEIPT` evidence to `POST /v1/notifications/receipt` (Web UI never fabricates `DEVICE_RECEIPT`).
- [`src/platform/secureStorage.ts`](./src/platform/secureStorage.ts): `CapacitorSecureStorage` hook for Android Keystore/Preferences token persistence vs volatile `MemorySecureStorage` on Web.
- [`src/platform/confirmAction.ts`](./src/platform/confirmAction.ts) & [`src/platform/stepUpAuth.ts`](./src/platform/stepUpAuth.ts): Lean explicit-confirmation guard (`confirm: true` + `idempotency_key`) for high-impact `SIMULATION` commands (`CONFIRM`, `FLATTEN_REDUCE_ONLY`, `ARM_KILL_SWITCH`, `DISARM_KILL_SWITCH`).
- [`src/platform/appLifecycle.ts`](./src/platform/appLifecycle.ts): `CapacitorLifecycle` native `appStateChange` resume hook triggering authoritative REST snapshot + SSE reconnect on foreground resume.

## 2. Online Android APK Build Steps (Requires Android SDK / JDK 17 / Gradle)
Because this repository's QA runs strictly offline without downloading Capacitor/Gradle artifacts, run the following on a build host with network access and Android SDK installed:

```bash
cd apps/terminal
npm run build
npm install @capacitor/core @capacitor/cli @capacitor/android @capacitor/app @capacitor/push-notifications @capacitor/preferences
npx cap add android
npx cap sync android
cd android && ./gradlew assembleDebug
```

Generated APK path: `apps/terminal/android/app/build/outputs/apk/debug/app-debug.apk`.

## 3. Target-Device Qualification Checklist (Owner Sign-Off Required Before Legacy Feishu Retirement)
1. **Private Transport:** Connect the Android device over private Tailscale/WireGuard HTTPS proxy to `quant-api` (`127.0.0.1:8765`) with optional personal `Bearer` token configured.
2. **4-State Push Delivery Proof (`S1-04` / `S1-08`):**
   - Trigger a `CRITICAL` simulation alert (`ARM_KILL_SWITCH` or Guardian alert) through self-hosted `ntfy` / UnifiedPush.
   - Verify distinct `ATTEMPTED -> PROVIDER_ACK -> DEVICE_RECEIPT -> HUMAN_ACTION` states in `terminal_app.sqlite`.
   - Verify reception under Android Doze/standby, device reboot, and Wi-Fi ↔ cellular roaming.
3. **Release Safety:** Confirm `TRADE_MODE=DISABLED` default on production host; `SIMULATION` commands operate exclusively on `FixtureExchange`; `LIVE_OWNER_CONFIRMED` remains blocked until Phase II `PILOT-1`.
4. **Legacy Bridge Retirement Gate:** Only after Owner physical Android qualification sign-off is `packages/quant_agent_bridge/` archived to `archive/infra-1.0-feishu-final`.
