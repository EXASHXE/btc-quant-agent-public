# QUANT Infrastructure 2.0 — Normative Contracts (`INFRA20_CONTRACTS`)

**Contract ID:** `ARCH-INFRA20-CONTRACTS-V1`
**Gate Status:** `GATE_G0_OWNER_APPROVED` (`2026-12-12 UTC+08`)
**Audit Provenance:** Reconciled from `PKG-INFRA20-A01-ARCH-AUDIT` (T3 Codex `gpt-6.3-astra`) and independent cross-family Neon WEB QA receipt `QA-NEON-INFRA20-A01-20261212-R1` (`ACCEPTED_WITH_OPTIMIZATIONS`).
**Scope:** Binding interface, topology, security, SQLite ownership, notification, AI Option C-lite, `TRADE-02` simulation-only, and `StrategyPluginV2` contracts. **This document does not itself dispatch tasks, enable live trading, grant credential reads, or open Holdout.**

---

## 1. Target Repository & Package Topology

INFRA-2.0 preserves the pure-stdlib deterministic Core Base while decoupling all presentation, HTTP/SSE gateway, OS push, AI workbench, and automation-worker code into clean-slate `apps/` projects:

- **Pure-Stdlib Core Base (`packages/` — zero third-party dependencies, enforced by `test_s6_dependencies.py`):**
  - `quant_runtime`: Runtime paths, configuration, and `quantctl`.
  - `quant_transport`: Bounded Layer 1 public GETs, Layer 2 read-only signed GETs, Layer 3 transport contracts + `FixtureExchange`, clock/budget guards, and SQLite utilities.
  - `quant_core`: Causal market admission, 5 SHA-256 frozen B2 files, Radar, Guardian, `portfolio_risk.py`, `trade_planner.py`, `strategy_contracts.py`, plus additive `automation_policy.py` (WP-4) and `strategy_v2.py` (WP-5).
- **Clean-Slate Application Layer (`apps/` — independent dependency manifests outside `packages/*/src`):**
  - `apps/quant_api/`: Standalone Python service (`FastAPI` + `uvicorn` + optional provider/MCP adapters) and dedicated `quant-execution-worker` (WP-4).
  - `apps/terminal/`: Mobile-first `Vite + React + TypeScript + TradingView Lightweight Charts` web terminal packaged into a native Android APK via **Capacitor** (WP-6).
- **Legacy `packages/quant_agent_bridge/` Transition & Retirement:**
  - Frozen in place during WP-1 through WP-5 so existing live runtime (`v1.3.0-runtime-f0e8e9e`) remains uninterrupted as a fallback.
  - Reusable zero-Feishu domain logic (`trade_contracts`, `trade_store`, `trade_coordinator`, `manual_journal`, `trade_memory`, `review_reconciliation`, `account_context_provider`) is extracted cleanly into `apps/quant_api/` without carrying Feishu/V6/Hermes coupling.
  - After Owner-verified Android `ntfy` device qualification and WP-6 cutover, legacy `quant_agent_bridge` and Feishu-specific tests are preserved read-only at immutable Git tag `archive/infra-1.0-feishu-final` and removed from active `main`.

---

## 2. Phase I-1 REST & SSE Gateway Contract (`apps/quant_api`)

### 2.1 Common Envelope & Data Conventions
- All financial prices, quantities, fees, funding rates, and R-multiples are serialized as **canonical decimal strings** (never JSON floats).
- All timestamps are **UTC epoch milliseconds** (`*_ms: int`) plus optional ISO-8601 UTC display strings (`*_utc: str`).
- Every domain payload includes:
  - `schema_version`: e.g., `"INFRA20_V1"`
  - `as_of_ms`: authoritative observation timestamp (or `null` if unavailable)
  - `freshness_status`: `"AVAILABLE" | "STALE" | "UNAVAILABLE" | "REVOKED"`
  - `provenance`: source store / publication digest reference (never raw host filesystem paths or credentials)

### 2.2 REST Endpoints

