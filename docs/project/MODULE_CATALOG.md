# QUANT — Module Catalog and Goal Coverage

## Current Core Base inventory — 2026-12-11 (Post-R5 & 9-Domain Consolidation)

Directly counted Python source files under `packages/*/src` at `main` & `origin/main` **`f0e8e9e`** (all physical lines including blanks/comments; tests excluded; S9 experimental strategy runtime migrated out in R5 `24bd072`, 9-domain SQLite consolidation landed in `f0e8e9e`).

| Production package | Source files | Lines | Boundary |
|---|---:|---:|---|
| `quant_transport` | 13 | 3,117 | Public transport, Layer 2 read-only client, and domain SQLite helpers |
| `quant_runtime` | 3 | 469 | Version-independent runtime paths, config, and `quantctl` |
| `quant_core` | 44 | 18,236 | Deterministic market admission, frozen B2, Radar, Guardian, and `StrategyProtocol` |
| `quant_agent_bridge` | 54 | 30,433 | V6.11 Feishu cards, Hermes bridge, consolidated outbox/workspace delivery |
| **Total** | **114** | **52,255** | **Minimal four-package production Core Base (`-15,172` lines vs R4 `be3d120`)** |

Offline `quant_research` is isolated on local branch `research/foundation` (**`ceb4b9d`**, independently verified `40` Python source files / `17,558` physical lines `-80.9%`, including byte-identical `ml_data/` at `14` Python files / `9,794` lines, plus `12` Python test files / `3,638` lines; `QA-NEON-R20-PRE0-SLIM-RESEARCH-20261212-R2` `ACCEPTED_OFFLINE` and locally fast-forwarded from `2c370ae`), with Research 1.0 permanently archived at immutable tag `archive/research-1.0-v1.5-final` and branch `archive/research-1.0` (`2c370ae`). See [Research 2.0 Charter](STRATEGY_RESEARCH_2_0_CHARTER.md). The RC3 catalog below is retained as dated historical evidence, not a current inventory.

## Historical RC3 inventory

**Basis:** RC3 release inventory, installed package metadata, Hermes plugin registration evidence, and the 2026-12-02 consolidated development checkpoint.

**Mode:** Source inventory and requirement coverage; not a permission grant. This is a dated RC3 inventory, not a live release/runtime status source. Use CURRENT_CONTEXT and PROJECT_STATE for current baseline and qualification.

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

## 4. RC3 goal coverage

| Goal | Assessment | Limitation |
|---|---|---|
| Personal, local, noncommercial decision support | Implemented as product scope | In-process production behavior remains unverified |
| Bounded Binance PUBLIC_MARKET | Implemented and bounded | Wave 3 LB-02 accepted within bounded scope: one complete genuine scan after a separate failed-closed attempt |
| BTC/ETH/SOL multi-timeframe analysis | Implemented in Core | Three-symbol genuine B2/Feishu chain accepted in Wave 3; recurring runtime unverified |
| Frozen B2 deterministic decision engine | Implemented and frozen | No profitability or promotion claim |
| Deterministic Card A and Feishu delivery | Code implemented | Wave 3 LB-05 accepted: 3/3 provider acknowledgments; visual confirmation Owner-attested only |
| Hermes interactive query | Plugin registration and bounded startup accepted | LB-06 HOLD: required tool-use and journal readback not corroborated |
| Card B / proactive AI | Partial code; disabled | Runtime enablement remains gated. See the Wave II overlay for F01–F06 offline correction. |
| Manual feedback and local journal | Code implemented | LB-06 interaction/journal corroboration remains HOLD |
| PRIVATE_USER_DATA | Synthetic contracts only; locked | No live private API integration |
| TRADE | Intentionally disabled | No order route or execution authority |
| S9 strategy runtime | Code and offline tests present; default-off | No production activation or approved config switch |
| Background Radar recurrence | Code/templates present; not active | No recurring timers or Gate C authorized |
| Quantitative research | Framework implemented; qualification incomplete | F2-B inconclusive; no strategy promoted |
| RC3 installation | M2 closed, installed-stopped | No runtime inference from M2 |
| Hermes startup | M3 Option A closed | In-process runtime unverified; G-03 stop timeout corrected, other warnings open |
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

