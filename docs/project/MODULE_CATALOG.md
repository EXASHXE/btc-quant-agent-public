# QUANT v1.0 — Module Catalog and Goal Coverage

**Basis:** RC3 release inventory, installed package metadata, Hermes plugin registration evidence, and the 2026-12-01 project checkpoint.  
**Mode:** Source inventory and requirement coverage; not a permission grant.

## 1. Release identity and package inventory

- RC3 source commit: c6d0ea8b79ba14b13a182a03164a2505e0239e27.
- RC3 release manifest SHA-256: 2ea3f781d09448cfa72875ce087fbd569055491ca8ca2aa823d6ce33416db638.
- All four distributions report version 1.0.0rc3.

| Package | Python modules | Source lines | Responsibility | Current disposition |
|---|---:|---:|---|---|
| quant_transport | 7 | 1,290 | Bounded public-market HTTP/TLS, exact routes, request budgets, venue clock and scope | KEEP |
| quant_core | 29 | 17,646 | Market normalization/admission, frozen B2 decisions, causal MarketContext, Radar V2, risk and strategy runtime | KEEP; B2 frozen; S9 default-off |
| quant_agent_bridge | 19 | 10,243 | Hermes boundary, cards, Feishu rendering/delivery, query, feedback, journals, account-overlay contracts and publication gates | KEEP selected MVP paths; Card B/proactive AI disabled |
| quant_research | 47 | 10,293 | Offline datasets, manifests, chronological partitions, simulator, costs, validation, metrics and Track A/B/C | FREEZE off MVP path; preserve RC3 files |
| **Total** | **102** | **39,472** | Four separately versioned packages | — |

The separate native quant-s5 plugin entrypoint is 569 lines plus plugin.yaml; it is not included in the four-package module count. Test files, scripts, infrastructure, and Hermes host code are also excluded.

The RC3 release bundle is the source of truth for RC3 claims. The separate v1.0-rc1 source lineage and other historical workspaces must not be silently merged into this inventory.

## 2. Package responsibility map

### quant_transport

- budget.py: durable spend-before-dispatch request budget.
- clock.py: venue-time bracketing and monotonic projection.
- http_entity.py: bounded response parsing and wire limits.
- routes.py: exact Binance USD-M public GET contract and request debit.
- scope.py: protected local scope and secure path checks.
- transport_v3.py: bounded TLS/HTTP exchanges.
- __init__.py: unsigned public-market package boundary.

This is not a private-account client or trade-execution client.

### quant_core

- **Admission and B2:** admission.py, collector.py, engine_v1.py, model.py, normalize.py, usd_m.py, journal.py, reader.py, fixtures.py, cli.py.
- **MarketContext and Radar:** market_context/context.py, contracts.py, orderflow_proxy.py, primitives.py, structure.py, volume_profile.py, radar_snapshot.py, radar_runtime.py, rolling_cache.py.
- **Risk and strategy:** risk_v1.py, strategy_v1.py, strategy_b2_adapter.py, strategy_catalog.py, strategy_contracts.py, strategy_selection.py, strategy_runtime.py, strategy_journal_v2.py.

The strategy catalog is allowlisted. Selection parses configuration strictly, binds approval, and reloads at cycle boundaries. Runtime code provides drain/switch/rollback and shadow isolation. These modules do not mean S9 is enabled or that production strategy switching is authorized.

### quant_agent_bridge

- **Hermes/product:** cli.py, facade.py, context_reader.py, hermes_adapter.py, hermes_runs_client.py, __init__.py.
- **Cards and delivery:** analysis_card.py, feishu_card.py, feishu_sender.py, outbox.py, s9_publication.py, proactive_analysis.py.
- **Account and journal:** account_model.py, account_overlay.py, account_store.py, stage8_facade.py, manual_journal.py, journal_cli.py, synthetic_fixtures.py.

Account modules provide contracts, local persistence, and synthetic/offline calculations only. They do not enable PRIVATE_USER_DATA.

### quant_research

- **Foundation:** dataset store/ingestion/downloader/profiler, manifests, partitions, validation, causal features, cost/funding models, historical replay, simulator, metrics, reports, registry and CLI.
- **Track A:** preregistered evaluation, gates and deterministic rendering.
- **Track B:** regime, factors, entry/exit, primitives, specifications, evaluation and rendering.
- **Track C:** regime, factors, entry/exit, primitives, specifications, gates, evaluation, Radar context, registry and rendering.

The package is offline-oriented. Its presence does not authorize DEV/Holdout access, outcome materialization, additional trials, or promotion.

## 3. Hermes and Radar assets

The RC3 quant-s5 plugin registers five tools: quant_query, quant_feedback, quant_market_context, quant_account_overlay, and quant_manual_journal. It registers pre_gateway_dispatch and pre_tool_call hooks. The isolated Phase 2 test proved plugin load/registration in a temporary profile only.