| Endpoint | Scope Required | Phase | Purpose & Determinism Guarantee |
|---|---|---|---|
| `GET /v1/health` | None (loopback/proxy health) | I-1 | Process liveness, build/git pin, `TRADE_MODE`, read-only DB probe status |
| `GET /v1/market` | `public_read` | I-1 | Multi-symbol panorama (`BTCUSDT`, `ETHUSDT`, `SOLUSDT`, opt-in `HYPEUSDT`/`LINKUSDT`), MTF regimes, funding, OI, spread proxy, freshness |
| `GET /v1/bars` | `public_read` | I-1 | Bounded finalized OHLCV bars (`symbol`, `frame` in `5m|15m|1h|4h|1d`, `limit<=500`), explicit `cutoff_ms` and source provenance; never mixes unclosed bars as finalized evidence |
| `GET /v1/opportunities` | `public_read` | I-1 | Active and recent opportunities with `episode_id`, `revision`, `market_status`, `strategy_id`, geometry, expiry, and advisory status |
| `GET /v1/opportunities/{episode_id}` | `public_read` | I-1 | Detailed deterministic setup/trigger evidence, invalidation levels, and watchlist/journal linkage |
| `GET /v1/risk` | `private_read` | I-1 | Sanitized Layer 2 account snapshot (incl. off-universe nonzero positions), Guardian normal/Algo protective coverage, and portfolio Fixed-R budget |
| `GET /v1/incidents` | `public_read` | I-1 | Open and historical Guardian/operational incidents with acknowledgment status |
| `GET /v1/ops` | `public_read` | I-1 | Radar/Guardian cycle heartbeats, rolling `TLS_OR_WIRE_FAILURE` rate, SQLite domain health/sizes, and AI token/cost summary |
| `POST /v1/trade/preview` | `public_read` *(optional `private_read` for equity)* | I-1 | Pure deterministic calculation via `quant_core.trade_planner.plan_trade` + `portfolio_risk`; accepts user parameter tweaks (size/risk R, leverage, order type, limit price, multi-TP/SL) and returns normalized legs, fees, net R:R, `plan_sha256`, `valid`, and `rejection_reasons`. **Zero order submission.** |
| `GET /v1/events` | `public_read` *(private events gated by `private_read`)* | I-1 | Authenticated SSE stream via `fetch()` + `ReadableStream` (not browser `EventSource`, which cannot attach `Authorization` headers). Emits `id`, `event`, and minimal JSON delta with reconnect `Last-Event-ID` cursor; clients reload authoritative REST snapshot on cursor gap. |
| `POST /v1/ai/runs` | `ai_advisory` | I-2 | Bounded Option C-lite streaming advisory run (SSE token/tool/draft events); deterministic fallback on failure/budget exhaustion |
| `GET /v1/attribution` | `private_read` | I-2 | Separate prospective baseline vs manual tweak vs AI advice vs realized fills (`prospective_scorecard`, `manual_trade_journal`, `exchange_history`) |
| `POST /v1/commands` | `sim_command` *(Step-Up bound)* | I-3 | Versioned, idempotent execution commands (`CONFIRM`, `TWEAK`, `CANCEL`, `SNOOZE`, `DISARM_KILL_SWITCH`), strictly `SIMULATION`-only until separate live activation |

### 2.3 Network, CORS & Authentication Boundary (`B02`, `B03`, `QA-INFRA-F02`)
- **Binding:** `quant-api` binds strictly to `127.0.0.1` (never `0.0.0.0`). Remote Android/desktop access terminates TLS at a private-network reverse proxy (e.g., Tailscale Serve / Caddy over WireGuard).
- **CORS Policy:** Explicit `Origin` allowlist configured from day one (including local dev web origin, Tailscale HTTPS origin, `https://localhost`, and `capacitor://localhost` for Capacitor Android WebView). Wildcard `*` is **prohibited**. Responses include `Vary: Origin`, `Access-Control-Allow-Headers: Authorization, Content-Type, Last-Event-ID, X-Idempotency-Key`, and explicit preflight handling plus verified `ReadableStream` chunk flushing.
- **Scoped Bearer Auth:** Short-lived bearer tokens stored in memory (Web) or Android Keystore (Capacitor) — never in URL query strings, cookies, or logs. Scopes are separated (`public_read`, `private_read`, `ai_advisory`, `sim_command`, `live_command_disabled`) with server-side device revocation in `terminal_app.sqlite`.
- **Step-Up Confirmation (WP-4/WP-6):** High-risk commands bind `(principal, intent_id, revision, plan_sha256, account_scope, nonce, expires_at_ms)` using server-verified TOTP or a verifiable hardware/biometric challenge-response; client-reported biometric booleans alone grant zero authority.

