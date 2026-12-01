> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

# QUANT v1.0 — Project Module Catalog and Goal Audit

Date: 2026-12-01 UTC
Basis: RC3 release bundle, active RC3 venv package inventory, Hermes plugin assets and current V100 checkpoint.
Mode: READ_ONLY_SOURCE_INVENTORY_AND_REQUIREMENTS_AUDIT

## 1. Code identity and counting basis

Canonical RC3 release root:
 <PRIVATE_LOCAL_PATH>

RC3 source commit:
 c6d0ea8b79ba14b13a182a03164a2505e0239e27

Release manifest SHA-256:
 2ea3f781d09448cfa72875ce087fbd569055491ca8ca2aa823d6ce33416db638

All four RC3 distributions in the active venv report version 1.0.0rc3:
- quant-agent-bridge
- quant-core
- quant-research
- quant-transport

Direct AST inventory of installed Python source:
| Package | Python modules (including __init__.py) | Source lines | Primary responsibility |
|---|---:|---:|---|
| quant_transport | 7 | 1,290 | Bounded public-market transport, request budgets, clocks and scope |
| quant_core | 29 | 17,646 | Deterministic market engine, causal admission, risk, Radar and strategy runtime |
| quant_agent_bridge | 19 | 10,243 | Hermes-facing bridge, cards, Feishu, journals, account overlay and publication |
| quant_research | 47 | 10,293 | Offline dataset, simulator, validation and Track A/B/C research |
| Total | 102 | 39,472 | Four separately versioned packages |

These counts exclude tests, scripts, infrastructure, Hermes host code and the separate quant-s5 plugin entrypoint. The quant-s5 plugin entrypoint is 569 lines plus plugin.yaml.

The checkout <PRIVATE_LOCAL_PATH> is currently at 2a404719a9875acba2706b2cd9f292343ff263b0, the v1.0-rc1 lineage. It is not the same source identity as the RC3 release bundle at c6d0ea8b. Use the RC3 release manifest and wheel pins for RC3 implementation claims.

Other workspaces such as Quant-agent, Quant-agent-market-watch, Quant-agent-sanitized and quant-qrkp are separate historical, feature or research workstreams. Do not merge their code into the RC3 runtime inventory without a separately reviewed source-lineage task.

## 2. Package-by-package module map

### 2.1 quant_transport — 7 modules

- budget.py: durable spend-before-dispatch budget ledger.
- clock.py: venue-time bracketing and monotonic-clock projection.
- http_entity.py: bounded HTTP response parsing and wire limits.
- routes.py: exact Binance USD-M public GET contract and request debit calculation.
- scope.py: protected local scope, secure path checks and foreground confirmation.
- transport_v3.py: bounded TLS/HTTP exchanges over a scan-scoped connection.
- __init__.py: package boundary; unsigned public-market transport.

This package is the network boundary for bounded PUBLIC_MARKET acquisition. It is not a private account client or trade execution client.

### 2.2 quant_core — 29 modules

Core B2 / data admission:
- admission.py: durable receipt sequence and causal bar admission.
- collector.py: sequential two-tier market collection and durable publication.
- engine_v1.py: frozen B2 market decision, episode transition and action-time repricing.
- model.py: B2 market-only contracts and exact numeric helpers.
- normalize.py and usd_m.py: USD-M response parsing, Decimal normalization and coherence.
- journal.py and reader.py: append-only decision journal and read-only verification.
- fixtures.py: socket-free deterministic transport fixtures.
- cli.py: unified local operator commands.

MarketContext / Radar:
- market_context/context.py: pure MarketContextV1 builder.
- market_context/contracts.py: immutable types, exact validation and canonical serialization.
- market_context/orderflow_proxy.py: flow, activity, compression and OI/funding quality masks.
- market_context/primitives.py: exact Decimal causal primitives.
- market_context/structure.py: 1D/4H regime, liquidity pools and raw SFP geometry.
- market_context/volume_profile.py: fixed-point rolling volume profile and incremental accumulator.
- market_context/__init__.py: pure offline MarketContext package boundary.
- radar_snapshot.py: offline S6 Radar V2 snapshot producer, publisher and receipt admission.
- radar_runtime.py: opt-in assembly of contexts from already collected publications.
- rolling_cache.py: causal SQLite rolling history cache.

