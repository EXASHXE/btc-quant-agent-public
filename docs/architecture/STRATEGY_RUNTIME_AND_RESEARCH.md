# QUANT v1.0 — Strategy Runtime and Quantitative Research

This document describes strategy and research architecture. Current qualification and activation status is owned by PROJECT_STATE.md and RESEARCH_REGISTRY.md.

## Research 2.0 and INFRA-2.0 handoff

The [locked Research 2.0 blueprint](../project/STRATEGY_RESEARCH_2_0_BLUEPRINT.md) governs offline measurement, L1/L2, sealed L3 and L4 shadow; the [Infra 2.0 contract](INFRA20_CONTRACTS.md#72-research-20-strategypluginv2-additive-abi-wp-5-b15) governs the additive `StrategyPluginV2` interface. The existing Frozen B2 production path stays intact. Research supplies candidate identity, code/data pins, feature-availability requirements and scoped evidence; Infrastructure owns causal online parity, runtime interface and shadow plumbing. Feature parity and shadow evidence do not by themselves change the registry or authorize deployment. Older design sections below are historical where superseded by these contracts.

## 1. Strategy runtime

quant_core contains:
- frozen B2 adapter and deterministic strategy_v1;
- compile-time allowlisted strategy catalog;
- immutable strategy runtime contracts;
- strict strategy configuration parsing and approval binding;
- cycle-boundary selection/reload;
- drain, switch, rollback and shadow-isolation lifecycle;
- separate append-only StrategyJournalV2.

The runtime is configuration-driven within a precompiled allowlist; it is not arbitrary dynamic code loading. A configuration change can select only an already registered strategy identity and must satisfy approval binding and cycle-boundary rules. The runtime lifecycle is designed to drain the active cycle before switching and to preserve a rollback path.

This is an implemented runtime capability, not proof that production switching is active or authorized. The current S9 disposition is in PROJECT_STATE.md. Do not change production configuration or activate S9 without an exact Owner-authorized task.

## 2. Frozen B2 baseline

B2 is the preserved deterministic decision baseline. It uses causal market data and deterministic contracts for market status, episode transitions, setup/trigger, risk geometry and action-time repricing.

B2 is not a profitability guarantee. Model explanations, Radar enrichment and research metrics cannot silently change B2 market state or promote an opportunity into an executable strategy.

## 3. Research package

quant_research is a separate offline package on research/foundation, not shipped or installed with production main. It consumes the pinned four-package Base ABI. The Owner-finalized [Research 2.0 charter](../project/STRATEGY_RESEARCH_2_0_CHARTER.md) (`CHARTER-QUANT-RESEARCH-2.0-FINAL`) governs the slimmed Research 2.0 workflow (`archive/research-1.0-v1.5-final` preserves 1.0 read-only), with historical sections below retained as evidence. It provides:
- point-in-time dataset and manifest handling;
- chronological partitions and causal feature construction;
- historical replay and simulator;
- fees, funding and adverse-fill cost models;
- Track A/B/C strategy contracts and evaluation;
- validation, metrics, reports and research-registry checks.

Research depends on Core contracts; Core does not depend on Research. Dataset acquisition, DEV/Holdout access, outcome materialization and new trials require separate authorization.

## 4. Research qualification rules

- Preregister hypotheses, features, windows, costs, partitions and evaluation before a trial.
- Preserve point-in-time ordering, purge/embargo, causal closed-bar features, fees, funding, spread, slippage, adverse fills and censoring.
- Power planning is not superiority evidence.
- INCONCLUSIVE does not grant Runtime eligibility.
- A threshold/window/basket/sign change is not a new independent mechanism.
- A stopped family requires a genuinely new mechanism, independent information source and written rationale before reconsideration.
- Final Holdout remains separately governed and sealed.

The machine-readable research qualification authority is configs/research_registry.json in the runtime source, with policy documented in docs/RESEARCH_REGISTRY.md.

## 5. Strategy and research non-goals

- No strategy is promoted by module presence, synthetic tests, descriptive metrics, or model opinion.
- No automatic research trial is created by a code change or new strategy configuration.
- No research package call may bypass the research registry or Holdout boundary.
- No S9, proactive AI, private-account, or trade capability is enabled by this architecture document.

Refer to PROJECT_STATE.md and RESEARCH_REGISTRY.md for current accepted results and permission states.

## 6. Roadmap V2.1 strategy and research extensions

II-B1 offline delivered hard admission plus soft OpportunityAssessmentV1 ranking with rejected samples retained, portfolio-aware Fixed-R and protective-order Guardian. II-A prospective scorecard and B2 reconciliation preserve distinct hypothetical and actual trade facts. B2 offline accepted; G1 individual history route success is recorded, aggregate verdict and actual linked workflow remain unverified.

Neon WEB accepted the II-C strategy core offline at `dccb047`. It delivers static FactorRegistryV1, confirmed-close 1D/4H RegimeRouter, hysteresis and NO_ELIGIBLE_STRATEGY abstention, frozen B2 reference, shadow-only Sweep+Reclaim and Squeeze+OI with causal prospective observations and B2-only rollback. Squeeze+OI abstains on the current uncertified Radar OI feed. Certified OI history was tested offline only. No shadow net-return claim or automatic promotion. The Owner deferred macro/sentiment IntelligenceEventV1, intelligence reports and WS Sentinel. HOLDOUT remains LOCKED, F2-B remains closed, and S9 remains DEFAULT_OFF.

## 7. Multi-regime suite, G0 observability and G4 design

The accepted regime suite 4d48c8b adds Trend Pullback to Sweep+Reclaim and Squeeze+OI. The static 1D/4H matrix selects trend continuation on aligned trend, sweep/reclaim on defined ranges and squeeze on confirmed compression; conflicting or incomplete evidence abstains. Two distinct finalized closes and provisional conflict blocking enforce causal routing. These three are SHADOW_ONLY, not qualified Alpha. The consolidated G0 candidate adds cycle lineage and exact symbol/tick/publication matched comparisons with frozen B2; historical per-outcome finality/availability may remain unavailable.

G4 design delivered under PKG-G4-CERTIFIED-OI-PREREG-DESIGN-20261202 proposes CertifiedOiSeriesV1 using existing rolling receipts, zero extra planned GETs and a minimum 5m visibility lag. Independently verify units, timestamp meaning, availability, causal tape and adapter semantics before implementing. The proposed preregistration fixes a 104-week cohort, six one-sided tests across three strata, a study-scoped trend identity, shared costs, exact-key matching, censoring, Holm, DSR, power and stress. It is not approved preregistration or an empirical result. Controller design QA and Owner decisions precede implementation, source canary, trial enrollment or outcome access. F2-B remains closed; M_global=19, DSR increment=0, Holdout locked, S9 default-off, TRADE disabled.

## v1.3 Router V2 and multi-horizon research overlay

The joint roadmap accepted four state dimensions and a bounded sparse admission rule set (maximum 12; Track 1 reports three). Direction, structure, volatility and liquidity are not interchangeable exclusive labels. Liquidity uses existing Plan A spread/depth/bookTicker proxies, not assumed order-flow or liquidation truth. Unknown/abnormal liquidity abstains. Keep V1 unchanged for paired comparison and rollback. Setup state versus trigger state is a research question; no outcome-based relabeling.

Track 1 dc19a9f3 is accepted offline: 64/96/168/64/64 bars across 1D/4H/1H/15m/5m, exact B2 32-bar slice, three horizon lanes (4-12h, 24-48h, 72-120h), five-symbol compatibility, ENGINEERING_QUALIFIED / UNVALIDATED candidate metadata. The hourly limit adds one nominal weight per symbol (39/57 and 63/93 GET/weight). B2 frozen paths and historical card parity retained; changed admission dependency fingerprint requires pin reconciliation. No new strategy eligibility or real-time validation follows from this acceptance.

Compare V1 vs V2, simple Donchian+ATR vs B2, routed vs unrouted qualifying candidates, price-only vs certified OI, and common-horizon/common-exit attribution under separately approved research designs. Distinguish verified abstention, missing evidence, suppression and economic rejection. Do not equate OI growth with directional positioning or liquidation. Track 3 R2 bar-modeled replay is not observed-depth/trade-sequence economic qualification; full tape, funding, chronological partition/purge, Holm/DSR and independent QA remain necessary. Keep accepted intraday Study 1 distinct from multi-horizon Study 2 (at least 120h purge/embargo plus applicable execution delay). SCI-01 is report-only, no data or trials. G4 canary and scheduled shadow capture remain gated.

## Integrated v1.3 and EXP-0 design boundary

Wave 2 offline integration accepted e447fa74 with B2 exact 32-bar control view. EXP-0 (Worker delivered; Neon QA pending) proposes authoritative partition/manifest binding, common-entry/exit equivalence, outcome-free funnel and separate blinded execution tally, eight slots and 15 Holm tests, and separate 104-week Study 2. These are proposed design choices, not locked or authorized trials. Study 1 is preserved. Live B2 NO_SETUP counts cannot establish V2 firing, abstention reasons or economic efficacy. No claims of causal execution costs from bar-modeled replay.

## EXP-0 engineering and strategy onboarding

EXP-0 isolated implementation signs admission and full replay provenance, binds VerifiedTape and versioned exit contracts, and separates causal funnel from blinded tally. afbf62d9 integrates these bytes with ARCH; qualification HOLD. EXP0A adds a synthetic 4H grid and causal adapter; exact 365-day/three-symbol denominator 6570, no fabricated B2/Sweep predicates, missing liquidity/OI stays unknown. Stage 2A bar-modeled evidence is not observed-cost qualification. v1.4 onboarding static validation reuses catalog/spec/factor/window/horizon/exit/risk contracts; no runtime consumer or new eligible entry. Both new adapters await independent QA and separate integration authority. Preserve Study 1, Study 2 design gates, and trial ledger.

## SCI-02 Round 1 scientific evolution

A synthetic adapter at base 016582e must preserve signed tape provenance, receipt bounds, exact scheduled denominator, and UNKNOWN historical liquidity/OI. Disaggregate 1D/4H ER and confirmation lag, pre-veto geometry without changing ER 0.55, pure-range Sweep versus opposing-trend reclaim, LOW volatility versus compression. Separate missing data, rejection, valid NO_SETUP, candidate, duplicate and unsupported evaluator. B report-only must lock a proposed falsifiable decision matrix and distinguish DEV feasibility from prospective confirmation. C synthetic common-entry/exit wrappers retain native 96h Donchian identity and controlled 48h/120h comparisons, exact stop/target/trailing/funding and paired-entry/occupancy semantics. Portfolio diagnostics use synchronized daily panels; no claim of observed-cost efficacy. Preserve Study 1, EXP-3 identity and separate admission authority. No new production strategy or parameter selection.

## v1.4 three-wave strategy-line bridge

The detailed task plan is [V14_THREE_WAVE_STRATEGY_EXECUTION_PLAN_20261203](../archive/legacy/project/V14_THREE_WAVE_STRATEGY_EXECUTION_PLAN_20261203.md). This is a proposed engineering/research sequence, not a production strategy change.

### W1 research bridge and ledger

- W1-A joins the accepted SCI-02A funnel/router and SCI-02C exit/portfolio branches as an isolated base, then closes A1 multi-horizon 4H/1H/15m with as-of and RH-1/2/3 diagnostics; A2 signed `EXP0_DEV_STAGE2A_V1` with independent trust key/grace policy; A3 `PURE_RANGE` / `DRIFTING_RANGE`; and A5 `SignedExp1Replay` with a separate signature domain and validator.
- W1-A acceptance requires all 156 legacy tests plus new negative/boundary tests. Current merge base `a46c82cc` proves two-parent ancestry and no overlapping parent path changes, not completion of the bridge scope or QA.
- W1-B provides global trial-ledger V2 with duplicate prevention and atomic reservation at `M_global=19`, plus an append-only SCI-02B R2 addendum. Keep the global trial ledger distinct from the machine-readable Runtime qualification registry.
- W1-A implementation A3 and W1-B preregistered A3 must be semantically identical. Preserve `567aa5d1` and bind the native 96h and controlled 120h EXP-1 envelopes in R2.

### W2 feasibility and W3 empirical gate

- W2-A combines R1/R2 into a public-DEV, outcome-blind feasibility audit using signed `EXP0_DEV_STAGE2A_V1`; it measures causal multi-horizon funnel coverage, censoring, arrival rate, observed holding time and cross-symbol DEFF without reading return prices or consuming trial slots. Holdout remains physically isolated.
- If and only if predeclared swing-starvation criteria are met, one pre-outcome RH-1 structural switch and one R1/R2 rerun may be considered. Continued insufficiency is `INCONCLUSIVE`, not a negative strategy result and not a reason to open outcomes.
- W3-A is a separate Gate R3 EXP-1 Stage 2A enrollment. It requires explicit Owner authorization and atomic `S2-EXP1-S01..S03` reservation (+3, `M_global=22`). Compare the two signed envelopes with `BAR_MODELED_REPLAY`, 1x/1.5x/2x, all-taker, +5m delay, portfolio panels and LOSO attribution.
- The maximum positive strategy disposition is `SHADOW_ONLY`; no result auto-promotes a strategy, activates S9, opens Holdout or enables trading. The fourth branch in the supplied four-branch decision matrix must be named in the sealed contract before Gate R3.

### Operations and release separation

W1-C clears Guardian P0 and CLIENT-01 review. W2-B prepares the offline A+B+C operations candidate only after those reviews and Owner integration authorization. W3-B performs final integration and the full native WSL dual-mode regression/manifest gate. If research misses the 2026-12-10 UTC cutoff, the strategy decision defaults to `NO_STRATEGY_CHANGE`; unfinished research continues offline and does not block an independently qualified operations release. This does not imply G3 readiness or waive final Owner release authorization.

Frozen B2 remains the control and rollback reference. Preserve Study 1, F2-B closure, `M_global=19` until authorized Gate R3 reservation, DSR increment `0`, `HOLDOUT=LOCKED`, `S9=DEFAULT_OFF`, and `TRADE=DISABLED`.

## W1.5 DEV projector and admission remediation

W1-A/B merge c147e39 and projector 0afbf60 implement signed DEV/WF projection with separate receipt timing, scope and archive role. First real blind Stage 0 rejected funding offsets +1..16 ms before admission. W1.5B 2772cbe accepts DEV-only funding nominal-slot offset 0..60000 ms inclusive with verbatim event and availability timestamps, exact coverage conservation and strict exclusive end; bars/OI and synthetic funding remain exact-grid. No real-data success inferred from 261 synthetic tests; independent QA and fresh blind grant required. R1/R2 not run. R2 decision matrix complete; ledger separates reservation capacity and access-counted trials.

## SCI-03 research workshop extension

See [SCI-03 Swarm execution contract](../archive/legacy/architecture/SCI03_SWARM_EXECUTION_CONTRACT.md) for report-only Phase A and optional separately authorized Phase B. No mutation of frozen Study 2 or production B2; no new empirical eligibility from workshop consensus. ML/DL candidates use causal features and independent validation; deployment dependencies require separate review. See [master plan](../archive/legacy/project/V14_MASTER_FINAL_PLAN_20261203.md) for release sequencing.

## v1.4 deployed exit architecture and v1.5 foundation

Installed e0ed3b05 preserves Frozen B2: structural stop, 1.25/1.85/2.60 geometric R and 50/30/20 exits, first obstacle minimum 0.85 net R and TP1 minimum 0.80 net R. Targets beyond first confirmed obstacle are UNESTABLISHED, not shortened. Six-hour planning/cost horizon is not a live timed-exit executor. Multi-horizon candidate layer 4-12h, 24-48h, 72-120h uses structural/factor invalidation and 1.5/2.5R defaults (or midpoint and factor target). Offline EXIT_CONTRACT_V1 uses common 4h Wilder ATR14 x2 initial stop for Study 2, 50/30/20 residual, breakeven and ATR trail after TP1: intraday 12h 1.2/2.2R trail 15m x1.8; pure range same 24h; short 48h 1.5/2.8R trail 1h x2; medium 120h 1.5/3R trail 4h x2.25; Donchian 96h 2/3.5R trail 4h x2.5. These are offline research mechanisms, not active B2 exit rules. TRADE disabled; no autonomous trailing or timed close inferred.

v1.5 Track A d7c84dc adds synthetic research foundation including exit_attribution.py first-rejection and standardized forward-horizon/episode scorecard helpers; not yet production scorecard wiring. Track B 26ad71b adds pure V3-Core 64-bar warmup, explicit insufficient 1D cache 45<64, mutually exclusive A-F, shock cooldown and provisional non-veto liquidity telemetry; no production V2 change. Track C scoring planned against immutable RegimeSnapshotV3. Independent QA pending. Structure-adaptive exit comparison remains proposed; see roadmap sections 13-14.

## v1.5 current engineering and scientific boundary (2026-12-05)

A d7c84dc, V3-Core R3 8cc3ffa, ScoreV2 R2 fb46771, Lane 2 081d92d and Lane 3 R2 204e7ac accepted offline. V3 uses 64 finalized bars; cache expansion and passive shadow telemetry accepted, not deployed. M-03 contract frozen; scoring is rank-only, never sizing/eligibility. Frozen B2 still sole production reference. SCI-EXIT-02 four-arm matched-entry harness is offline-accepted, separate faithful vs forced-entry cohorts. New H1 S01 L2 FAIL (313 WF complete fills, -0.065854R mean, marked DD 41.561R); S02 L1 INCONCLUSIVE (1 exact-cut pair vs 60). S01 enrolled once; M_global=20, cumulative DSR_INCREMENT=+1. H4 conditional Donchian ranker not eligible. Original v1.4 R2 remains closed. H2 mechanisms, new comparator design and exit outcomes require predeclared contracts and applicable Owner authorization; no Holdout or registry promotion. Current integration and next actions: PROJECT_STATE section 26 / ACTIVE_QUEUE section 12.

## Current v1.5.1 runtime and Wave B science boundary (2026-12-06)

V3/ScoreV2 integrated and installed, 1D cache retention 64; H3 observer is wired through horizon_advisory but default-off. Separate passive observation and actual economic qualification. B2 seven frozen paths still byte-identical vs 787e07e, no production strategy promotion. Distinguish 6h B2 planning/holding cap from horizon research lane, and gross geometric R from cost-stressed net R computed on the authoritative reference basis. CLIENT-05 must not mix entry bases or clip contradictory ratios; render unavailable when basis cannot be established.

Wave B 295eb29 implements signed Frozen B2 verdict/filter receipts, strict complete-in-window or explicit boundary mark-to-market, strategy identity, risk and net PnL consistency, A/B comparator restriction, realized daily net R vs unweighted symbol-time occupancy, optional episode matching and finite-sample bootstrap correction. Worker sealed blind feasibility reports common faithful SCI-EXIT-02 four-arm cohort zero and H2-A higher event availability than H2-B. Pending independent QA; no outcome-bearing result or runtime grant. See registry and current queue. S01 negative result remains closed; M_global=20, H4 deferred.