Radar assets include run_radar.py, run_analysis.py, preflight_radar.py, cadence_policy.py, check_hermes_rc2.py, and service/timer templates. Shipped field units remain absent; templates are not active schedulers.

M2 maintenance helpers are evidence/issuance tooling, not normal product runtime modules.

## 4. Original goal coverage

| Goal | Assessment | Limitation |
|---|---|---|
| Personal, local, noncommercial decision support | Implemented as product scope | In-process production behavior remains unverified |
| Bounded Binance PUBLIC_MARKET | Implemented and bounded | Wave 3 records one genuine scan; independent acceptance pending |
| BTC/ETH/SOL multi-timeframe analysis | Implemented in Core | Not verified through accepted end-to-end production runtime |
| Frozen B2 deterministic decision engine | Implemented and frozen | No profitability or promotion claim |
| Deterministic Card A and Feishu delivery | Code implemented | Wave 3 reports provider acknowledgment and local render; recipient display not independently proven |
| Hermes interactive query | Plugin registration and bounded startup accepted | LB-06 HOLD: required tool-use and journal readback not corroborated |
| Card B / proactive AI | Partial code; disabled | F01–F06 remain blockers |
| Manual feedback and local journal | Code implemented | LB-06 interaction/journal corroboration remains HOLD |
| PRIVATE_USER_DATA | Synthetic contracts only; locked | No live private API integration |
| TRADE | Intentionally disabled | No order route or execution authority |
| S9 strategy runtime | Code and offline tests present; default-off | No production activation or approved config switch |
| Background Radar recurrence | Code/templates present; not active | No recurring timers or Gate C authorized |
| Quantitative research | Framework implemented; qualification incomplete | F2-B inconclusive; no strategy promoted |
| RC3 installation | M2 closed, installed-stopped | No runtime inference from M2 |
| Hermes startup | M3 Option A closed | In-process runtime unverified; G-03 reconciliation pending |
| Gate B/C | Wave 3 closed for I-1 progression by Owner waiver | LB-06/LB-07 waived, not independently accepted as PASS; Gate C remains deferred and unauthorized |
| PWA/native application | Deferred | Feishu remains the current client direction |

## 5. Simplification decisions

- Keep the four package boundaries; do not merge them solely to reduce file count.
- Reuse native Hermes rather than building a second general-purpose Agent Loop.
- Keep deterministic Core decisions separate from model-generated explanations.
- Keep account snapshots, manual journal, Core decision journal, strategy journal, outbox, and research stores separate where trust, retention, or write semantics differ.
- Do not merge validators, installation helpers, SQLite stores, or Radar/S9 paths without a call-graph and boundary review.
- Preserve manifest-verified RC3 files; the MVP cut changes the operational path, not the physical release inventory.


## 6. Wave I v1.1 development overlay (separate from RC3 inventory)

The RC3 package counts above remain frozen. Wave I is developing a separate v1.1 source tree from the immutable RC3 archive; in-progress files are not part of the accepted RC3 inventory and do not change the release manifest.

| Package / area | I-1 target responsibility | Status |
|---|---|---|
| quant_transport | Config-driven 1–10 symbol universe, request/weight budgeting, per-symbol isolation, bounded local-proxy Keep-Alive | IN_PROGRESS |
| quant_core | Durable SQLite Candidate Event Bus, semantic classifier, CandidateEventV1 and AccountContextV1 contracts, bounded retention integration | IN_PROGRESS |
| quant_agent_bridge | Consumer-facing typed contracts for later event-driven evaluation; AccountContextV1 remains UNAVAILABLE_LOCKED | CONTRACT_PREPARATION |
| infrastructure/s6-radar | Safe/off scheduling templates, non-overlap guard and rolling sidecar pruning | IN_PROGRESS |

I-1 acceptance remains offline: preserve B2 V1 and REPLAY_MATCH parity; retain the 5,000 ms CLOCK_UNCERTAIN guard, TLS verification and retry=0; enforce SQLite 0600, deterministic dedup/cooldown, TTL/queue bounds and restart behavior; validate the shared contracts; and prove no quant_research dependency from quant_core or quant_agent_bridge.

Wave I sequencing is I-1 → I-2 → I-3. I-2 is the planned event-driven LLM gate consuming CandidateEventV1 and producing selective human-facing cards. I-3 is a separately authorized read-only Layer 2 integration using AccountContextV1; it must remain UNAVAILABLE_LOCKED until that authorization exists. Neither I-2 nor I-3 is dispatched.

At the latest checkpoint, I-1 was still running. The Owner approved isolated private temporary scratch for synthetic tests only. The first broad attempt (63 passed / 55 failed) is retained as a failed environment-constrained attempt; the affected suites subsequently passed 139/139. Full offline validation in editable and wheel-install modes remains in progress; partial editable-mode output has surfaced failures, with final totals and diagnosis pending. No v1.1 module count, release, runtime, or production capability is accepted yet.