Risk and strategy:
- risk_v1.py: market geometry, filters, cost math and target levels.
- strategy_v1.py: causal features and direction-symmetric setup/trigger rules.
- strategy_b2_adapter.py: byte-parity adapter to frozen B2 V1.
- strategy_catalog.py: compile-time allowlisted strategy catalog.
- strategy_contracts.py: immutable strategy runtime contracts.
- strategy_selection.py: strict selection, approval binding and cycle-boundary reload.
- strategy_runtime.py: shared immutable inputs, drain/switch/rollback and shadow isolation.
- strategy_journal_v2.py: separate append-only S9 strategy journal.
- __init__.py: package boundary.

S9 modules are present in the release but S9 remains DEFAULT_OFF. Their presence does not imply activation or production strategy switching.

### 2.3 quant_agent_bridge — 19 modules

Hermes / product bridge:
- cli.py: local JSON CLI for queries, rendering, delivery and manual feedback.
- facade.py: read-only query facade and separate owner-entered feedback action.
- context_reader.py: strict read-only S6 Radar V2 context validation.
- hermes_adapter.py: typed boundary for native Hermes tools.
- hermes_runs_client.py: bounded client for the pinned Hermes native Runs protocol.
- __init__.py: offline-first bridge package boundary.

Cards / Feishu / durable delivery:
- analysis_card.py: immutable Card B artifact contract and projections.
- feishu_card.py: deterministic Simplified Chinese Feishu JSON rendering.
- feishu_sender.py: explicit authenticated Feishu delivery boundary.
- outbox.py: append-only delivery outcomes and one send attempt per delivery key.
- s9_publication.py: fail-closed S9 publication gate and trusted verifier adapter.
- proactive_analysis.py: durable proactive analysis planning and approval queue.

Account / human journal:
- account_model.py: Stage 8 account snapshot, risk-policy and overlay contracts.
- account_overlay.py: deterministic offline account overlay and stop classifier.
- account_store.py: append-only QACS SQLite snapshot store and strict local policy loader.
- stage8_facade.py: read-only composition over account snapshot, facade and manual journal stores.
- manual_journal.py: physically separate append-only manual trade journal.
- journal_cli.py: local-only manual journal CLI.
- synthetic_fixtures.py: deterministic synthetic fixtures for Stage 8 and journal tests.

The account modules implement data contracts, local persistence and synthetic/offline calculations. They do not mean PRIVATE_USER_DATA has been enabled.

### 2.4 quant_research — 47 modules

Shared offline research foundation:
- _common.py, _database.py: exact numbers, canonical serialization and research-only SQLite.
- baseline_b2.py: read-only projection into frozen B2 kernels.
- causal.py: exact indicators on closed chronological bars.
- cli.py: local archive, manifest and diagnostic commands.
- costs.py, funding.py: adverse fills, fees and historical funding cash flows.
- data_store.py, ingestion.py, downloader.py, profiler.py: point-in-time archive profiling, ingestion, verification and opt-in acquisition.
- historical.py, simulator.py: frozen historical diagnostics and chronological offline OHLC replay.
- interfaces.py, records.py: composable strategy contracts and immutable causal slices.
- manifest.py, partitions.py, validation.py: dataset provenance, isolated development/holdout stores and chronological validation.
- metrics.py, report.py, registry.py: reproducible reporting, experiment records and research registry.
- __init__.py: offline research package boundary.

Track A:
- track_a/evaluation.py: preregistered evaluation.
- track_a/gates.py: P3 promotion gates and deterministic conditional trial selection.
- track_a/render.py: deterministic gate report rendering.
- track_a/__init__.py: Track A package boundary.

