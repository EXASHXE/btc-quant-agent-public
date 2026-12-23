# QUANT Infrastructure 2.0 — Normative Contracts (`INFRA20_CONTRACTS`)

**Contract ID:** `ARCH-INFRA20-CONTRACTS-V1.2`
**Gate Status:** `GATE_G0_OWNER_APPROVED` (`2026-12-12 UTC+08`) · **R2.2 & Lean Single-Owner Amendment:** `2026-12-18 UTC+08` · **Dual-Track Status Sync:** `2026-12-23 UTC+08`
**Audit & Delivery Provenance:** Reconciled from `PKG-INFRA20-A01-ARCH-AUDIT` (Astra), `QA-NEON-INFRA20-A01-20261212-R1` (`ACCEPTED_WITH_OPTIMIZATIONS`), Gate `J1` `EXEC-LAB` (`0dab1f0`), `INFRA-1` (`7176a3a`), `INFRA-2` (`839756c` / `d81c292`), Stage A converged runtime + Android UnifiedPush APK (`feat/infra20-runtime-converged-20261221 @ 967fb69` over `e60f7f3`), and decoupled offline `P1-B` Binance USD-M live adapter (`feat/infra20-stage-b-adapter-20261221 @ 37f363c`, Astra; Neon QA pending). Upstream `StrategyPluginV2` manifests and pure-stdlib adapters are produced by `quant_research.studio.export` (`13f170f`, `ACCEPT_WITH_ADVISORIES`).
**Scope:** Binding interface, topology, lean single-owner personal security, SQLite ownership, notification, AI Option C-lite, unified `EXEC-LAB`/`TRADE-02` simulation-first kernel, `StrategyPluginV2` ABI, and Phase II Live Pilot acceptance contracts. **This document does not itself dispatch tasks, enable live trading, grant credential reads, or open Holdout.**

---

## 1. Target Repository & Package Topology

INFRA-2.0 preserves the pure-stdlib deterministic Core Base while decoupling all presentation, HTTP/SSE gateway, OS push, AI workbench, and automation-worker code into clean-slate `apps/` projects:

- **Pure-Stdlib Core Base (`packages/` — zero third-party dependencies, enforced by `test_s6_dependencies.py`):**
  - `quant_runtime`: Runtime paths, configuration, and `quantctl`.
  - `quant_transport`: Bounded Layer 1 public GETs, Layer 2 read-only signed GETs, Layer 3 transport contracts + `FixtureExchange`, clock/budget guards, and SQLite utilities.
  - `quant_core`: Causal market admission, 5 SHA-256 frozen B2 files, Radar, Guardian, `portfolio_risk.py`, `trade_planner.py`, `strategy_contracts.py`, plus additive `strategy_v2.py` (`INFRA-1`), `execution_kernel.py` + `automation_policy.py` (`INFRA-2`).
- **Clean-Slate Application Layer (`apps/` — independent dependency manifests outside `packages/*/src`):**
  - `apps/quant_api/`: Standalone Python service (`FastAPI` + `uvicorn` + optional provider/MCP adapters) and dedicated `quant-execution-worker` (`INFRA-2`).
  - `apps/terminal/`: Mobile-first `Vite + React + TypeScript + TradingView Lightweight Charts` web terminal (`INFRA-1` with Owner-confirmed R4.2 TOTK theme) packaged into a native Android APK via **Capacitor** (`INFRA-2`).
