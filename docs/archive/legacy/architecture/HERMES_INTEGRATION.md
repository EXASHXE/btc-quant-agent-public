> ARCHIVED HISTORICAL DOCUMENT — Superseded by INFRA-2.0 Gate G0; frozen Hermes/Feishu fallback summary kept in docs/architecture/SYSTEM_OVERVIEW.md (archived 2026-12-17). Not current instructions.

# QUANT v1.0 — Native Hermes Integration

This document describes how QUANT integrates with the native Hermes Agent Loop. Current runtime and acceptance status is owned by docs/project/PROJECT_STATE.md.

## Current integration boundary

The production Core Base consists of quant_runtime, quant_transport, quant_core and quant_agent_bridge. Hermes remains the sole native Agent Loop, with unified Feishu ingress and V6.11 deterministic UI. Manual Advisory V3 is distinct from background automatic analysis; production original-card automatic writeback remains disabled/unverified. Use PROJECT_STATE for exact operational observations. Later dated overlays below are historical release evidence, not current configuration instructions.

## 1. Integration principle

Reuse Hermes' native Agent Loop, provider authorization, sessions, tool lifecycle, hooks, and Runs API. Do not build a second general-purpose Agent Harness.

QUANT retains deterministic market authority in quant_core. Hermes and the model provide human interaction and optional bounded explanation; they do not redefine market state or strategy eligibility.

## 2. Plugin boundary

The native quant-s5 plugin exposes five tools:

| Tool | Responsibility |
|---|---|
| quant_query | Read-only query over approved QUANT views |
| quant_feedback | Explicit human-origin feedback action |
| quant_market_context | Read-only validated MarketContext/Radar context |
| quant_account_overlay | Account overlay contract; live private-account access remains separately gated |
| quant_manual_journal | Explicit local manual-journal operation |

Hooks:
- pre_gateway_dispatch
- pre_tool_call

The plugin validates tool inputs, scope, principal and runtime state at the boundary. Tool availability must not be treated as permission to access private data, publish proactive messages, or trade.

## 3. Interaction and data flow

~~~mermaid
sequenceDiagram
  participant U as Human
  participant F as Feishu
  participant H as Hermes Agent Loop
  participant P as quant-s5 plugin
  participant B as quant_agent_bridge
  participant C as quant_core
  U->>F: Human-origin query
  F->>H: Authenticated message
  H->>P: Tool request
  P->>B: Validated typed call
  B->>C: Read approved deterministic view
  C-->>B: Market state / evidence
  B-->>P: Typed result
  P-->>H: Tool response
  H-->>F: Constrained explanation / response
  F-->>U: Human-facing result
~~~

Human-origin interaction and proactive automation must use separate principals and authorization paths. Session identity or cache identity is not a trusted principal.

## 4. Deterministic Card A and optional Card B

- Card A is produced from deterministic Core output and must remain independently available.
- Model-generated explanation is optional annotation; it cannot rewrite Card A's market status, prices, reason codes, or risk boundary.
- Card B/proactive analysis requires a durable analysis artifact, provenance, trusted principal, bounded provider budget, validated output, and separate delivery authorization.
- Owner V2.1: for an otherwise eligible ordinary opportunity, on model timeout/failure/unusable output or exhausted budget, send deterministic Card A labeled LLM_UNAVAILABLE / DETERMINISTIC_FALLBACK, subject to normal delivery authorization and freshness. Critical position/risk alerts bypass the LLM and are delivered immediately through authorized channels. No model promotion of WATCH/NO_SETUP. II-B1 delivers native Hermes zero/fast/strong routing offline.

## 5. Durable state and delivery

Keep these stores and contracts separate where their trust or write semantics differ:
- Core decision journal;
- strategy journal;
- manual user journal;
- account snapshot store;
- proactive analysis queue;
- immutable analysis artifacts;
- delivery outbox.

Outbox outcomes are not market decisions. A send attempt must be bounded and idempotent by its delivery key. Persist provenance before any later delivery.