Track B:
- track_b/regime.py: 1D directional regime.
- track_b/factors.py: 4H structure, funding veto and volatility gate.
- track_b/entry.py: stateless 1H trigger and path-integrity checks.
- track_b/exit.py: multi-day exit and trailing metrics.
- track_b/primitives.py: exact Decimal primitives and continuity checks.
- track_b/specs.py: preregistered Track B strategy specifications.
- track_b/evaluation.py: preregistered evaluation and global reconciliation.
- track_b/render.py: deterministic audit rendering.
- track_b/__init__.py: Track B package boundary.

Track C:
- track_c/regime.py: 1D/4H regime classification.
- track_c/factors.py: rolling volume profile, liquidity-pool map and CVD/absorption factors.
- track_c/entry.py: raw sweep veto, directional admission and entry intent.
- track_c/exit.py: target, risk and post-fill trailing contracts.
- track_c/primitives.py: liquidity pools, SFP geometry and rolling profiles.
- track_c/specs.py: closed preregistered parameter definitions.
- track_c/gates.py: promotion gates and cumulative trial reconciliation.
- track_c/evaluation.py: offline preregistered single-look evaluation.
- track_c/radar.py: read-only historical/synthetic market-structure context.
- track_c/registry.py: isolated immutable Track C slot ledger.
- track_c/render.py: deterministic audit handoff.
- track_c/__init__.py: Track C package boundary.

The research package is offline-oriented. Research module presence does not authorize new DEV/Holdout access, outcome materialization, additional trials or strategy promotion.

## 3. Hermes plugin and infrastructure

### quant-s5 plugin

Files:
- <PRIVATE_LOCAL_PATH>
- <PRIVATE_LOCAL_PATH>

Registered tool surface:
1. quant_query
2. quant_feedback
3. quant_market_context
4. quant_account_overlay
5. quant_manual_journal

Hooks:
- pre_gateway_dispatch
- pre_tool_call

The isolated A2-R-LITE Phase 2 smoke test reached the F03 post-publication observation and proved registration of these five tools and two hooks for RC3 in a temporary profile. It did not exercise handlers, connect a messaging platform, send Feishu messages or prove production Gateway runtime.

### S6 Radar infrastructure

The RC3 source contains:
- run_radar.py: bounded Radar orchestration.
- run_analysis.py: analysis worker entrypoint.
- preflight_radar.py: read-only operational admission and dependency checks.
- cadence_policy.py: cadence policy.
- check_hermes_rc2.py: installed-version, plugin symlink and runtime proof checks.
- systemd service/timer templates for quant-s5-analysis and quant-s6-radar.
- example owner-approved configuration and release manifest support.

The four shipped field units remain ABSENT on the host. Templates and scripts are not active schedulers.

### Deployment and maintenance

- local_install.py: local asset installation helper.
- local_upgrade.py: pinned native managed-asset upgrade/rollback helper.
- txn_lite.py and owner_local_issue.py: M2 evidence/issuance helpers in the Wave H QA evidence tree, not normal product runtime modules.

## 4. Original project goals — implementation status