- **Legacy `packages/quant_agent_bridge/` Transition & Retirement:**
  - Frozen in place during `INFRA-1` and `INFRA-2` bring-up so existing live runtime (`v1.3.0-runtime-f0e8e9e`) remains uninterrupted as a fallback.
  - Reusable zero-Feishu domain logic (`trade_contracts`, `trade_store`, `trade_coordinator`, `manual_journal`, `trade_memory`, `review_reconciliation`, `account_context_provider`) is extracted cleanly into `apps/quant_api/` without carrying Feishu/V6/Hermes coupling.
  - After Owner-verified Android `ntfy` device qualification and `INFRA-2` cutover, legacy `quant_agent_bridge` and Feishu-specific tests are preserved read-only at immutable Git tag `archive/infra-1.0-feishu-final` and removed from active `main`.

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
| `GET /v1/opportunities` | `public_read` | I-1 | Strategy-agnostic active/recent opportunities across eligible and Shadow lanes (`episode_id`, `revision`, `market_status`, `strategy_id`, `strategy_version`, `spec_sha256`, `observation_mode`, `exit_policy`, `execution_hint`, `filter_meta`, `batch_sync_count`, geometry, expiry, advisory status) |
| `GET /v1/opportunities/{episode_id}` | `public_read` | I-1 | Detailed deterministic setup/trigger/exit-policy evidence, invalidation levels, distilled/filter metadata (if any), and watchlist/journal linkage |
| `GET /v1/risk` | `private_read` | I-1 | Sanitized Layer 2 account snapshot (incl. off-universe nonzero positions), Guardian normal/Algo protective coverage, portfolio Fixed-R budget, plus unified `account_state` (`READY|REDUCE_ONLY|RECOVERY_REQUIRED|HALTED`), active risk locks, and UTC daily-loss utilization |
| `GET /v1/incidents` | `public_read` | I-1 | Open and historical Guardian/operational/reconciliation incidents with acknowledgment status |
| `GET /v1/ops` | `public_read` | I-1 | Radar/Guardian/Execution-Worker heartbeats, rolling `TLS_OR_WIRE_FAILURE` rate, SQLite domain health/sizes, active strategy manifest hashes, and AI token/cost summary |
| `POST /v1/trade/preview` | `public_read` *(optional `private_read` for equity)* | I-1 | Pure deterministic calculation via `quant_core.trade_planner.plan_trade` + `portfolio_risk` / `execution_kernel`; accepts parameter tweaks (size/risk tier/R, leverage, `MARKET|LIMIT|POST_ONLY_TTL`, limit price, mandatory SL, **optional** `tp_targets` or dynamic `exit_policy`, optional `strategy_id` & cached/verified venue filters) and returns normalized legs, Maker/Taker fees, net R:R (when fixed TP exists, else `null` with `exit_policy_summary`), `plan_sha256`, `valid`, and `rejection_reasons`. **Zero order submission.** |
| `GET /v1/events` | `public_read` *(private events gated by `private_read`)* | I-1 | Authenticated SSE stream via `fetch()` + `ReadableStream` (not browser `EventSource`, which cannot attach `Authorization` headers). Emits `id`, `event`, and minimal JSON delta with reconnect `Last-Event-ID` cursor; clients reload authoritative REST snapshot on cursor gap. |
| `POST /v1/ai/runs` | `ai_advisory` | `INFRA-1` | Bounded Option C-lite streaming advisory run (SSE token/tool/draft events); deterministic fallback on failure/budget exhaustion |
| `GET /v1/attribution` | `private_read` | `INFRA-1` / `INFRA-2` | Decompose prospective baseline vs strategy/filter/exit variant vs execution lift (`Observed - Shadow`, wired in `INFRA-2`) vs manual tweak vs AI advice vs realized fills (`prospective_scorecard`, `execution_events`, `manual_trade_journal`, `exchange_history`) |
| `POST /v1/commands` | `sim_command` *(Step-Up bound; `live_command` disabled until `PILOT-1` Owner grant)* | `INFRA-2` | Versioned, idempotent execution commands (`CONFIRM`, `TWEAK`, `CANCEL`, `SNOOZE`, `FLATTEN_REDUCE_ONLY`, `ARM_KILL_SWITCH`, `DISARM_KILL_SWITCH`, `TRIGGER_RECONCILE`), strictly `SIMULATION`-only until separate Phase II live activation |

### 2.3 Network, CORS & Lean Single-Owner Auth (`B02`, `B03`, `V1.2` De-Hardening)
- **Binding & Dev Ergonomics:** `quant-api` binds strictly to `127.0.0.1` (never `0.0.0.0`), with interactive `/docs` and `/openapi.json` enabled locally. Remote Android/desktop access terminates TLS at a private-network reverse proxy (e.g., Tailscale Serve / Caddy over WireGuard).
- **CORS Policy:** Standard `CORSMiddleware` with explicit `Origin` allowlist (`http://localhost:5173`, `http://127.0.0.1:5173`, `http://localhost:4173`, `http://127.0.0.1:4173`, `https://localhost`, `capacitor://localhost`, plus configured private origins; wildcard `*` prohibited) and `Access-Control-Allow-Headers: Authorization, Content-Type, Last-Event-ID, X-Idempotency-Key`. No custom 403 `OriginBoundary` blocking curl or local tools.
- **Lean Single-Owner Auth (Zero Multi-Tenant Ceremony):** Optional personal `Config.api_token` (or persistent personal tokens in `terminal_app.sqlite` without 24h forced expiry caps, 43-char regexes, or 5-scope permission matrices). When `api_token is None` on `127.0.0.1`, local loopback requests are accepted frictionlessly (`auth_mode="LOCAL_LOOPBACK"`); when a token is configured or supplied, it is verified via constant-time comparison (`hmac.compare_digest` / hash lookup) and grants full personal access. Query-string tokens remain rejected (`401`). Local `account_context.sqlite` reads require no `private_approval_sha256` time-window ceremony. Live execution is gated strictly by `TRADE_MODE`, never by scope strings.
- **Explicit Command Confirmation (`INFRA-2`):** High-impact `SIMULATION` commands (`CONFIRM`, `FLATTEN_REDUCE_ONLY`, `ARM_KILL_SWITCH`, `DISARM_KILL_SWITCH`) require `idempotency_key` + explicit `confirm: true` paired with an explicit UI confirmation control — no server-side TOTP or cryptographic hardware-biometric challenge-response ceremony.

