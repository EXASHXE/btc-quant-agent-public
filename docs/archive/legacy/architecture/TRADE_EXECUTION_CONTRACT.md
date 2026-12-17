> ARCHIVED HISTORICAL DOCUMENT — Superseded by docs/architecture/INFRA20_CONTRACTS.md §7 (archived 2026-12-17). Not current instructions.

# QUANT v1.4 — Owner-Confirmed Trade Execution Contract (`TRADE-01`)

**Contract ID:** `ARCH-TRADE01-OWNER-CONFIRMED-EXECUTION-V1`  
**Planning Reference:** `PLAN-QA-SOL-NEON-V14-TRADE01-20261203`  
**Status:** `PROPOSED_INTERFACE_LOCK / IMPLEMENTATION_NOT_YET_AUTHORIZED`  
**Runtime Target for Offline Qualification:** `TRADE_IMPLEMENTED=TRUE`, `TRADE_OFFLINE_QUALIFIED=TRUE`, `TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`, `LIVE_TRADING=FALSE`, `AUTONOMOUS_TRADING=FALSE`

This document defines the minimal, reliable, non-overengineered architecture and frozen shared interfaces for Owner-confirmed trading execution inside the existing four Python packages and native Hermes runtime. It does not authorize live trading, API-key creation, exchange mutations, or autonomous execution.

---

Production Core now includes quant_runtime, quant_transport, quant_core and quant_agent_bridge; quant_research is offline on research/foundation. The existing offline trade drafting/planning/reconciliation boundary remains separate from activation. TRADE remains disabled.

## 1. Core Principles (Pragmatic Personal-Project Scope)

1. **Human-in-the-Loop Only:** Every real order action requires an explicit authenticated Owner confirmation bound to the exact proposed operation. LLM/Hermes may draft a `TradeIntentV1`; neither a strategy signal, Radar scan, Guardian alert, model output, nor another tool call constitutes confirmation.
2. **One Confirmation Per Operation/Plan:** A single valid Owner confirmation authorizes the specified action or explicitly presented multi-step order plan (for example, entry + attached TP/SL protection). No separate engineering authorization is required per future trade once live mode is separately activated. Material parameter changes require a new confirmation.
3. **Zero Fifth Package / Zero Custom Harness:** Keep the four existing packages (`quant_transport`, `quant_core`, `quant_agent_bridge`, `quant_research`) and native Hermes. Reuse SQLite local persistence and CLIENT-01 V4 cards. No Kafka, distributed consensus, microservice bus, or redundant signature/ceremony layers.
4. **Strict Layer & Mode Isolation:** Layer 2 (`PRIVATE_USER_DATA`) remains strictly GET-only and never shares or expands its read-only credentials for Layer 3 (`OWNER_CONFIRMED_TRADE`). Offline qualification uses deterministic fixtures and `DISABLED` / `SIMULATION` modes only.

---

## 2. Three-Layer API & Operating Modes

- **Modes (`TradeMode`):**
  - `DISABLED` (release default): all live submission paths fail closed before signing or network I/O; no trading credential is read or required.
  - `SIMULATION`: routes strictly to an isolated in-memory/SQLite `FixtureExchange` with explicit simulation labeling.
  - `LIVE_OWNER_CONFIRMED`: future opt-in mode requiring separate Owner live activation, dedicated trade credentials outside Git, and explicit runtime configuration.
- **Independent Trade Route Table (`quant_transport/trade_routes.py`):**
  - Ordinary orders: `POST /fapi/v1/order`, `GET /fapi/v1/order`, `PUT /fapi/v1/order`, `DELETE /fapi/v1/order`.
  - Algo protection orders: `POST /fapi/v1/algoOrder`, `GET /fapi/v1/algoOrder`, `DELETE /fapi/v1/algoOrder`.
  - Verify exact Binance USD-M request/response fields against official USD-M documentation before live enablement; never mix Spot, COIN-M, or Portfolio Margin routes.

---

## 3. Frozen Shared Interface Lock (`TRADE-01A / B / C`)