| Original goal / requirement | Status | Evidence-based assessment |
|---|---|---|
| Personal, local, noncommercial decision support | IMPLEMENTED AS PRODUCT/GOVERNANCE SCOPE | Architecture and permission boundaries are explicit; production runtime remains unproven |
| Bounded Binance PUBLIC_MARKET acquisition | IMPLEMENTED / BOUNDED | Transport, budgets, source contracts and earlier genuine S3 Plan A evidence exist; Gate B formal field acceptance remains not run |
| BTC/ETH/SOL multi-timeframe market analysis | IMPLEMENTED IN CORE | Causal market context, B2, regime, setup, trigger and risk modules exist; not yet verified through post-M2 production runtime |
| Frozen B2 deterministic decision engine | IMPLEMENTED / FROZEN | Offline regression and replay lineage retained; no strategy promotion or profitability claim |
| Deterministic Card A and Feishu rendering/delivery path | CODE IMPLEMENTED; LIVE DELIVERY NOT PROVEN | Card renderer, sender and outbox exist; isolated plugin registration is not a live Feishu send |
| Human-origin Hermes interactive query | PLUGIN REGISTRATION PROVEN IN ISOLATED SMOKE; PRODUCTION NOT PROVEN | Five tools and two hooks registered in the temporary profile. M3 verified Gateway startup. In-process tool behavior and human Feishu interaction remain unverified. |
| Card B AI explanation / proactive analysis | PARTIAL / DISABLED | Analysis artifacts, queue and Hermes Runs client exist; F01–F06 remain blockers and proactive AI is disabled |
| Manual feedback and local trade journal | CODE IMPLEMENTED; LIVE WORKFLOW NOT PROVEN | Local append-only journal and CLI exist; production Feishu workflow is not accepted |
| PRIVATE_USER_DATA read-only account integration | CONTRACTS / SYNTHETIC ONLY; LOCKED | Account models, overlay, store and fixtures exist; no live private API key/client/use is enabled |
| TRADE API / automated order execution | INTENTIONALLY DISABLED | No current trade key/client/routes or execution authority; this is a preserved safety boundary, not a missing authorized feature |
| S9 multi-strategy runtime | CODE AND OFFLINE TESTS PRESENT; DEFAULT-OFF | Catalog, contracts, selection, runtime and journal exist; no production activation or strategy switching |
| Background Radar / scheduled recurrence | CODE AND TEMPLATES PRESENT; NOT ACTIVE | Field service/timer units are absent; Gate B/C and scheduler activation remain unauthorized |
| Quantitative research and validation | FRAMEWORK IMPLEMENTED; QUALIFICATION INCOMPLETE | Offline data, simulator, metrics, validation and Track A/B/C exist; F2-B single-use blind count was inconclusive and no strategy was promoted |
| Production RC3 installation | M2 CLOSED / INSTALLED STOPPED | Sol QA accepted the installed-stopped snapshot and Neon closed the same scope. M3 used a separate Owner grant. |
| Production Hermes startup and runtime | M3 OPTION A CLOSED / `RUNTIME_UNVERIFIED` | Separate Owner authorization and ratification reconciled the 02:39:02Z start. Sol accepted bounded startup. Neon closed `G-01` and `G-02`; `G-03` remains open and `G-04` remains binding. |
| Gate B field acceptance and Gate C recurrence | PLANNING ACCEPTED / EXECUTION UNAUTHORIZED | Seven Lean Gate B scenarios replace the 22-scenario C01-R1 planning suite. All 12 Gate C scenarios are deferred to optional Phase 2. |
| PWA/native application | DEFERRED | Feishu remains the only current client |

### Overall assessment

M2 closed within the installed-stopped scope. M3 closed as `CONTROLLER_ACCEPTED_M3_RC3_STARTED_OPTION_A_READY_FOR_GATE_B_PREP` after the Owner-authorized startup and Sol’s bounded QA. In-process runtime remains `RUNTIME_UNVERIFIED`. The [incident record](V100_UNEXPECTED_GATEWAY_STARTUP_DRIFT_20261201.md) preserves the original P0 observation and documents its reconciliation.

Verified in-process behavior and formal Lean Gate B field acceptance remain outstanding. All Gate C recurrence scenarios are deferred to optional Phase 2. Card B/proactive AI, private account access and S9 remain off the MVP path. F2-B is closed as single-use DEV evidence with `BLIND_INSUFFICIENT_POWER / INCONCLUSIVE`, `M_global=19`, `DSR increment=0`, `HOLDOUT_LOCKED` and `NO_CANDIDATE_PROMOTED`. The [Wave H reconciliation](V100_WAVEH_EXECUTION_RECONCILIATION_20261201.md) records the M2, M3 and F2-B closeouts and seals.

Do not describe the project as production-ready or complete solely because the RC3 packages are installed or the isolated plugin registration smoke test passed.

## 5. Personal MVP module disposition and optimization audit

