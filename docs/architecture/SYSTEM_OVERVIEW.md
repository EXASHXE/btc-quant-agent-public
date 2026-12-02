# QUANT v1.0 — System Overview

This document describes the technical architecture. Current deployment, acceptance, and permission status is owned by docs/project/PROJECT_STATE.md.

## 1. Product architecture

QUANT separates public-market transport, deterministic market decisions, human/Agent integration, and offline research.

~~~mermaid
flowchart TD
  V[Approved public venue endpoints] --> T[quant_transport]
  T --> C[quant_core]
  C --> J[Decision journal and evidence]
  C --> A[Deterministic Card A]
  C --> R[Radar / MarketContext]
  A --> B[quant_agent_bridge]
  R --> B
  B --> H[Native Hermes Agent Loop]
  H --> F[Feishu / human-origin interaction]
  Q[quant_research offline] -. reads approved Core contracts .-> C
  P[PRIVATE_USER_DATA] -. locked .-> B
  X[TRADE] -. disabled .-> O[No order execution path]
~~~

The model is not the market-state authority. quant_core owns deterministic admission and decisions. quant_agent_bridge owns presentation, human-origin interaction, and controlled delivery. Hermes provides the native Agent Loop, session, provider, and tool lifecycle. Do not build a second general-purpose harness.

## 2. Four-package dependency model

| Package | Primary boundary | Key responsibilities |
|---|---|---|
| quant_transport | Network | Bounded HTTP/TLS, exact public routes, request budgets, venue clock and scope |
| quant_core | Deterministic domain | Normalization, causal admission, frozen B2 decisions, risk, MarketContext, Radar and strategy runtime |
| quant_agent_bridge | Product/integration | Cards, Hermes adapter, Feishu, human feedback, journals, account-overlay contracts and delivery |
| quant_research | Offline research | Dataset manifests, chronological partitions, replay/simulation, costs, validation, metrics and Track A/B/C |

Dependency direction:
- quant_transport is consumed by quant_core.
- quant_agent_bridge consumes Core/Transport contracts.
- quant_research consumes Core contracts for offline evaluation.
- quant_core must not depend on quant_research.
- Hermes is the native host runtime; quant-s5 is the bridge plugin, not a fifth core package.

The detailed package/module inventory and release counts are in docs/project/MODULE_CATALOG.md.

## 3. Three-layer API model

| Layer | Data | Intended interface | Architectural separation |
|---|---|---|---|
| Layer 1 — PUBLIC_MARKET | Klines, ticker, order book and approved public derivatives context | Bounded unsigned public transport | Exact route allowlists, request budgets, normalization and causal admission |
| Layer 2 — PRIVATE_USER_DATA | Positions, fills, PnL, open orders, stops, fees and funding | Independent GET-only client. Scoped fix accepted and foreground FRESH reported by Owner. | Separate read-only credential, data store and explicit scope |
| Layer 3 — TRADE | Order placement, cancellation and position execution | Not implemented as an enabled product path | Separate trade credentials and execution boundary; no inheritance from data layers |

The layer permission states are controlled only by docs/project/PROJECT_STATE.md and docs/governance/AUTHORITY_AND_BOUNDARIES.md. Package presence does not enable a layer.

## 4. Core data and decision flow

1. Transport acquires only approved public data within route and request budgets.
2. Core normalizes venue payloads and admits closed/causally valid market data.
3. Frozen B2 evaluates deterministic market state, episode transitions, setup/trigger and action-time repricing.
4. Core writes append-only decision evidence and builds MarketContext/Radar snapshots.
5. The bridge renders deterministic Card A and exposes bounded human-origin query and feedback tools.
6. Optional AI annotation, account overlay and research output remain separate from deterministic market-state authority.

## 5. Product contracts

- Market decisions are deterministic and independently auditable.
- Card A is not rewritten by model-generated explanations.
- Human feedback is a separate explicit action and is not silently interpreted as a trade.
- Account overlays are isolated from public transport and require independent private-data permission.
- Research output cannot promote a strategy or rewrite Runtime eligibility.
- Delivery outcomes are recorded separately from market decisions.
- The system remains decision support; it does not imply autonomous order execution.

## 6. Source identity and change discipline

Use the RC3 release manifest and wheel identities for RC3 claims. The v1.0-rc1 source tree and other workspaces are separate lineages unless a bounded lineage review approves a merge.

Any architectural change must preserve package boundaries, immutable evidence, and the distinction between code presence, offline acceptance, production startup, runtime proof, and Owner authorization.


## 7. Wave I v1.1 evolution (offline progression closed; RC3 remains frozen)

Wave I keeps the four-package dependency model and evolves it in a separate v1.1 development tree initialized from the frozen RC3 archive. It is not a fifth package, a live migration, or permission to alter the installed RC3 runtime.

The staged flow is:

1. **I-1 — Monitoring and event infrastructure:** config-driven multi-symbol public-market scans feed unchanged deterministic Core/B2 decisions. Bounded Keep-Alive reduces connection setup overhead without relaxing clock, CA, hostname, request-budget, or retry controls. A local durable Event Bus records deterministic CandidateEventV1 events with deduplication, cooldown, TTL, bounded depth, and restart recovery. Radar scheduling templates remain safe/off until separately authorized.
2. **I-2 — Event-driven intelligence:** a bounded LLM gate consumes CandidateEventV1 and may produce selective human-facing Feishu cards. It cannot rewrite deterministic B2 market state or promote WATCH/NO_SETUP into EXECUTABLE.
3. **I-3 — Account-aware context:** AccountContextV1 provides a separate read-only account context boundary. Its default is UNAVAILABLE_LOCKED; live Layer 2 integration requires a separate Owner authorization. TRADE remains disabled.

I-1 through I-3 and the consolidated fix are offline Worker-delivered. Wave I is closed for progression at ff20718; I-2 fixture advisory verification is distinct from external delivery. I-3 uses synthetic loopback signed GETs and a default-locked cache/provider. Release packaging and deployment acceptance remain pending. No recurring scheduler, live market/Feishu/LLM request, service operation, account read, or production deployment is implied by this architecture plan. Current task status and blockers are owned by PROJECT_STATE.md and ACTIVE_QUEUE.md.

## 8. Wave II-A incremental runtime and account-aware foundation

Wave II-A source a780bbe is a clean offline development delivery, not a release. The four-package boundaries and Hermes harness remain unchanged. The scan path now plans finalized-bar incremental collection with bounded repair/fallback and binds reused bars to durable receipts; the transport adds a single-proxy breaker. Eligible deterministic samples enter a two-table prospective scorecard before filtering, with actual trade reconciliation kept separate. Local telemetry is bounded to 512 records by default.

AccountRiskSnapshotV1 and PositionSnapshotV1 extend frozen AccountContextV1. The Layer 2 foreground bridge and subsequent ordinary/Algo order and history GET extensions are offline delivered. The L2 fix has bounded Neon acceptance and a USER_SUPPLIED foreground FRESH result. Live verification of extended routes requires the applicable grant. Frozen B2 and clock guard remain unchanged.

## 9. Owner Roadmap V2.1 target flow (planned)

Approved market data -> deterministic eligibility and scorecard -> soft ranking and Fixed-R portfolio risk -> native Hermes zero/fast/strong advisory -> Feishu. Authorized eligible ordinary opportunities fall back to deterministic Card A on LLM failure; critical Guardian alarms bypass it. Full-portfolio GET-only account context includes off-universe positions. Watchlist, exchange observation, manual journal and scorecard are separate durable records linked by stable IDs. See [PRODUCT_ROADMAP](../project/PRODUCT_ROADMAP.md) for exact scope and gates.

## 10. Wave II-B/C and II-FIX development architecture

B1 separates hard admission, ranking, portfolio Fixed-R and deterministic Guardian from model interpretation. B2 adds durable episode watchlist and native Hermes companion, separate exchange/manual/prospective reconciliation and bounded personal memory. C adds static factor registry, confirmed-close regime routing and two shadow-only S9 strategies. B2 production identity remains the reference. Current Radar OI is uncertified and insufficient for Squeeze+OI. The Owner deferred macro/sentiment, intelligence reports and WS Sentinel from C.

II-FIX integrates the corrected B1 path end to end in `run_radar.py` with default-off wiring. The architecture retains four packages and the native Hermes harness. Deployment and live operation have separate gates. See [PROJECT_STATE](../project/PROJECT_STATE.md).

## 11. Consolidated Wave II and next runtime boundary

G0 at 69bd108 integrates the three shadow families, P0 workflow hardening and P1 architecture simplification offline. The nominal plan manifest centralizes finalized-window/request/weight derivation while wire accounting remains independent. Core remains deterministic. V2 advisory, typed evidence, token/call/deadline metering and Card A fallback are Bridge concerns. The separate Guardian cadence is a G2 target, not a deployed service. PrivateReadProjectionV1 composes six independent stores without combining their physical databases or provenance. The existing native Hermes harness remains the single integration host.

G1 bounded probes establish route-level observations; the aggregate history verdict discrepancy remains open. G2 must wire actual production adapters and separately qualified activation, G3 must prove recurring daily use. G4 design is delivered but not accepted or implemented. The earlier maturity audit is a baseline, not a production certification. See [ACTIVE_QUEUE](../project/ACTIVE_QUEUE.md).

## v1.3 candidate architecture overlay

One shared causal market publication feeds the frozen 32-bar B2 view and extended multi-horizon discovery view. Four-dimensional sparse Router V2 evaluates direction, structure, volatility and liquidity proxies; each horizon emits typed candidates with independent engineering and economic status. Unified triage and Fixed-R reservations coordinate horizons and account-wide exposure. Native Hermes/Feishu explain or deliver qualified advisory cards without changing deterministic facts; Guardian is independent of model latency. Research remains an offline consumer, not a Core dependency.

Track 1 is accepted offline; Track 2/3 R2 are delivered but not accepted. Wave 2 must wire and test this composition, with legacy B2 replay, rollback and default-off behavior. The current installed v1.2 runtime is not the v1.3 design. See PROJECT_STATE section 15.