---

## 3. SQLite Read/Write Ownership & Concurrency Contract (`B16`)

- **No Blanket WAL Migration:** Existing production SQLite domains preserve `PRAGMA journal_mode=DELETE` and `require_delete_journal` checks (`quant_transport/sqlite_util.py`).
- **Zero Long-Lived DB Locks:** `quant-api` materializes bounded snapshots via short `open_readonly_sqlite(..., query_only=ON)` reads and closes connections **before** flushing SSE frames.
- **Strict Single-Writer Separation:**
  - Existing 6 core domains (`operator/decision.sqlite`, `operator/market_evidence.sqlite`, `radar/radar_ops.sqlite`, `radar/guardian_ticks.sqlite`, `radar/prospective_scorecard.sqlite`, `radar/account_context.sqlite`) are **strictly read-only** for `quant-api` and `quant-execution-worker`.
  - `operator/manual_trade_journal.sqlite` uses short `BEGIN IMMEDIATE` single-writer transactions via `manual_journal.py`.
  - `terminal/terminal_app.sqlite` *(new, app ID `0x51544150` v1)* is exclusively owned by `quant-api` (device token revocations, notification log/receipts, AI sessions, extended trade memory, attribution snapshots, kill-switch/allowlist settings).
  - `execution/trade_execution.sqlite` *(WP-4, `DELETE` journal mode)* is exclusively owned by `quant-execution-worker`; `quant-api` has read-only visibility and submits commands through a bounded durable command boundary.

---

### Phase I-1 Workspace compatibility amendment

The original G0 pin is preserved in Git history. The later Owner-approved `PKG-INFRA20-P1-API-PUSH` amendment adds one compatibility source to the six Core read-only domains: `workspace/workspace_state.sqlite` (application ID `0x51575354`, version 1, DELETE journal mode). Use short query-only projections of `guardian_incidents`, `guardian_incident_notifications`, and `opportunity_watchlist` for incident lifecycle and opportunity linkage; do not import the Feishu/legacy bridge or write to the Workspace store. If human acknowledgment evidence is absent, return `UNKNOWN`; transport/provider acknowledgment alone is not human acknowledgment. The seventh source does not create a tenth deployed domain or extend other task permissions.

## 4. Android System Push Contract (`PushNotifier` & `ntfy`) (`B04`)

- **Complete Feishu Retirement Target:** Zero operational Feishu cards, callbacks, or WeChat fallbacks once Android delivery passes separately authorized target-device qualification.
- **Severity Channels:**
  - `CRITICAL`: Guardian missing-stop / liquidation-buffer / kill-switch alarms (immediate dispatch, acknowledgment tracking, bounded escalation; OS DND bypass conditional on user-granted Android permission).
  - `OPPORTUNITY`: Opaque `episode_id`, symbol, direction, expiry timestamp, and app deep link (collapses superseded revisions; suppresses expired alerts).
  - `INFO`: Execution fill, expiry, or disarm receipts (deduplicated/batched).
- **Privacy & Delivery Evidence:** Never include private balances, raw PnL, API keys, or host paths in push bodies. Persist distinct delivery states in `terminal_app.sqlite`: `ATTEMPTED -> PROVIDER_ACK -> DEVICE_RECEIPT -> HUMAN_ACTION`.
- **Unattended Policy:** Missing notification delivery evidence **cannot** be treated as human awareness; if configured delivery evidence is absent before `T_wait` expiry, the opportunity defaults to manual review rather than silent unattended execution.
- **Phase Rollout:** Phase I-1 uses authenticated self-hosted `ntfy` over private HTTPS with the Android `ntfy` client; Phase I-4 integrates Capacitor native Android notification / UnifiedPush reception qualified against real target-device standby, reboot, and roaming conditions.

---

## 5. Frontend Capacitor-Ready Contract (`apps/terminal`)