## 6. Proactive AI safeguards and verification

The historical proactive-AI F01–F06 safeguards (budget, trusted principal, usage telemetry, memory/skill isolation, sender/artifact identity, credentials/egress/isolation) remain a distinct namespace from the Sol B1 QA findings. Do not equate identical numbers across receipts.

The B1 QA receipt QA-RECEIPT-SOL-PKG-II-B1-20261202 identifies F01 protective truthfulness, F02 portfolio-risk completeness, F03 integration, F04 numerical grounding, F05 delivery authority/state, and F06 private-data boundary. II-FIX 766489c is accepted offline by Neon; Sol rechecked F01/F02 and F03 offline wiring, with F04–F06 residual review open.

A tool denylist alone does not prove memory or sandbox isolation. A cache hit does not prove principal identity or cost savings. Owner V2.1 permits authorized non-private market/account/order/journal context, never credentials or raw identifiers. Keep typed grounding, provider and delivery authority, bounded usage and isolation independent.

## 7. External and operational boundaries

The plugin architecture does not itself authorize:
- production service start/stop/restart or scheduler activation;
- live Feishu or provider calls;
- private-account API access;
- proactive delivery or Card B activation;
- strategy promotion or order execution.

Use PROJECT_STATE and AUTHORITY_AND_BOUNDARIES for the current permission state and task-specific gates.

## 8. Daily-Use MVP interface (II-B2 accepted offline)

Persist Opportunity Watchlist by episode_id independently of Event Bus TTL. Authenticated details/track/skip/intended action/manual journal and natural-language queries must be idempotent and preserve provenance. Intended action is not an actual fill. Retrieve bounded personal trade memory on demand without automatic config changes. See [PRODUCT_ROADMAP](../../../project/PRODUCT_ROADMAP.md).

## 9. Wave II-B delivered interfaces

B1 EventAdvisoryV2 adds structured numeric binding, adaptive routing and fixture-based verification with Owner V2.1 deterministic fallback and critical-alert bypass. B2 opt-in quant-s5-daily-use companion extends native quant_query, with capture-bound human actions, durable watchlist, journal, read-only history/reconciliation and bounded trade memory. Neon offline acceptance covers synthetic registry/gateway ingress and targeted reproduction; it does not prove actual provider, Feishu callback or delivery, account data or runtime activation. Preserve existing principal, isolation, usage and disclosure rails; no second harness.

## 10. G0 offline candidate and G2 production adapter

P1-B at 766489c recorded a native Hermes FAST invocation, two genuine outbound Feishu acknowledgements and isolated handler drills on synthetic opportunity input. It did not prove a genuine naturally admitted opportunity or an external inbound user callback. P0 adds typed evidence, liquidity false-positive correction, token metering with UNKNOWN telemetry, signed card-bound callbacks and text commands through a shared handler, and durable AMBIGUOUS send handling. P1 adds recipient-bound private projections. Both are integrated offline at 69bd108.

G2 at `d90b7810` is accepted offline and integrated into `feat/v1.2-consolidated`. It provides one native Hermes V2 adapter, signed Feishu gateway callback and text ingress, and independent deterministic Guardian cadence. Delivery distinguishes NOT_SENT, READY, AMBIGUOUS and SENT. Only acknowledged delivery can be SENT. The legacy V1/Stage8 readers and bounded rollback remain part of the release contract. The three-symbol default uses 39 nominal GETs and the opt-in five-symbol preset uses 63. New services and timers, Layer 2, Proactive AI, and S9 default off. Provider use, Feishu delivery, recurrence and service changes require applicable Owner grants. G3 requires authorized human round trips and recurring evidence. [Project State](../../../project/PROJECT_STATE.md)

## v1.2 installed and v1.3 advisory overlay

G2.5 supports revocable live read-only/recurrence grant windows up to 365 days, protected bootstrap and ingress CONFIG_RELOAD_REQUIRED behavior. It does not issue standing authority automatically. Host installed distribution version is 1.1.0.dev0; named new service/timer units were not found at the current inspection. Native gateway active does not prove end-to-end QUANT runtime.