---

## 3. SQLite Read/Write Ownership & Concurrency Contract (`B16`)

- **No Blanket WAL Migration:** Existing production SQLite domains preserve `PRAGMA journal_mode=DELETE` and `require_delete_journal` checks (`quant_transport/sqlite_util.py`).
- **Zero Long-Lived DB Locks:** `quant-api` materializes bounded snapshots via short `open_readonly_sqlite(..., query_only=ON)` reads and closes connections **before** flushing SSE frames.
- **Strict Single-Writer Separation:**
  - Existing 6 core domains (`operator/decision.sqlite`, `operator/market_evidence.sqlite`, `radar/radar_ops.sqlite`, `radar/guardian_ticks.sqlite`, `radar/prospective_scorecard.sqlite`, `radar/account_context.sqlite`) are **strictly read-only** for `quant-api` and `quant-execution-worker`.
  - `operator/manual_trade_journal.sqlite` uses short `BEGIN IMMEDIATE` single-writer transactions via `manual_journal.py`.
  - `terminal/terminal_app.sqlite` *(new, app ID `0x51544150` v1)* is exclusively owned by `quant-api` (device token revocations, notification log/receipts, AI sessions, extended trade memory, attribution snapshots, kill-switch/allowlist settings).
  - `execution/trade_execution.sqlite` *(`INFRA-2`, `DELETE` journal mode)* is exclusively owned by `quant-execution-worker`; `quant-api` has read-only visibility and submits commands through a bounded durable command boundary.

---

### Phase I-1 Workspace compatibility amendment

The original G0 pin is preserved in Git history. The later Owner-approved `PKG-INFRA20-P1-API-PUSH` amendment adds one compatibility source to the six Core read-only domains: `workspace/workspace_state.sqlite` (application ID `0x51575354`, version 1, DELETE journal mode). Use short query-only projections of `guardian_incidents`, `guardian_incident_notifications`, and `opportunity_watchlist` for incident lifecycle and opportunity linkage; do not import the Feishu/legacy bridge or write to the Workspace store. If human acknowledgment evidence is absent, return `UNKNOWN`; transport/provider acknowledgment alone is not human acknowledgment. The seventh source does not create a tenth deployed domain or extend other task permissions.

## 4. Android System Push Contract (`PushNotifier` & `ntfy`) (`B04`)

- **Complete Feishu Retirement Target:** Zero operational Feishu cards, callbacks, or WeChat fallbacks once Android delivery passes separately authorized target-device qualification.
- **Severity Channels:**
  - `CRITICAL`: Guardian missing-stop / liquidation-buffer / kill-switch alarms (immediate dispatch, acknowledgment tracking, bounded escalation; OS DND bypass conditional on user-granted Android permission).
  - `OPPORTUNITY`: Opaque `episode_id`, symbol, direction, expiry timestamp, and app deep link (collapses superseded revisions; suppresses expired alerts).
  - `INFO`: Execution fill, expiry, or disarm receipts (deduplicated/batched).
- **Privacy & Delivery Evidence:** Push bodies use a finite grammar carrying opaque `key=<dedupe_key> rev=<revision>` correlation tokens (plus `episode`/`symbol`/`direction`/`expires_ms` for opportunities) and never include secrets, API keys, raw balances, or host paths (no paranoid trading-word blacklists). Persist distinct delivery states in `terminal_app.sqlite`: `ATTEMPTED -> PROVIDER_ACK -> DEVICE_RECEIPT -> HUMAN_ACTION`. Direct `HUMAN_ACTION` confirmation is permitted from the Terminal UI after `ATTEMPTED | PROVIDER_ACK | DEVICE_RECEIPT` without ever fabricating `DEVICE_RECEIPT`.
- **Unattended Policy:** Missing notification delivery evidence **cannot** be treated as human awareness; if configured delivery evidence is absent before `T_wait` expiry, the opportunity defaults to `MANUAL_REVIEW` rather than silent unattended execution.
- **Phase Rollout & Zero-Firebase Android:** Supports authenticated self-hosted `ntfy` over private HTTPS (plus loopback HTTP for local testing) via optional CLI `--ntfy-*` flags (`OfflineNoopPushAdapter` default). Native Android uses **UnifiedPush/`ntfy` + Kotlin `BroadcastReceiver` + `WorkManager`** (`apps/terminal/android-native/`, zero Firebase/GMS dependency) posting authentic `DEVICE_RECEIPT` even under Doze, force-stop, or post-reboot, qualified via `T1–T6` on target hardware.