- **Stack:** `Vite + React + TypeScript + Tailwind + TradingView Lightweight Charts` (mobile-first 4-Tab layout: Panorama / Opportunities & Ticket / Account & Guardian / AI & Ops; responsive multi-column on desktop).
- **Day-1 Platform Adapter Interfaces (`src/platform/`):**
  - `ApiClient`: configurable `API_BASE_URL`, `Authorization: Bearer`, authenticated streaming `fetch()` SSE with cursor recovery.
  - `PushClient`: `ntfy` link/subscription (Web) -> Capacitor push/UnifiedPush receiver (Android).
  - `SecureStorage`: volatile memory storage (Web) -> Android Keystore plugin (Capacitor).
  - `StepUpAuth`: TOTP challenge (Web) -> Android Biometric-unlocked key challenge (Capacitor).
  - `AppLifecycle`: foreground/background reconnect and stale-snapshot refresh.

---

## 6. Pluggable AI Option C-Lite Contract (WP-3) (`B05`)

- **Typed Tool Layer (`apps/quant_api/src/quant_api/agent/tools.py`):** Exactly 6 fixed-schema tools: `get_market_context`, `get_opportunities`, `get_risk_summary`, `get_journal_summary`, `get_scorecard`, and `draft_trade_plan` (draft-only preview; never submits orders or promotes `WATCH`/`NO_SETUP` to `EXECUTABLE`). Zero filesystem, shell, raw SQL, or secret access.
- **Untrusted Data Isolation:** Journal notes, user tweaks, and retrieved memories are explicitly fenced as untrusted data; prompt-injection attempts cannot trigger state mutations.
- **3-Tier Structured Memory:** (1) Ephemeral Episode working context keyed by `(episode_id, revision)`, (2) Personal trade memory extending `trade_memory.py` with explicit Owner approval/expiry/correction (no autonomous memory writes), (3) Deterministic rolling 7–30d Regime aggregates derived from approved market evidence. No vector database in initial releases.
- **Bounded Loop & Optional MCP:** Single-provider streaming loop capped at `<= 3` tool rounds and `<= 6` tool calls per request with truthful provider/estimated/unknown token usage and deterministic fallback. Thin `mcp_server.py` wraps the exact same `tools.py` once tools pass QA, enabling optional external Hermes/Codex integration without coupling UI transport to Hermes.

---

## 7. `TRADE-02` Simulation-Only & `StrategyPluginV2` Contracts

### 7.1 `TRADE-02` Controlled Timeout-Auto Contract (WP-4) (`B06–B14`, `QA-INFRA-F03`)
- **Release Default:** `TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`, `LIVE_TRADING=FALSE`. All WP-4 execution targets `SIMULATION` (`FixtureExchange`) only; live venue verification and activation remain separate Owner grants.
- **Mandatory `TRADE-01` Fixes Before Any Automation:**
  - `B09`: Derive residual exposure from cumulative confirmed `executed_qty > 0` even when an entry ends `CANCELED` or `EXPIRED`, ensuring protective stops are submitted/reconciled.
  - `B10`: Submit/verify protective `SL` **before** `TP` legs; hard-reject missing `SL` in automated plans.
  - `B12`: Add dedicated `quant_core/automation_policy.py` (separate from `CONSERVATIVE_PILOT` / `STANDARD` manual bounds).