All three packages code against these minimal typed dataclasses (exact field names locked across `quant_transport`, `quant_core`, and `quant_agent_bridge`):

```python
class TradeMode(StrEnum):
    DISABLED = "DISABLED"
    SIMULATION = "SIMULATION"
    LIVE_OWNER_CONFIRMED = "LIVE_OWNER_CONFIRMED"

class TradeAction(StrEnum):
    OPEN_POSITION = "OPEN_POSITION"
    ADD_POSITION = "ADD_POSITION"
    REDUCE_POSITION = "REDUCE_POSITION"
    CLOSE_POSITION = "CLOSE_POSITION"
    AMEND_ORDER = "AMEND_ORDER"
    CANCEL_ORDER = "CANCEL_ORDER"
    SET_TP_SL = "SET_TP_SL"
    REPLACE_TP_SL = "REPLACE_TP_SL"

class TradeOrderState(StrEnum):
    DRAFT = "DRAFT"
    PREVIEWED = "PREVIEWED"
    CONFIRMED = "CONFIRMED"
    SUBMITTING = "SUBMITTING"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELED = "CANCELED"
    EXPIRED = "EXPIRED"
    UNKNOWN = "UNKNOWN"
    REJECTED = "REJECTED"
```

| Contract Type | Owning Package | Locked Fields |
|---|---|---|
| `TradeOrderRequestV1` / `TradeOrderAckV1` / `TradeTransport` | `quant_transport/trade_transport.py` | `client_order_id`, `symbol`, `side`, `position_side`, `order_type`, `quantity`, `price`, `stop_price`, `reduce_only`, `time_in_force`, `is_algo`; returns `TradeOrderAckV1(status, exchange_order_id, client_order_id, executed_qty, avg_price, error_code, ambiguous)` |
| `OrderLegV1` / `OrderPlanV1` / `OrderPlanValidationV1` | `quant_core/trade_planner.py` | Deterministic leg list (entry + optional multiple TP targets + SL), normalized tick/lot values, `risk_direction` (`INCREASING` / `REDUCING`), `estimated_fee`, `estimated_risk_r`, `account_mode`, `position_mode`, `plan_sha256`, `valid`, `rejection_reasons` |
| `TradeIntentV1` | `quant_agent_bridge/trade_contracts.py` | `intent_id`, `revision`, `source` (`OPPORTUNITY_CARD` / `POSITION_CARD` / `ORDER_CARD` / `NL_DRAFT`), `episode_id`, `symbol`, `action`, `side`, `order_type`, `quantity`, `price`, `tp_targets`, `sl_price`, `account_scope`, `created_at_ms` |
| `TradeConfirmationV1` | `quant_agent_bridge/trade_contracts.py` | `confirmation_id`, `intent_id`, `revision`, `plan_sha256`, `owner_principal`, `confirmed_at_ms`, `callback_token_id` (HMAC-verified via existing `feishu_interaction` seam) |
| `ExecutionResultV1` | `quant_agent_bridge/trade_contracts.py` | `intent_id`, `revision`, `state`, `mode`, `leg_results`, `partial_failure`, `reconcile_required`, `journal_link_id`, `message` |

---

## 4. Minimal Reliable Execution State Machine

Lifecycle: `DRAFT -> PREVIEWED -> CONFIRMED -> SUBMITTING -> ACKNOWLEDGED | UNKNOWN | REJECTED`, continuing exchange-acknowledged orders through `PARTIALLY_FILLED | FILLED | CANCELED | EXPIRED`.