---

## 5. Frontend Capacitor-Ready Contract (`apps/terminal`)

- **Stack:** `Vite + React + TypeScript + Tailwind + TradingView Lightweight Charts` (mobile-first 4-Tab layout: Panorama / Opportunities & Ticket / Account & Guardian / AI & Ops; responsive multi-column on desktop).
- **Owner-Confirmed Visual Baseline (`PKG-INFRA20-UI-R42-TOTK-POLISH`):** Port Daybreak (`ancient-light`) and Ouroboros dark jade design tokens, typography, and calendar/panel ergonomics from `ui-lab/evidence/PKG-INFRA20-UI-R42-TOTK-POLISH/` (preview baseline `QUANT-R42-TOTK-Mobile-v3.html`) into `apps/terminal`, then adapt components functionally for multi-strategy cards (dynamic `exit_policy`, `SHADOW` vs `ELIGIBLE` lane badges, `batch_sync_count`), optional-TP preview tickets, execution/account state banners (`DISABLED` | `SIMULATION` | `LIVE_PILOT`), daily-loss meter (`D0/D1/D2`), and explicit-confirm Kill Switch & EXEC-08 Reconcile controls.
- **Day-1 Platform Adapter Interfaces (`src/platform/`):**
  - `ApiClient`: configurable `API_BASE_URL`, optional `Authorization: Bearer` (frictionless on local loopback), authenticated streaming `fetch()` SSE with cursor recovery, and `POST /v1/commands` with `X-Idempotency-Key`.
  - `PushClient`: `ntfy` link/subscription (Web) -> Capacitor UnifiedPush/`ntfy` receiver parsing `key`/`rev` for authentic `DEVICE_RECEIPT` (Android).
  - `SecureStorage`: volatile memory storage (Web) -> Capacitor `Preferences` (`quant_api_base_url` + `quant_personal_api_token`) shared with native `WorkManager` receipt poster (Android).
  - `ConfirmAction`: lean explicit-confirmation guard (`confirm: true` + `idempotency_key`) for high-impact `SIMULATION` commands.
  - `AppLifecycle`: foreground/background reconnect and stale-snapshot refresh.

---

## 6. Pluggable AI Option C-Lite Contract (`INFRA-1`) (`B05`)

- **Typed Tool Layer (`apps/quant_api/src/quant_api/agent/tools.py`):** Exactly 6 fixed-schema, strategy-agnostic tools: `get_market_context`, `get_opportunities` (returns `strategy_id`, `strategy_version`, `exit_policy`, `execution_hint`, `filter_meta`, `observation_mode`), `get_risk_summary` (includes `account_state`, active risk locks, UTC daily-loss headroom, and Algo protection coverage), `get_journal_summary`, `get_scorecard` (includes `execution_lift` and Shadow lane comparison), and `draft_trade_plan` (draft-only preview supporting optional TP / dynamic exit policies; never submits orders or promotes `WATCH`/`NO_SETUP`/`SHADOW` to `EXECUTABLE`). Zero filesystem, shell, raw SQL, or secret access.
- **Practical Sanitization (Zero Regex Theater):** Redact real secrets/keys and raw host paths on output (`fencing.py`), without wrapping the owner's own journal notes or personal memories in `<UNTRUSTED_DATA>` XML tags or running brittle prompt-injection regex blacklists.
- **3-Tier Structured Memory:** (1) Ephemeral Episode working context keyed by `(episode_id, revision)`, (2) Personal trade memory extending `trade_memory.py` with direct owner save/update/revoke via `/v1/ai/memory` (zero `403 OWNER_APPROVAL_REQUIRED` HTTP ceremony), (3) Deterministic rolling 7–30d Regime aggregates derived from approved market evidence. No vector database in initial releases.
- **Bounded Loop & Optional MCP:** Single-provider streaming loop capped at `<= 3` tool rounds and `<= 6` tool calls per request with truthful provider/estimated/unknown token usage and deterministic fallback. Thin `mcp_server.py` wraps the exact same `tools.py` once tools pass QA, enabling optional external Hermes/Codex integration without coupling UI transport to Hermes.