The Owner approved `ARCH-DECISION-NEON-PERSONAL-MVP-CUT-20261201` for planning at `2026-12-01T04:39:42Z`. Sol independently accepted the planning baseline with `ACCEPTED_WITH_BOUNDED_SPEC_CORRECTIONS` in `QA-RECEIPT-SOL-PERSONAL-MVP-CUT-20261201` (`LB-F01`–`LB-F05`).

| Disposition | MVP scope |
|---|---|
| KEEP | `quant_transport`, `quant_core` (B2 and Radar V2), `quant_agent_bridge` (Card A, query, feedback, manual journal and split-role passthroughs), native Hermes `quant-s5` (`QUANT_S5_RUNTIME_PROBE` unarmed), manual `s6-radar` CLI |
| FREEZE off the MVP path | `S9`, Layer 2, Proactive AI/Card B, `quant_research`, background `quant-s6-radar` timers |
| RETIRE in the operational plan / RC4+ | `P2-H` custom harness, unbuilt A2-R ctypes correlator, `quant-s5-analysis.*` timer/stub |

Under `LB-F01`, all manifest-verified RC3 files, including `quant_research` and `run_analysis.py`, are preserved without code edits or physical removal. The inventory above describes the complete release and the table records its intended operational scope.

### Keep — boundaries that are not redundant

1. Keep quant_transport, quant_core, quant_agent_bridge and quant_research separate. Their dependency and trust boundaries are coherent.
2. Keep public transport unsigned and bounded; do not combine it with private account or trade clients.
3. Keep Core as the deterministic decision authority and the Agent Bridge as presentation/integration. Do not let model prose promote a market state.
4. Keep account snapshots, manual journal, Core decision journal, strategy journal, outbox and research stores separate while their trust, retention and write semantics differ.

### Simplify — high-value reductions

1. Product scope: finish the minimal loop around bounded public market data, frozen B2, deterministic Card A, human query and local journal before enabling S9, proactive AI or private account reads.
2. Harness scope: do not build a second agent loop. Reuse Hermes native runtime, sessions, tools and hooks. The custom C/seccomp/pivot_root branch is already sunset.
3. Research scope: keep Track A/B/C offline and preregistered. Do not add more strategy families or extra trial machinery while F2-B remains inconclusive and no promotion is justified.
4. Documentation: one active checkpoint, one Controller handoff, one documentation index and one technical authority per domain. Link immutable receipts instead of copying entire status into every role document.
5. Evidence flow: record `WORKER_DELIVERED`, `INDEPENDENT_QA_ACCEPTED`, `CONTROLLER_ACCEPTED` and `OWNER_AUTHORIZED` separately by task and scope.
6. Repository scope: designate the RC3 release bundle as the runtime source of truth. Treat v0.5/market-watch/sanitized and other worktrees as separate lineage unless a bounded merge is approved.
7. Test economy: do not aggregate historical test counts or rerun already sealed tests without a specific regression question. Prefer one release-level test matrix and targeted regressions.

### Audit before changing — possible duplication, not proven waste

- Decimal/schema/path validators recur across package boundaries. Some duplication is intentional to preserve independent trust boundaries; measure exact overlap before centralizing.
- local_install.py and local_upgrade.py both handle installation/managed assets but may serve different lifecycle states. Review their call graph and authority contracts before merging.
- S6 Radar, proactive analysis and S9 have overlapping context/publication/queue concepts. Keep disabled features isolated; only consolidate after runtime behavior is accepted.
- Multiple SQLite stores are not automatically redundant. Do not merge them merely to reduce file count.
- Historical worktrees and documentation snapshots consume attention, but should be archived/marked rather than deleted while evidence lineage remains relevant.

## 6. Remaining acceptance sequence

1. Review the Wave 1 specification for `LB-01`–`LB-07` against `LB-F01`–`LB-F05`.
2. Obtain a separate explicit Owner execution grant after Wave 1 specification QA. Gate B/C execution remains `UNAUTHORIZED`.
3. Track `G-03` reliability hardening under its own Owner-authorized task. Keep Gate C deferred to optional Phase 2 and the private-account, TRADE, S9, Proactive AI and Holdout boundaries in force.

No code changes are authorized by this inventory or audit.
