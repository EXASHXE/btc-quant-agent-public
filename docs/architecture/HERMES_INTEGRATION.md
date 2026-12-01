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

The original II-B1 Sol WEB HOLD identified these safeguards as F01–F06.
- F01: physical fail-closed upstream budget enforcement across retries and auxiliary calls;
- F02: trusted human/automation principal binding;
- F03: accurate usage telemetry with UNKNOWN preserved and no inferred cache savings;
- F04: permanent memory/skill isolation;
- F05: authenticated sender, immutable artifact persistence and follow-up identity;
- F06: scoped credentials, bounded egress and effective filesystem isolation.

A tool denylist alone does not prove memory or sandbox isolation. A session/cache hit does not prove a trusted principal or actual cost savings. II-B1 uses native Hermes with the Owner-authorized open non-private context. Relevant sanitized market, account risk, position, order and journal data is permitted. F04 isolates unauthorized memory and skills. Never disclose credentials, signatures, tokens, raw UID/email or other private identifiers.

II-FIX at `766489c` closes F01–F06 offline within Neon WEB's acceptance scope and integrates the path in `run_radar.py` with a default-off entry point. Sol WEB confirmation remains pending. P1-B is the scoped live verification for the provider and interactive Feishu path under its applicable grants.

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