---

## 7. Unified Execution Kernel, `StrategyPluginV2` & Phase II Live Pilot Contracts

### 7.1 Unified `EXEC-LAB` ↔ `TRADE-02` Execution & Risk Semantics (`INFRA-2`) (`B06–B14`, `QA-INFRA-F03`)
- **Single Canonical Kernel (Zero Duplication):** Promoted verbatim from Gate `J1`-accepted `fix/v21-exec-lab-safety-r2-20261218 @ 0dab1f0` (`QA-R22-V21-A1-ASTRA-R3`) pure-stdlib core (`contracts`, `filters`, `ledger`, `state_machine`) into `packages/quant_core/src/quant_core/execution_kernel/` + `automation_policy.py` and aligned `packages/quant_transport/src/quant_transport/trade_fixture.py` (`GTX` post-only, TTL fallback, funding, fault injection). Research (`PKG-R22-AC-ENGINE` / `PKG-R22-L3-JOINT`), `quant-execution-worker` (`SIMULATION`), and Phase II Live Pilot execute on the **same** state machine, rounding, fee/funding, and risk-lock math.
- **Atomic Worker Persistence & Engine Quarantine (`P0-S2-03`, `P1-S2-04`):** `quant-execution-worker` commits ledger deltas, staged side-tables, overdue `MANUAL_REVIEW` transitions, `worker_state`, and `command_executions` receipts in **one** `BEGIN IMMEDIATE` SQLite transaction; any commit failure rolls back atomically and quarantines the in-memory engine (refusing all non-recovery writes, marks, opportunities, and polls) until rebuilt from committed SQLite ledger via `EXEC-08` recovery. Out-of-process worker polling pages `terminal_app.sqlite` deterministically in oldest-first `(submitted_ms ASC, rowid ASC)` FIFO order, skipping already-executed keys without mutating `terminal_app.sqlite`.
- **Release Default:** `TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`, `LIVE_TRADING=FALSE`. All Phase I execution targets `SIMULATION` only; Phase II live venue activation requires separate Owner grant and passing `PILOT-1` Stage B (`J4`).
- **Canonical State Machines & Invariants (`EXEC-01..EXEC-10` + `B09`/`B10`/`B12`):**
  - **Order FSM (11 states):** `CREATED -> VALIDATED -> RESERVED -> SUBMIT_UNKNOWN | ACKNOWLEDGED -> PARTIAL -> FILLED`, plus `CANCEL_PENDING`, `CANCELED`, `REJECTED`, `EXPIRED`. `TradeOrderState` in `quant_transport` maps cleanly to these states (adding `CANCEL_PENDING` and `RESERVED`/`SUBMIT_UNKNOWN` fidelity). Deterministic `client_order_id = SHA256(strategy_hash, signal_id, sink, intent_kind, child_seq)[:30]`.
  - **Account FSM (9 states):** `DISABLED`, `BOOTSTRAP`, `RECONCILING`, `READY`, `ACTIVE`, `DEGRADED`, `REDUCE_ONLY`, `HALTED`, `RECOVERY_REQUIRED`.
  - **Ordering & Atomicity:** Persist intent + risk reservation before submit (`EXEC-02`); separate `exchange_event_ns`, `receive_ns`, and monotonic `processing_ns` (`P1-02`); pre-mutation fill validation with atomic rollback (`P0-01`) and idempotent `fill_id` deduplication (`EXEC-03`); unconfirmed cancels retain full risk reservation (`EXEC-04`).
  - **Protection & Reconciliation (`B09`, `B10`, `P0-02`, `EXEC-05..08`):** First partial fill or residual `executed_qty > 0` (even on `CANCELED`/`EXPIRED` entry) immediately requires protective `SL` before any `TP` leg; never cancel an active stop before replacement is confirmed; field-by-field open-order reconciliation (`symbol`, `side`, `order_type`, `reduce_only`, `stop_px`, `remaining_qty`) and strict 7-step restart recovery (`EXEC-08`) entering `READY` only on zero diff.
  - **Fees, Funding & Filters:** 40-digit exact `Decimal` (`ROUND_HALF_EVEN` accounting; `ROUND_FLOOR` qty <= tightest of `target_qty`, `requested_risk`, `granted_risk`, and live caps — `P1-01`). Effective-dated / live-synced `exchangeInfo` filters (`tick_size`, `step_size`, `min_qty`, `max_qty`, `min_notional`, maker/taker fee rates). Explicit `TAKER`, `POST_ONLY_TTL` (`GTX`), and `HYBRID` (adverse-cancel + Taker fallback) execution profiles; markout telemetry (`60s/300s/900s/3600s`) stays strictly diagnostic (never double-subtracted from PnL).
  - **Risk Locks & Daily Loss (`P0-03`, `P0-04`, `C2`):** Durable `RiskStateEvent` stream (persisted in `execution/trade_execution.sqlite` + append-only audit log) decouples risk locks from zero-diff reconciliation. UTC daily-loss policy (`D0` none / `D1` freeze new risk + cancel pending entries / `D2` cancel + reduce-only flatten, parameterized threshold e.g. `-2.0R` or `3.5%` UTC NAV net of external cashflows) persists across restarts and clears only on a clean next UTC day; sticky halts (ledger non-conservation, unconfirmable protection/residual) require explicit Owner disarm. Process restarts move overdue `PENDING_USER_ACTION` rows to `MANUAL_REVIEW`.
  - **Policy Bounds (Parameterized; Separate Manual vs Automation vs Research Tier):** `automation_policy.py` (`B12`) parameterizes per-trade risk (`0.5%` default sim / candidate-pinned tier up to Owner-approved cap), isolated margin lock (`<= 3x` default, `<= 5x` hard cap; never auto-mutate venue margin/leverage `B11`), max concurrent positions, combined risk cap, `PRE_AUTO_RECHECK` drift guard (`drift_R <= 0.25`), and code-level allowlist (`[]` default; `SHADOW_ONLY` hard-blocked from Layer 3).