RC3 counts above remain frozen. All three Wave I packages and the consolidation have offline Worker handoffs; no new production capability accepted. Revisions and seals: [PROJECT_STATE](PROJECT_STATE.md).

| Area | Offline delivered capability | Remaining boundary |
|---|---|---|
| quant_transport | 1–10 symbols, bounded scan-scoped proxy reuse; synthetic signed GET account transport | No live expanded universe/account access; clock guard unchanged |
| quant_core | Durable CandidateEventV1 event bus, monitoring contracts, account normalization/cache | Source re-pinning and advisory/delivery separation delivered in Wave I consolidation |
| quant_agent_bridge | Candidate classifier, leased fixture LLM gate, EventAdvisoryV1 verifier, separate Card B rendering, account provider | No verified real LLM adapter, live Card B or live private context |
| infrastructure/s6-radar | Safe/off cadence, overlap guard, retention and locked wiring | No scheduler activation, recurrence or deployment |
| quant_research | Preserved offline regression coverage | No new research count, outcome, Holdout access or promotion |

Worker full Python 3.12 tests: I-1 936/936, I-2 970/970, I-3 1018/1018 each editable/wheel. Seal checks: 13/13, 21/21, 39/39. No new independent test reproduction. MarketContext compatibility changed in I-1; remains stdlib-only. Frozen B2 and clock pins protected.

Wave I consolidation completed at ff20718, 1019/1019 each install mode reported; 1.1.0.dev0 metadata and advisory/delivery split delivered. Broader journal UX and strategy onboarding remain pending. PRIVATE_USER_DATA default locked; TRADE disabled; S9/Proactive AI default-off.

## 7. Wave II-A development overlay

Historical II-A delivery a780bbe on feat/v1.2-wave2-a; four distribution versions remain 1.1.0.dev0. Worker-delivered, independent QA/closeout not verified.

| Module/area | Delivered offline |
|---|---|
| collection_planner.py, collector/admission, rolling_cache | Finalized-bar incremental planning, bounded repair/fallback and durable reused-bar provenance |
| budget.py, transport_v3.py | Durable single-proxy circuit breaker at scan boundaries |
| prospective_scorecard.py | Two-table prospective signals/outcomes versus actual-trade reconciliation, pre-filter capture |
| runtime_telemetry.py | Bounded 512-cycle telemetry |
| layer2.py, account_context.py, account_context_provider.py, CLI | Live-capable signed GET bridge, new AccountRiskSnapshotV1 and PositionSnapshotV1, frozen AccountContextV1, default-locked cache |
| run_radar.py and Radar runtime | Incremental scan and scorecard/telemetry integration |

Worker reports 1039/1039 in each install mode; no independent reproduction or dedicated seal verified here. No actual Layer 2 activation, outcome-based research trial or production runtime acceptance. RC3 inventory remains unchanged.

## 8. Roadmap V2.1 Layer 2 overlay

The L2 fix at a795203 bounds the decoded/wire cap to 4 MiB for the three Layer 2 GET routes and covers full-portfolio aggregate regression. The Worker reported 74 focused passes. Neon issued ACCEPTED_WITH_BOUNDED_SCOPE and the Owner reported a foreground read-only FRESH result (USER_SUPPLIED).

## 9. Wave II-B/C and II-FIX development overlay

