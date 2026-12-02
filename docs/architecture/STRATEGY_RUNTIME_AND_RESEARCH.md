# QUANT v1.0 — Strategy Runtime and Quantitative Research

This document describes strategy and research architecture. Current qualification and activation status is owned by PROJECT_STATE.md and RESEARCH_REGISTRY.md.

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

quant_research is a separate offline package. It provides:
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