### 7.2 `StrategyPluginV2` Additive ABI (`INFRA-1`) (`B15`)
- Pure-stdlib additive `quant_core/strategy_v2.py` preserving V1 `StrategyProtocol`, 5 frozen B2 SHA-256 digests, and zero `quant_core -> quant_research` imports (thin adapter wraps V1 strategies).
- **Required V2 Capabilities (Research-2.2-ready without hardcoding any candidate):**
  1. **Multi-Timeframe & Dual-Clock Evaluation (`DataRequirementsV2`):** Declare primary entry cadence (e.g., `4h`) plus active-position/confirmation cadence (e.g., `5m`) and per-frame warmup bars (`5m/15m/1h/4h/1d`, accounting for `B15` gaps such as `realized_vol_24h_equiv` and `premium_close` on demand).
  2. **Cross-Asset Causal Frame (`CrossAssetFrameV2`):** Immutable aligned multi-symbol snapshot (`bars`, `funding`, `oi`, `mark`, `quote`, `availability_mask`) at `bar_cutoff_ms <= cycle_ms`, enabling causal `same_side_batch` counts, cross-asset breadth, and synchronized portfolio sizing without peeking across symbols or future bars.
  3. **Causal Read-Only Position Lifecycle View (`PositionLifecycleView`):** Supplies already-booked fills, entry price/VWAP, side, remaining qty, hold age, hard-stop level, and best favorable close since checkpoints (read-only; zero account mutation) so dynamic exit policies (`X3`, `X3_PROT`, `Xfast`, `Xwait`, trailing stops, time caps) run identically in Research and Runtime.
  4. **Distilled Model & Rule Artifact Contract (`ModelArtifactSpec`):** Pure-stdlib deterministic inference interface (standardized linear Ridge / L2-logistic / threshold table serialized as canonical JSON with `artifact_sha256`, `feature_schema_version`, `missing_value_policy=FALLBACK_TO_PARENT`, and `blinding_invariants`) — zero `numpy`/`scipy`/`scikit-learn` runtime dependency in `packages/quant_core`.
  5. **Serializable Strategy State (`StrategyStateV2`):** Versioned, JSON-canonical per-strategy/per-symbol state (e.g., pending 1-bar entry confirmation `E`, 2-bar inside-channel counter `Xfast`, deferred soft-exit flag `Xwait`, HWM/trail anchor) persisted across cycles/restarts with deterministic `state_sha256`.
  6. **Unified Decision Output (`StrategyDecisionV2`):** Emits `ENTRY_INTENT | EXIT_INTENT | MODIFY_STOP_INTENT | DEFER | NO_ACTION`, `requested_risk_fraction`, `stop_price` (mandatory for entries), optional `tp_targets`, explicit `ExitPolicySpec`, `ExecutionPolicyHint` (`TAKER | POST_ONLY_TTL | HYBRID`, `ttl_ms`, `fallback_to_taker`), and `filter_meta` diagnostics.