| Area | Delivered offline | Remaining boundary |
|---|---|---|
| B1 Core | opportunity_triage.py, portfolio_risk.py, position_guardian.py | Original B1 Sol HOLD retained. See II-FIX for offline correction scope. |
| B1 Transport/Bridge | Normal/Algo open-order GETs, EventAdvisoryV2, adaptive routing, sanitized context, deterministic fallback and critical alert rendering | Originally fixture-based; subsequent P1-B component drill, not recurring production |
| B2 workflow | opportunity_watchlist.py, feishu_interaction.py, review_privacy.py, exchange_history.py, review_storage.py, review_reconciliation.py, trade_memory.py, opt-in quant-s5-daily-use companion | Neon ACCEPTED_OFFLINE; live gateway and real linked reconciliation pending; G1 individual history probes recorded; historical Algo orders not delivered |
| C strategy | factor_registry.py, regime_router.py, shadow_strategies.py, S9 shadow catalog, prospective_scorecard.py | Neon ACCEPTED_OFFLINE. Squeeze+OI abstains without certified OI history. |
| II-FIX integration | F01–F06 corrected offline and wired end to end in `run_radar.py` with default-off behavior | Neon ACCEPTED_OFFLINE at `766489c`. Sol F01/F02 and F03 offline wiring rechecked; F04–F06 residual review open; P1-B component drill recorded. |
| Intelligence / WS | Deferred from C by Owner | Macro/sentiment, intelligence reports and WS Sentinel. Revisit WS Sentinel after a measured REST gap. |

See [PROJECT_STATE](PROJECT_STATE.md) for source identities, reported dual-mode totals, targeted reproduction and acceptance scope.

## 10. G0 consolidated development overlay (not RC3 inventory)

Candidate 69bd108be79dfbf51566efb6211d85f09c5356f1 accepted offline. P0 and P1 were merged with both source-pin sets preserved. The four-package boundary remains unchanged.

| Owner | Added or consolidated modules | Remaining integration |
|---|---|---|
| Core | plan_manifest.py, collection_planner.py, collector.py, RuntimeTelemetryViewV1, observability_views.py, CycleLineageStatusV1, matched prospective comparison | Runtime consumer, recurrence and evidence provenance |
| Core strategy | TREND_PULLBACK_SHADOW_V1, SWEEP_RECLAIM_SHADOW_V1, SQUEEZE_OI_SHADOW_V1; immutable Regime Router | Certified OI, common cost and empirical qualification; B2 sole eligible |
| Bridge | EvidenceReferenceV2, event_llm_gate.py metering, callback/card binding, outbox ambiguity guard, manual journal lifecycle, ReviewWindowSummaryV1 | Native provider and actual gateway ingress/delivery |
| Bridge projection | read_projection.py / PrivateReadProjectionV1, facade.py, stage8_facade.py | Trusted recipient-bound production query integration; separate stores retained |
| Infrastructure | preflight_radar.py and S6 runbook version/timer alignment | G2 release, rollback and authorized activation |
| Transport / account | Eight signed GET routes across core, open orders and history | G1 aggregate receipt reconciliation; static CA; exact live grants |
| Research | G4 design reports only; proposed CertifiedOiSeriesV1 and Shadow-vs-B2 protocol | Independent design QA, implementation and qualification separately authorized |

The six private SQLite stores remain separate: account_context, exchange_history, manual_trade_journal, opportunity_watchlist, prospective_scorecard and trade_memory. Use approved owner-only roots, existing schema/application IDs, stable linkage and read-only projections. G0 test logs report 1127 per mode; Neon targeted 25/25 reproduced. No production or research eligibility change.

## v1.3 candidate inventory overlay (not installed or integrated)