Track 2 R2 proposes candidate-bound qualification/risk metadata and trusted, active local Owner advisory policy across Card A, Hermes and Feishu. Unvalidated personal advisory must be visibly distinguished from frozen B2 and economically qualified strategies, with no model-driven status upgrade or trade action. R2 independent QA and Wave 2 runtime integration pending. Preserve deterministic fallback, critical bypass, recipient binding, revocation and truthful delivery; partial/unknown protection alert routing remains a review item.

## v1.3 live evidence boundary

Wave 2 integrated advisory policy and authoritative geometry/status binding accepted offline, now installed. Hermes gateway is running and Radar/Guardian timers active. Named Feishu ingress service not found at 14:33 UTC; actual human callback path remains unverified. Worker sample recorded zero LLM calls; no real candidate delivery or model reply proven in that window. Do not equate Radar service exit success with horizon-specific delivery success. Guardian failed-start observations require scoped review; never disclose private account or secret values.

## CLIENT-01 and Guardian reliability overlay

CLIENT-01 606621d5 is an offline candidate: unified typed opportunity view, premium V4 JSON 2.0 card, precision, actual exit fractions or UNAVAILABLE, collapsed detail, DUAL_CARD fallback, native loopback Runs contract, protected bounded update outbox and callback replay guard. Live update/callback, Hermes endpoint, ATR/exit exports and runtime render-mode wiring remain unverified and separately gated. Worker 77+117 pass, pin audit 9/1; Sol independent QA pending. Guardian diagnostic reports 14/14 critical NOT_SENT across two failure samples; P0 fix adds sanitized sink failure codes but is not deployed. No claim of working live critical delivery from timer success.

## CLIENT-01 C runtime candidate

a59cf916 adds verified causal ATR extension, leverage formatting fix, opt-in V4 runtime and four-hour all-symbol summary, separate summary/update outboxes, monotonic revision-bound interaction and native loopback Runs seam. V4 is the product visual target; live config retains DUAL_CARD compatibility/default until specifically authorized. Actual Feishu PATCH, inbound callback and Hermes port 8642 remain unverified; tests blocked 8642 by scope. C reports 373 passes, 2 pin failures, 12 deselections and excluded active-agent suite. Sol QA pending. A/C delivery failure predicate must account for unified opportunity and market-summary failures; critical Guardian alerts remain independent. No live send or activation from candidate delivery.

## Guardian reconciliation & `TRADE-01C` interaction overlay

6a0259c is accepted offline by Neon WEB (`QA-RECEIPT-NEON-PKG-V13-GUARDIAN-P0-R2-20261203`, 130/130 reproduced, 139/139 Worker; `G-F03` v2→v1 cache backup note retained). Sol's 2-hour live systemd audit observed Guardian 31/120 failures (`25.83% > 10%`), escalating bounded `A+B` emergency release evaluation. CLIENT-01 `a59cf916` passed Sol static/contract QA (`SOURCE_AND_CONTRACT_PASS`, lock-free regression pending; `C-INT-01/02/03` tracked).

Planned `TRADE-01C` (`TRADE_EXECUTION_CONTRACT.md`) reuses native Hermes and CLIENT-01 V4 cards to wire outbound Opportunity/Position/Order trade buttons (`C-INT-01`) and natural-language `TradeIntentV1` drafting (`quant_trade_draft` / `quant_trade_status` in the opt-in `quant-s5-daily-use` companion, preserving frozen `quant-s5/__init__.py`). Model output and tool calls may draft intents only; authenticated Owner confirmation callbacks exclusively invoke the deterministic `TradeCoordinator`. Offline qualification keeps `TRADE_MODE=DISABLED` and `TRADE_API_KEY=NOT_CONFIGURED`.

## v1.4 deployed Hermes and client checkpoint