- **`L4 Forward Shadow`:** Runs any registered `StrategyPluginV2` in an isolated shadow lane (`observation_mode=SHADOW_OBSERVATION`) writing to `prospective_scorecard.sqlite` with hard code-level isolation from Layer 3 execution.

### 7.3 Phase II — Live Pilot Contract & Acceptance Gates (`PILOT-1`)
- **Objective:** Move a scientifically qualified candidate (accepted by `PKG-R22-FINAL-QA`, S3 Holdout, and Registry update with Owner approval) into an **isolated small-capital live pilot** where principal loss is Owner-accepted, but **execution correctness, stop protection, account safety, and restart/fault recovery are non-negotiably verified**.
- **Two Internal Stages / Four Sequential Gates Before Live Capital Activation:**
  1. **Stage A · Gate P1 (Candidate & Registry Lock — `J2`):** `PKG-R22-FINAL-QA` verdict + Owner-authorized S3 Holdout check & `research_registry.json` promotion; freeze candidate manifest (`strategy_id`, `version`, `spec_sha256`, `artifact_sha256`, risk tier, daily-loss rule `D0/D1/D2`, execution profile `TAKER/POST_ONLY/HYBRID`, minimum viable balance).
  2. **Stage A · Gate P2 (Research ↔ Runtime Bit/Decimal Parity — `J3`):** Replay a frozen multi-week DEV window (covering overlapping symbols, partials, funding, midnight rollover, and daily-loss events) through both `quant_research` and `quant_core` (`StrategyPluginV2` + `execution_kernel` in `SIMULATION`). Require `0` unexplained diffs in signals, granted risk, rounded qty, fills, fees, funding, stops, and ending NAV.
  3. **Stage A · Gate P3 (Continuous Forward Shadow + Paper Burn-In — `J3`):** Run `StrategyPluginV2` + `quant-execution-worker` (`TRADE_MODE=SIMULATION`) on live Layer 1 public feeds (`BTCUSDT/ETHUSDT/SOLUSDT`) with real `exchangeInfo` filter sync and `ntfy` alerts for an Owner-set burn-in window (default `>= 7` calendar days). Require `0` unhandled exceptions, `0` protection/reconcile/schema violations, verified `PROVIDER_ACK -> DEVICE_RECEIPT` delivery, and measured Shadow vs Paper latency/slippage telemetry.
  4. **Stage B · Gate P4 (Live Venue Adapter & Isolated Micro-Order Acceptance — `J4 -> J5`):** Implement bounded Binance USD-M Layer 3 signed adapter (`POST/GET/PUT/DELETE /fapi/v1/order`, `POST/GET/DELETE /fapi/v1/algoOrder`, `GTX` post-only, Layer 2 signed account/open-order/trade/income reconciliation) strictly behind `TRADE_MODE=LIVE_OWNER_CONFIRMED` + `live_opt_in=True` + isolated sub-account/principal cap + Kill Switch. Pass an Owner-authorized micro-order live acceptance checklist (entry submit/ACK, immediate Algo SL verification, reduce-only amend/cancel/flatten, fee/funding ledger conservation, forced restart `EXEC-08` zero-diff recovery, Kill Switch & `REDUCE_ONLY` verification) before enabling unattended/semi-attended small-capital Live Pilot.

---

## 8. Consolidated 3-Package Roadmap (`INFRA-1` · `INFRA-2` · `PILOT-1`)

Consolidates the earlier 6-step `WP-1..WP-6` split into **3 macro-packages aligned 1-to-1 with external gating boundaries** (`Now`, `Gate J1 / A1`, `Gate J2 / Q + Owner Grant`) to minimize handoff overhead and eliminate duplicate execution or Android build passes while preserving all Gate G0 boundaries.