| Module / lane | Candidate status | Remaining proof |
|---|---|---|
| CertifiedOiSeriesV1 / OI publication / scorecard | G4 accepted offline at 20b26513, merged into v1.2 | Venue semantics, causal tape, scheduled shadow capture |
| Native daily-use bootstrap / ingress / Guardian | G2/G2.5 accepted offline; installed 1.1.0.dev0, new timers not found | Actual config, grant, real callback, nonzero protection and recurrence |
| RegimeRouter V2 / multi-horizon discovery / extended collection | Track 1 dc19a9f3 accepted offline | Integration, source pin reconciliation, real data readiness |
| Portfolio risk and triage / advisory policy and cards | Track 2 a3c5362 R2 Worker delivered | Independent Sol review; durable cross-cycle integration and Owner opt-in |
| Simple baseline / multi-horizon replay / attribution diagnostics | Track 3 f0561a5 R2 Worker delivered | Independent Sol review; BAR_MODELED_REPLAY only |
| SCI-01 | Authorized read-only reports | Delivery and independent review pending |

The historical maturity baseline remains unchanged until operational evidence supports re-rating. No runtime import from Core into Research; four packages and native Hermes retained.

## Integrated v1.3 and early runtime overlay

e447fa74 is the installed v1.3.0 release candidate with integrated Router V2, horizon discovery, risk reservation, authoritative advisory metadata and BAR_MODELED_REPLAY research. Radar/Guardian timers observed active. Scientific and runtime status are distinct. The ARCH-01 Worker reports 138 tracked package Python files matched installed bytes and three reversible optimization proposals; in-process Hermes bytes, live horizon firing, model reply, Feishu delivery and G3 qualification remain unverified. EXP-0 report supplies proposed funnel/admission contracts, not an implemented module.

## Overnight isolated module overlay (not installed)

ARCH-SIMPLIFY d0d8110 and SCI-EXP0-IMPL 7c0496f add verified publication reuse, nominal-plan unification, no-work telemetry, signed admission, exit contract and funnel; imported into afbf62d9, qualification HOLD. CLIENT-01 606621d5 adds unified_opportunity_view.py, premium V4 rendering and bounded update/callback/native Runs seams; QA pending. Guardian P0 changes five paths for capture/error/retention semantics but has unresolved tests and temporary commit custody. EXP0A afb55ac1 adds exp0_causal_adapter.py; v1.4 cb47a0e4 adds strategy_onboarding.py, static prep only. Current installed inventory remains e447fa74 v1.3.0; no maturity re-rating without operational evidence.

## SCI-02 and runtime C inventory overlay

A afbf62d9 now has final full WSL gate PASS, not installed. B 2dc7373 durable branch but regression gate red. C a59cf916 adds causal ATR sidecar extension, market_summary_view.py, summary delivery outbox, revision-bound callbacks and opt-in V4 native Runs wiring; not independently accepted or installed. SCI-02A base 016582e includes accepted-by-reference EXP0A; task extends existing causal adapter/funnel. SCI-02C uses existing exit_contract, simple_baseline, multi_horizon_replay and attribution_diagnostics; no parallel simulator or portfolio engine. SCI-02B reports only. No new implementation delivery observed for SCI-02. Preserve Research leaf, frozen paths and current installed inventory.

## W1.5 candidate inventory (2026-12-03)

Research isolated 2772cbe contains W1-A/B merged bridge, ledger V2 storage revision 3, DEV SQLite projector and bounded funding jitter admission (Neon QA `ACCEPTED_OFFLINE_SYNTHETIC`, 261/261 reproduced; pinned baseline for running Wave 2 R2 blind audit). Guardian isolated 6a0259c reconciles TLS tests and source pins (Neon QA `ACCEPTED_OFFLINE_SCOPED`, 130/130 reproduced, 139/139 Worker; `G-F03` rollback note retained). CLIENT-01 runtime a59cf916 passed Sol static/contract QA (lock-free targeted regression pending; `C-INT-01/02/03` tracked). Installed four packages remain 1.3.0.

## Planned `TRADE-01` module additions (proposed, not yet implemented)