Direct 2026-12-05 UTC+08:00 inspection: gateway active, loopback 127.0.0.1:8642 listening, daily-use Skill and plugin files present; enabled config list contains rtk-rewrite and quant-s5, so effective daily-use tool registration not proven by file presence. Earlier missing-listener/assets and Radar manifest-pin failure are historical; latest recurrence pin matches and oneshot exits succeeded. V4 render_mode configured, event advisory enabled; successful verified LLM analysis linked to delivered card remains a distinct business qualification, not implied by API listener.

Session and long-term memory remain separate from QUANT card/outcome stores. Historical read-only inspection found 59 ACKed card IDs, 18 Radar LLM call counts in 512 cycles, zero native_runs/analysis_artifacts at that earlier snapshot; no current delivery-rate inference. Active pushes use Bridge/Outbox independently of conversational context; query tools retrieve historical facts as needed. Model config Gemini 4 Hydrogen, compression enabled threshold 0.5 of effective input budget, target_ratio 0.2, persistent MEMORY/USER enabled (4000/2000 char budgets), daily/idle session reset 04:00/1440min, auto_prune false. /new or /reset resets active session, not QUANT history; /compress compacts history. Do not delete state.db for context cleanup. Exact active context cap remains provider/runtime dependent.

CLIENT-02 polish cb5da34 delivered offline, 290 PASS reported: V4 always used for eligible opportunities even when AI disabled/unavailable/rejected, explicit labels, mobile 4h summary, display-only formatting and causal 4H return with zero extra requests. Independent Sol QA pending, no installation inferred. New trade drafting/status tool and daily-use registration, actual model call/verified result/card delivery, and callback UX require live qualification within their existing authority. No new harness.

## CLIENT-03 native advisory and V5 convergence (2026-12-05)

Production event_advisory v2 uses UNIFIED_PREMIUM_V4; native_provider absent at inspection, so fixture receipts do not establish native AI. CLIENT-03B G1-G6 and strict Option B accepted offline at 13f67338. Genuine pending-trigger WATCH can receive FAST only with authentic bound preview, established positive obstacle, matching episode/plan geometry and no independent veto; broken/missing targets get deterministic-only. admitted=False stays unchanged. Distinguish policy skip/cooldown/disabled/real failure; no fake AI results or levels. Token usage provider-reported where present, otherwise explicitly labeled ceil(UTF-8 bytes/3) estimate (not exact or proven upper bound) plus independent bytes cap. Validate five-event burst, latency and real usage during authorized canary; no new daemon absent measured need. Native model/config and 10s timeout suitability remain unverified. V5 from 54452d7 integrates once with AI fix. Replace quant-s5 with quant-s5-daily-use only in authorized release, preserve backup and do not co-enable; live model receipt and actual mobile rendering are separate evidence from offline JSON/fixture tests.

## Current native runtime and client integration (2026-12-06)

Native provider configuration directly inspected: event advisory v2 enabled, gemini / gemini-4-hydrogen, UNIFIED_PREMIUM_V4 compatibility mode with V5.1 renderer. Release evidence confirms exclusive quant-s5-daily-use registration (five tools), old quant-s5 disabled. Hotfix fae80a2 addressed polling retry and deadline handling; actual one-shot diagnostic completed in 10.937s but strict token verification rejected 1529 reported output against 512, with 1231 reasoning reported. Actual verified advisory-to-card path remains open. Deterministic inspection received a fresh Feishu SENT ACK separately. Do not equate a completed Runs API status or deterministic ACK with VERIFIED AI.

CLIENT-05 alternative implementations separate visible, aggregate/reasoning and total usage with differing unknown-usage handling; retain exact provider semantics, explicitly estimated counters and bounded bytes, timing, schema and evidence validation. Compare under independent QA; do not relax hard gates by silently subtracting reasoning. Preserve Option B, G6 policy skip vs failure, exact Outbox identity and deterministic fallback. Signed callbacks, selector routing, linked response and in-place update require actual ingress/Feishu qualification; browser/mock tests are not live evidence. No new Harness. See PROJECT_STATE section 27.