Ten required reliability invariants (implemented with local SQLite `bridge_trade_execution.sqlite`, mode `0600`):
1. Confirmation binds exact `(intent_id, revision, plan_sha256, account_scope, symbol, action, legs)`.
2. Duplicate callback tokens or repeated confirmations are idempotent and never duplicate orders.
3. Persist `(intent_id, revision, client_order_id, state='SUBMITTING')` before calling transport.
4. On timeout or `UNKNOWN`, reconcile via `GET /fapi/v1/order` or `GET /fapi/v1/algoOrder` using `client_order_id` / `exchange_order_id` — never blindly resubmit.
5. `ACKNOWLEDGED` is strictly distinct from `FILLED`.
6. `REDUCE_POSITION` and `CLOSE_POSITION` enforce `reduce_only` / capped quantity and cannot reverse or enlarge an existing position.
7. Protective TP/SL orders size against actual confirmed position quantity (handling partial fills cleanly).
8. Non-atomic entry + protection workflows report partial failures truthfully without claiming full protection.
9. `REPLACE_TP_SL` submits and confirms replacement protection before canceling old protection where supported, or explicitly reports any unguarded window; never silently removes existing stops.
10. Restart recovery inspects persisted `SUBMITTING` / `UNKNOWN` rows and reconciles rather than recreating submitted orders.

---

## 5. Feishu UX & Hermes Tool Surface (`TRADE-01C`)

- **Opportunity Card (V4, wiring `C-INT-01`):** `OPEN_POSITION`, `EDIT_TRADE_PLAN`, `WATCH`, `SKIP`.
- **Position Card:** `ADD_POSITION`, `REDUCE_POSITION`, `CLOSE_POSITION`, `UPDATE_TP_SL`, `REFRESH_POSITION`.
- **Order Card:** `AMEND_ORDER`, `CANCEL_ORDER`, `REFRESH_ORDER`.
- **Natural-Language Drafting (Native Hermes):** Registered `quant_trade_draft` / `quant_trade_status` tools convert human requests into a previewed `TradeIntentV1` + confirmation card. Only the authenticated Owner confirmation callback invokes the deterministic `TradeCoordinator`.
- **Journal Linkage:** Reconciled fills link to existing `manual_journal` / `review_reconciliation` by stable `intent_id` + `exchange_order_id` without blending realized trades with hypothetical research outcomes.

---

## 6. Package Split, Exact Write Sets & Balanced R4.3 Routing

All packages are offline-only (`TRADE_MODE=DISABLED` default; zero real API keys; zero live calls; 7 frozen paths untouched):

| Package | Base & Worktree | Exclusive Write Set | Requested Route / QA |
|---|---|---|---|
| **TRADE-01A** Transport & Fixture Exchange | Accepted ABC ops baseline (or `e447fa74` + Guardian `6a0259c1`); isolated `feat/v1.4-trade01a-transport` | `packages/quant_transport/src/quant_transport/{trade_routes.py, trade_transport.py, trade_fixture.py}`, `tests/phase02/test_v14_trade01a_transport.py` | T3 **Codex** (`gpt-6.2-sol`, High) / **Neon WEB** QA |
| **TRADE-01B** Deterministic Planner & Coordinator | Same base; isolated `feat/v1.4-trade01b-coordinator` | `packages/quant_core/src/quant_core/trade_planner.py`, `packages/quant_agent_bridge/src/quant_agent_bridge/{trade_contracts.py, trade_store.py, trade_coordinator.py}`, `tests/phase02/test_v14_trade01b_coordinator.py` | T3 **AGY-A** (`gemini-4-neon`, High) / **Sol WEB** QA *(or Codex if AGY-A busy, per R4.3)* |
| **TRADE-01C** Feishu V4 & Hermes Trade UX | Accepted `CLIENT-01` (`a59cf916`); isolated `feat/v1.4-trade01c-feishu-ux` | `packages/quant_agent_bridge/src/quant_agent_bridge/{trade_cards.py, feishu_card.py, feishu_sender.py, feishu_interaction.py, hermes_adapter.py}`, opt-in `quant-s5-daily-use` companion registration (preserving frozen `quant-s5/__init__.py`), `tests/phase02/test_v14_trade01c_feishu_ux.py` | T3 **AGY-B** (`gemini-4-neon`, High) / **Sol WEB** QA |
| **TRADE-01-INT** Offline Lifecycle Integration | Clean merge of accepted A+B+C + ABC ops candidate | Wiring glue + `tests/phase02/test_v14_trade01_e2e_lifecycle.py` + single reconciled `test_s6_dependencies.py` pins | T3 **Codex** / **Neon WEB** + **Sol WEB** consolidated closeout |

---

## 7. Deferred Out-of-Scope Items