| Package ID (Short ID) | Phase | Consolidated Scope (Legacy WP Mapping) | Cross-Track Dependency | Worker Route / Independent QA |
|---|---|---|---|---|
| **`PKG-INFRA20-S1-CORE-SURFACE`** (`INFRA-1`) | Phase I-A | `apps/quant_api (b241a22)` offline QA + `apps/terminal (88520e3)` live-API integration + confirmed R4.2 TOTK UI polish (`PKG-INFRA20-UI-R42-TOTK-POLISH`) + strategy-agnostic API/Ticket de-coupling (optional TP / `exit_policy` / Shadow lanes / mode-aware `trade_mode`) + pure-stdlib `StrategyPluginV2` ABI (`quant_core/strategy_v2.py`) & `L4 Shadow` lane + strategy-agnostic Option C-lite 6-tool AI (`tools.py`, 3-tier memory, optional `mcp_server.py`, basic `/v1/attribution`) *(WP-1 + WP-2 + WP-3 + WP-5)* | **None** (starts immediately in parallel with Research Stage 1) | `AGY Neon` build / `Astra Local` QA |
| **`PKG-INFRA20-S2-EXEC-ANDROID`** (`INFRA-2`) | Phase I-B | Promote `A1`-accepted `EXEC-LAB @ 0dab1f0` stdlib core (`contracts`, `filters`, `ledger`, `state_machine`) into `quant_core/execution_kernel/` + `automation_policy.py` (`B09`/`B10`/`B12`) + `trade_fixture.py` (`GTX`/TTL/funding/faults) + `quant-execution-worker` (`execution/trade_execution.sqlite`, `SIMULATION`) + atomic `/v1/commands` & full `/v1/attribution` (`execution_lift`) + lean single-owner auth & explicit-confirm Terminal Sim/Daily-Loss/Kill-Switch UI + zero-Firebase Capacitor Android UnifiedPush/`ntfy` templates (`T1–T6` physical qualification) + ops/backup rehearsal + legacy `quant_agent_bridge` archival (`archive/infra-1.0-feishu-final`) *(WP-4 + WP-6)* | **Joint Gate `J1` CLEARED (`0dab1f0`)**; `INFRA-1` (`7176a3a`) accepted; legacy bridge archival gated on Owner physical Android cutover sign-off | `AGY-B Neon` + `Neon WEB` / `Astra Local` R1–R3 QA + Owner Android check |
| **`PKG-INFRA20-P2-LIVE-PILOT`** (`PILOT-1`) | Phase II | **Stage A (`J3`):** Bind `Q`-verified Research candidate manifest into `StrategyPluginV2`, pass 0-diff Research↔Runtime Decimal parity, and run `>= 7d` continuous `L4 Shadow` + `SIMULATION` Paper burn-in on live Layer 1 feeds (`exchangeInfo` real filters, `ntfy` delivery proof). **Stage B (`J4 -> J5`, Owner-Gated):** Bounded Binance USD-M Layer 3 signed live adapter (`order` + `algoOrder` + `GTX` + Layer 2 signed reconciliation), micro-order live safety/Algo-SL/restart/Kill-Switch acceptance, and Owner-authorized isolated small-capital Live Pilot | **Joint Gate `J2`:** `PKG-R22-FINAL-QA` + Owner S3/Registry decision; `INFRA-1`, `INFRA-2`; **Explicit Owner Live Grant & Isolated Principal Cap** for Stage B | `AGY Neon` (Stage A) + `Astra` (parity QA & Stage B live adapter) / Opposite-family QA + Owner live sign-off |

### Joint Acceptance Checkpoints (Infra 2.0 × Strategy Research 2.2)

| Joint Gate | Trigger Condition | Shared Verification Deliverable |
|---|---|---|
| **`J1` · Kernel Freeze** | `PKG-R22-A1-QA` accepts `0dab1f0` (**CLEARED**) | Canonical `exec_lab` pure-stdlib core promoted verbatim into `quant_core/execution_kernel/` (consumed by both `PKG-R22-AC-ENGINE` and `INFRA-2`) |
| **`J2` · Candidate Spec Handoff** | `PKG-R22-FINAL-QA` (`Q`) completes | Candidate manifest JSON (features, MTF clocks, entry/exit/filter rules, distilled model weights + SHA-256, `C1` execution profile, `C2` daily-loss & min-capital tier) delivered to `PILOT-1` |
| **`J3` · Research↔Runtime Parity & Burn-In** | `PILOT-1` Stage A complete | Zero unexplained diff between `quant_research` and `quant_core` (`StrategyPluginV2` + `execution_kernel` `SIMULATION`) on frozen multi-week golden replay + `>= 7d` live-feed Shadow/Paper burn-in with 0 P0 incidents |
| **`J4` · Live Execution Safety** | `PILOT-1` Stage B adapter complete | Owner-authorized micro-order canary passes entry/ACK, Algo SL-before-TP, reduce-only flatten, fee/funding conservation, forced restart `EXEC-08` zero-diff recovery, and Kill Switch lock |
| **`J5` · Small-Capital Live Pilot** | `J1..J4` + S3/Registry Owner sign-off | Isolated experimental account armed under `TRADE_MODE=LIVE_OWNER_CONFIRMED` with live Shadow vs Observed telemetry and `ntfy` critical escalation |