- **Single Execution Owner & Concurrency (`B07`, `B08`, `QA-INFRA-F03`):** Dedicated `quant-execution-worker` daemon owns `PENDING_USER_ACTION(ttl=T_wait)` deadlines, atomic revision claims (`BEGIN IMMEDIATE`, network I/O strictly outside SQLite transactions), `PRE_AUTO_RECHECK`, and 60s protected-limit TTL reconciliation. User tweaks invalidate prior revision authorization and switch that revision to `MANUAL_REVIEW`. Process restarts move overdue `PENDING_USER_ACTION` rows to `MANUAL_REVIEW` (never catch-up auto-execute).
- **Simulation Risk Baseline (All Parameterized; Recalibrate to Real Layer 2 Account Before Any Live Use):**
  - Single-trade auto risk: `0.5%` Fixed-R default (`1.0%` hard cap); notional cap `min(1.5 * equity, abs_usdt_cap)` (missing `abs_usdt_cap` fails closed).
  - Margin/leverage lock: verify compatible `ISOLATED` configuration (`<= 3x` default, `<= 5x` hard cap); exclude incompatible symbols — never mutate account margin/leverage automatically (`B11`).
  - Portfolio & concurrency: max `2` concurrent auto positions (incl. reserved entries), total portfolio risk `<= 6%` (incl. manual and off-universe positions).
  - `PRE_AUTO_RECHECK` drift guard: evaluate both `drift_R = abs(quote - entry) / abs(entry - stop) <= 0.25` and approved absolute entry/spread bounds; protected limit order (`<= 0.15%` slippage buffer, `60s` TTL, record `EXPIRED_UNFILLED` — never market-chase).
  - Auto-disarm & Kill Switch: `-2.0R` daily drawdown, repeated `UNKNOWN` protection states, or sustained `TLS_OR_WIRE_FAILURE`/clock drift auto-disarms to manual mode; persistent server-side global Kill Switch blocks new risk-increasing commands while preserving protective stops and reconciliation.
  - Strategy allowlist: defaults to `[]`; `SHADOW_ONLY` and unvalidated strategies are hard-blocked at code level from Layer 3.

### 7.2 `StrategyPluginV2` Additive ABI (WP-5) (`B15`)
- Pure-stdlib additive `quant_core/strategy_v2.py` defining `CausalMarketFrameV2`, `StrategySignalV2`, and `StrategyPluginV2` with a thin adapter to existing `StrategyProtocol` (preserving V1 signatures, 5 frozen B2 SHA-256 digests, and zero `quant_core -> quant_research` imports).
- Feature graduation is strictly demand-driven per approved research candidate manifest with golden-vector numerical parity — explicitly accounting for verified `B15` gaps (`realized_vol_24h_equiv` requires 289 closes on `5m` / 97 on `15m`, and `quant_core/usd_m.py:mark()` currently omits `premium_close`).
- `L4 Forward Shadow` executes in an isolated shadow lane writing to `prospective_scorecard.sqlite` with hard code-level isolation from Layer 3 execution.
- Research 2.2 uses the [ratified research blueprint](../project/STRATEGY_RESEARCH_2_2_BLUEPRINT.md). The approved inference ABI and TRADE-02 simulation limits remain intact; candidate-specific position/order-aware lifecycle evolution and parity are demand-driven. These product constraints are not universal offline research limits.

---

## 8. Consolidated 7-Package Roadmap (`WP-0..WP-6`)

| Package ID | Phase | Primary Scope | Worker Route / Independent QA |
|---|---|---|---|
| `PKG-INFRA20-G0-GOVERNANCE` | Gate G0 | Governance doc deltas + `INFRA20_CONTRACTS.md` | `Neon WEB` / Owner Approval |
| `PKG-INFRA20-P1-API-PUSH` | Phase I-1 | Clean-slate `apps/quant_api` read-only API/SSE + `POST /v1/trade/preview` + `ntfy` Push | `AGY Neon` (primary) / `Astra Local` QA |
| `PKG-INFRA20-P1-TERMINAL` | Phase I-1 | Clean-slate `apps/terminal` mobile-first Web UI + Capacitor platform adapters | `AGY Neon` (primary) / `Astra Local` QA |
| `PKG-INFRA20-P2-AGENT-AI` | Phase I-2 | Option C-lite AI tools, 3-tier memory, bounded loop, optional MCP + AI/Attribution UI | `AGY Neon` (primary) / `Astra Local` QA |
| `PKG-INFRA20-P3-TRADE02` | Phase I-3 | `B09`/`B10`/`B12` fixes, `quant-execution-worker`, `FixtureExchange` faults + Sim UI | `Astra` (high-difficulty) / `Neon WEB` QA |
| `PKG-INFRA20-P3-STRATEGY-ABI` | Phase I-3 | Additive `StrategyPluginV2` ABI, `L4 Shadow`, demand-driven feature parity | `AGY Neon` (primary) / `Astra Local` QA |
| `PKG-INFRA20-P4-ANDROID-CUTOVER` | Phase I-4 | Capacitor Android APK, ops/backup rehearsal, Feishu-free workers + legacy Bridge archival | `AGY Neon` (primary) / `Astra Local` QA |
