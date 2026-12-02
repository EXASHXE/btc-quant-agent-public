# QUANT v1.0 — Native Hermes Integration

This document describes how QUANT integrates with the native Hermes Agent Loop. Current runtime and acceptance status is owned by docs/project/PROJECT_STATE.md.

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

Persist Opportunity Watchlist by episode_id independently of Event Bus TTL. Authenticated details/track/skip/intended action/manual journal and natural-language queries must be idempotent and preserve provenance. Intended action is not an actual fill. Retrieve bounded personal trade memory on demand without automatic config changes. See [PRODUCT_ROADMAP](../project/PRODUCT_ROADMAP.md).

## 9. Wave II-B delivered interfaces

B1 EventAdvisoryV2 adds structured numeric binding, adaptive routing and fixture-based verification with Owner V2.1 deterministic fallback and critical-alert bypass. B2 opt-in quant-s5-daily-use companion extends native quant_query, with capture-bound human actions, durable watchlist, journal, read-only history/reconciliation and bounded trade memory. Neon offline acceptance covers synthetic registry/gateway ingress and targeted reproduction; it does not prove actual provider, Feishu callback or delivery, account data or runtime activation. Preserve existing principal, isolation, usage and disclosure rails; no second harness.

## 10. G0 offline candidate and G2 production adapter

P1-B at 766489c recorded a native Hermes FAST invocation, two genuine outbound Feishu acknowledgements and isolated handler drills on synthetic opportunity input. It did not prove a genuine naturally admitted opportunity or an external inbound user callback. P0 adds typed evidence, liquidity false-positive correction, token metering with UNKNOWN telemetry, signed card-bound callbacks and text commands through a shared handler, and durable AMBIGUOUS send handling. P1 adds recipient-bound private projections. Both are integrated offline at 69bd108.

G2 at `d90b7810` is accepted offline and integrated into `feat/v1.2-consolidated`. It provides one native Hermes V2 adapter, signed Feishu gateway callback and text ingress, and independent deterministic Guardian cadence. Delivery distinguishes NOT_SENT, READY, AMBIGUOUS and SENT. Only acknowledged delivery can be SENT. The legacy V1/Stage8 readers and bounded rollback remain part of the release contract. The three-symbol default uses 39 nominal GETs and the opt-in five-symbol preset uses 63. New services and timers, Layer 2, Proactive AI, and S9 default off. Provider use, Feishu delivery, recurrence and service changes require applicable Owner grants. G3 requires authorized human round trips and recurring evidence. [Project State](../project/PROJECT_STATE.md)

## v1.2 installed and v1.3 advisory overlay

G2.5 supports revocable live read-only/recurrence grant windows up to 365 days, protected bootstrap and ingress CONFIG_RELOAD_REQUIRED behavior. It does not issue standing authority automatically. Host installed distribution version is 1.1.0.dev0; named new service/timer units were not found at the current inspection. Native gateway active does not prove end-to-end QUANT runtime.

Track 2 R2 proposes candidate-bound qualification/risk metadata and trusted, active local Owner advisory policy across Card A, Hermes and Feishu. Unvalidated personal advisory must be visibly distinguished from frozen B2 and economically qualified strategies, with no model-driven status upgrade or trade action. R2 independent QA and Wave 2 runtime integration pending. Preserve deterministic fallback, critical bypass, recipient binding, revocation and truthful delivery; partial/unknown protection alert routing remains a review item.