Retains the four existing Python packages and native Hermes (no fifth core package):
- `quant_transport`: `trade_routes.py`, `trade_transport.py`, `trade_fixture.py` (independent Layer 3 USD-M normal & Algo order transport and `FixtureExchange`; Layer 2 GET-only contract untouched).
- `quant_core`: `trade_planner.py` (deterministic order leg planning, filter/risk/position-mode validation, reduce-only & TP/SL quantity checks; frozen B2 untouched).
- `quant_agent_bridge`: `trade_contracts.py`, `trade_store.py` (`bridge_trade_execution.sqlite`), `trade_coordinator.py`, `trade_cards.py`, plus V4 Feishu card/callback/Hermes NL drafting wiring (reusing `CLIENT-01` and opt-in `quant-s5-daily-use` companion).
- `quant_research`: zero new trade-execution dependencies; realized exchange results and hypothetical research outcomes remain strictly separate.

## v1.4 deployed and v1.5 isolated inventory (2026-12-05)

Installed manifest e0ed3b05, 167/167 Python payloads match; all four packages version 1.3.0 retained. TRADE-01 transport/FixtureExchange, Core trade planner, Bridge coordinator/store/cards/draft/status are implemented and offline-qualified, trade disabled; no live activation. Prior section's proposed inventory is historical.

| Isolated candidate | Modules / role | Maturity |
|---|---|---|
| d7c84dc Track A | Research multi_horizon_replay, metrics, exp0_causal_adapter, funnel_auditor, exit_attribution | Worker delivered, Neon QA pending; synthetic only, one historical pin deselected |
| 26ad71b Track B | Core regime_router_v3, immutable RegimeSnapshotV3, compare_v2_v3 | Worker delivered, Sol QA pending; 64 warmup guard, no cache change |
| cb5da34 CLIENT-02 polish | Radar, unified_opportunity_view, feishu_card/sender, market_summary_view | Worker delivered, Sol QA pending; no install |
| Track C | OpportunityScoreV2 / candidate specs | Planned, no delivery observed |

SCI-EXIT-01/03 foundation belongs to Track A; SCI-EXIT-02 not implemented as a qualified exit policy. Existing native Hermes asset files present; tool registration and end-to-end behavior not inferred.

## Current v1.5 inventory correction (2026-12-05)

Production source and installed manifest head 787e07e (version 1.3.0). Accepted isolated components: Research Foundation d7c84dc, regime_router_v3.py 8cc3ffa, ScoreV2/strategy candidates fb46771, exit_study_v2 and causal H1 prep 081d92d, rolling cache/RegimeV3ShadowTelemetryRecord 204e7ac, mobile V5 54452d7, event advisory G1-G6 and strict Option B 13f67338. Stage 2 d054f95 delivered, independent integrated QA pending; no new runtime maturity or inventory totals inferred. See PROJECT_STATE section 26. No strategy promotion after S01 L2 failure.

## Current installed v1.5.1 and isolated v1.5.2 inventory (2026-12-06)

Installed fae80a2, distribution 1.3.0, four packages; current release handoff reports 160 Python sources with byte parity. Historical RC3 counts above are not current counts. Core includes regime_router_v3, regime_v3_shadow_telemetry, opportunity_scoring_v2, strategy_candidates_v2 and 64-day rolling cache; H3 default-off. Research includes exit_attribution, exit_study_v2, dev_sqlite_projector and causal admission/MTM/funding helpers. Bridge includes unified V5.1 renderer, market summary and inspection projections, native event advisory/gate, Hermes Runs polling and exact delivery identity. Runtime horizon_advisory supports opt-in passive telemetry using existing inputs. No new harness or package.

Isolated Wave B adds exit_study_v2_empirical, h2_sweep_reclaim, h2_price_squeeze, s02_v2_comparator and protocol_v2_diagnostics; correction 295eb29 pending delta QA. CLIENT-05 Sol adds client05_cards, client05_interaction, exit_math_view and market_review; Neon adds feishu_v52_neon and extends existing unified view/interaction. Both have separate token-accounting and callback implementations and remain isolated, not production modules. Consult exact candidate diffs and current queue before selecting a write set.