Explicitly deferred from `TRADE-01`: autonomous AI trading, automatic strategy execution, automatic leverage or margin-mode changes, autonomous trailing-stop mutation, account transfers/withdrawals, and non-Binance exchanges.

## v1.4 integration closure

P1-B e0ed3b05 integrated and independently accepted offline; installed manifest and 167/167 Python payloads verified on 2026-12-05 UTC+08:00. `TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`, `LIVE_TRADING=FALSE`. `quant_transport/trade_transport.py` enforces a hard live-unavailable guard (`TRADE_LIVE_UNAVAILABLE`). Prior offline component proposals are historical; retain frozen interfaces. Actual human-origin UX, simulation soak and live activation remain distinct decisions.

---

## 8. INFRA-2.0 `TRADE-02` Extension — Controlled Timeout-Auto Execution (`PROPOSED_SIMULATION_ONLY / LIVE_DISABLED`)

Approved at Gate G0 (`2026-12-12`, [INFRA20_CONTRACTS](../../../architecture/INFRA20_CONTRACTS.md)) for **offline / `SIMULATION` engineering only** under `apps/quant_api/src/quant_api/execution/` and `quant_core/automation_policy.py` (preserving pure-stdlib `quant_core` and `quant_transport` while decoupling from legacy Feishu cards). Release default remains `TRADE_MODE=DISABLED`.

1. **Mandatory `TRADE-01` Safety Fixes (`B09`, `B10`, `B12`):**
   - `B09` (Partial-Fill Cancel/Expire Protection): Derive residual exposure from cumulative confirmed `executed_qty > 0` regardless of terminal `CANCELED` or `EXPIRED` entry status before deciding protection submission/reconciliation.
   - `B10` (SL-First & Mandatory Stop): Submit and verify protective `SL` before `TP` legs; hard-reject plans missing a valid `SL` in automated mode.
   - `B12` (Dedicated Automation Risk Policy): Implement `quant_core/automation_policy.py` separately from `CONSERVATIVE_PILOT` (`0.25–0.5%` / `1–2%`) and `STANDARD` (`2–4%` / `6–10%`) manual bounds.
2. **Single Execution Owner & Concurrency (`B07`, `B08`, `QA-INFRA-F03`):**
   - A dedicated `quant-execution-worker` daemon owns `execution/trade_execution.sqlite` (`DELETE` journal mode), `PENDING_USER_ACTION(ttl=T_wait)` deadlines, conditional revision claims (`BEGIN IMMEDIATE`, network I/O outside SQLite transactions), `PRE_AUTO_RECHECK`, and 60-second protected-limit TTL reconciliation.
   - Any user tweak invalidates prior authorization and moves that revision to `MANUAL_REVIEW`. Overdue pending items after a restart default to `MANUAL_REVIEW` (never catch-up auto-execute).
3. **Mandatory `PRE_AUTO_RECHECK`, Circuit Breakers & Allowlist (`B06`, `B11`, `B13`, `B14`):**
   - Before any automated submission, verify live signal liveness, `drift_R = abs(quote - entry) / abs(entry - stop) <= 0.25` plus absolute entry/spread bounds, fresh `trade_planner.py` sizing against worst permissible fill price, and compatible `ISOLATED` margin/leverage (never auto-mutate exchange margin/leverage settings).
   - Simulation defaults (parameterized; recalibrated against real Layer 2 account data before any future live grant): `0.5%` Fixed-R (`1.0%` cap), `min(1.5 * equity, abs_usdt_cap)` notional cap, `<= 3x` leverage (`5x` hard cap), max `2` concurrent auto positions, `<= 6%` total portfolio risk, protected limit order (`<= 0.15%` slippage buffer, `60s` TTL, `EXPIRED_UNFILLED` without market chasing), `-2.0R` daily drawdown auto-disarm, persistent global Kill Switch, and empty default `strategy_auto_allowlist = []` (`SHADOW_ONLY` hard-blocked).
   - Official live Binance USD-M Algo/order/margin semantics remain `NOT_VERIFIED` and strictly gated behind separate future live qualification and Owner activation.
