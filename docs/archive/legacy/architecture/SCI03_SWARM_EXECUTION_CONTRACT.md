> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

# QUANT v1.4 — SCI-03 Scientific Research Swarm Execution Contract

**Package ID:** PKG-V14-SCI03-QUANT-STRATEGY-ML-RESEARCH-SWARM-20261203
**Plan:** [Final Master Blueprint](../project/V14_MASTER_FINAL_PLAN_20261203.md)
**Source:** PLAN-SOL-NEON-SCI03-SWARM-20261203 and Neon CONCUR_WITH_PRAGMATIC_REFINEMENTS.
**Status:** READY_FOR_CONTRACT_SEAL / PROPOSED / NO_AUTO_DISPATCH. This repository document is a planning contract, not a sealed execution prompt or Owner grant.
**Phase A:** R5 Light / read-only repository / report-only / zero empirical trial burn.
**Phase B:** optional, separately authorized empirical validation of 1-3 shortlisted hypotheses.

## 1. Objective and timing

Before final general-release integration, conduct an evidence-based review of the scientific validity, economic mechanisms, robustness and potential net profitability of all current strategies. Begin read-only code and literature review while other lanes run. Incorporate accepted Wave 2 R2 and any Gate R3 result, or the SCI-02 stopping decision, in the final report. Completion of the accepted scientific decision is mandatory; a profitable new strategy and Phase B completion are not. Never delay the independent emergency operations release.

## 2. Swarm organization and routing

| Role | Research brief | Requested route |
|---|---|---|
| Coordinator | Own shared questions, debate, synthesis, ranked shortlist and dispositions | Strongest available Gemini Neon High/XHigh |
| W1 Strategy mechanisms | B2, Donchian, Swing Short/Medium, Trend Pullback, Sweep Reclaim, Squeeze/Compression; falsifiable economics, threshold rigidity, minimal refinements | Neon High |
| W2 Factors / microstructure | Price, volume, volatility, funding, OI, basis, liquidity, crowding, redundancy, data coverage | Neon High |
| W3 Regime | Router V2 vs HMM, Markov switching, change points, RH1/RH2 and switching lag | Neon High |
| W4 ML | Regularized linear/logistic models, continuous scoring, shallow GBDT, meta-labeling, ranking/filtering; sizing modulation research only | Neon High |
| W5 DL | TCN, LSTM, Transformers, effective sample size, nonstationarity, compute, 3 symbols and hypothetical future 15-30; RL deferred absent compelling case | Neon High |
| W6 Execution / portfolio | Common Entry/Exit, all-taker and +5m delay, holds, dependency, Fixed-R, diversification | Neon High |
| V1 Statistical verifier | Falsification, n_eff/DEFF, leakage, multiple testing, DSR/trial accounting, out-of-sample decay | Neon High/XHigh |
| V2 Engineering verifier | Data availability, missing historical L2/uncertified OI, four-package architecture, reproducibility and maintenance | Neon High |

Default 9 roles; quota-constrained 7-role team merges W1+W6 and W4+W5; retain both verifier duties and all questions. Internal reviewers are not opposite-family QA. Sol WEB is final independent reviewer. Coordinator verifies actual /swarm capability and model availability, records requested vs reported executed identity, and batches roles if necessary. No quota/availability assertion by this plan.

## 3. Shared research questions

1. Which current strategies have plausible, falsifiable market mechanisms?
2. Which thresholds are redundant, unstable, restrictive or poorly scaled across assets?
3. Can minimal structural changes improve net rather than gross expectancy?
4. Can continuous factor scores improve ranking relative to Boolean filters?
5. Can meta-labeling improve existing strategy candidates without replacing their mechanism?
6. Can probabilistic regime classification improve strategy selection?
7. Which factors add independent predictive information?
8. Are ML/DL models justified by available effective sample sizes?
9. Do effects survive costs, entry delay, cross-symbol and regime tests?
10. Which improvements are suitable for this release versus separately registered future studies?

## 4. Input allowlist and data boundary

Pinned research source: worktree v14-sci02-r2-ready-20261203 at 2772cbe04972249c84b2a6d677607cb8023da81c. Read-only source inventory (verify each actual path; report missing names rather than inventing content):

- packages/quant_core/src/quant_core/{strategy_v1.py,strategy_b2_adapter.py,factor_registry.py,regime_router.py,regime_router_v2.py,shadow_strategies.py,multi_horizon_strategies.py,opportunity_triage.py,portfolio_risk.py,market_context/}
- packages/quant_research/src/quant_research/{exp0_admission.py,exp0_causal_adapter.py,funnel_auditor.py,exit_contract.py,simple_baseline.py,multi_horizon_replay.py,attribution_diagnostics.py,registry.py,metrics.py,validation.py}
- Private evidence identifiers: PKG-V14-SCI02B-MECHANISM-STUDY2-LOCK-20261203 (original plus Addendum R2), PKG-V13-SCI01-ALPHA-RESEARCH-20261202, PKG-G4-CERTIFIED-OI-PREREG-DESIGN-20261202, PKG-V14-GATE-R1R2-BLINDED-DEV-AUDIT-R2-20261203 (accepted reports only), and accepted Gate R3 report if executed.
- [Research registry](../../../RESEARCH_REGISTRY.md), [strategy runtime and research](../../../architecture/STRATEGY_RUNTIME_AND_RESEARCH.md), task-specific public literature and bounded synthetic fixtures.

Resolve host-specific paths in the private task prompt, not in public-safe canonical docs. Phase A uses reports and code, not raw protected DEV or holdout stores. No empirical replay, parameter sweeps, grid search, outcome computation or ML training on protected data. No credentials, private accounts, live trade calls, registry mutation, config edits, frozen source changes or repository writes. Evidence-only output under the private package evidence directory. Research hypotheses do not consume trials; any empirical adaptation/search is accounted for before access according to Registry V2. Treat already observed DEV/WF results as exploratory evidence, not independent confirmation.

## 5. Scientific method and ML priority ladder

Reuse SCI-02 causal funnel, signed VerifiedTape, multi-horizon replay, Common Entry/Exit, portfolio attribution and Registry V2. Study 2 rules remain frozen; new outcome-informed proposals require distinct study identities. Investigate factor families (trend, momentum, volatility, market structure, volume/taker behavior, derivatives, cross-symbol and microstructure); document causal availability, economic direction, redundancy and observed vs proxy data. Local sensitivity, ablation, simple baselines, purged walk-forward/nested evaluation, synchronized block bootstrap, LOSO and cost/delay stress are proposed validation methods, not Phase A empirical runs.

1. Regularized linear/logistic models, interpretable continuous scoring.
2. Shallow LightGBM/XGBoost and meta-labeling; shadow ranking first, no change to risk policy.
3. HMM/Markov switching/change-point regime modeling, causal filtered probabilities rather than smoothed future-dependent states.
4. Conditional DL (TCN/LSTM/Transformer), only if sample/data feasibility warrants. RL deferred.

Keep quant_core stdlib runtime and four-package direction. Offline training and portable deterministic model artifacts (e.g. JSON linear weights or validated tree representations) are candidates, not a promise that arbitrary DL can be reduced to JSON weights. Do not add heavy runtime ML dependencies without a separately reviewed need.

Require net expectancy, turnover/friction, robust intervals and dependence-aware power; distinguish n_eff_fills from n_eff_days and planning DEFF from measured dependence. R1/R2 counts are not returns. If existing evidence shows an effect vanishes at prespecified 1x/1.5x/2x cost or +5m entry delay, reject that claim; untested stresses are RESEARCH_REQUIRED, not an invented failure or pass. BAR_MODELED_REPLAY is not observed L2. No independent profitability claim from expert consensus.

## 6. Three-round debate protocol

Round 1: W1-W6 produce independent structured mechanism analyses and hypotheses covering all ten questions, simple baselines first. Round 2: V1/V2 challenge each material claim; workers respond to counterarguments; record unresolved disagreements and evidence gaps, not forced consensus. Round 3: Coordinator reconciles accepted SCI-02 evidence or its stopping decision and ranks 3-5 candidate hypotheses. Use native /swarm shared discussion/verification capabilities when available; preserve attributable summaries of challenges and resolutions in report. Lightweight literature/source work may begin before R2 QA; no heavy local resource acquisition or new protected data access.

## 7. Mandatory report structure (12 sections)

1. Current strategy and factor inventory with source pins.
2. Mechanism critique with literature and falsification.
3. Parameter and structural refinement proposals.
4. Factor research roadmap.
5. ML/DL feasibility and model ladder.
6. Cross-worker disagreements and challenge resolutions.
7. Ranked shortlist of 3-5 high-value research hypotheses.
8. Data requirements and effective sample-power estimates.
9. Bounded empirical protocol and trial-accounting impact.
10. RELEASE_READY / RESEARCH_REQUIRED / DEFERRED verdicts.
11. V1/V2 findings and unresolved uncertainty.
12. Proposed v1.4 and v1.5 research roadmap.

Each shortlisted hypothesis has exactly the required substantive fields: baseline, mechanism, measurable_hypothesis, primary_endpoint, cost_model, split_design, search_budget, acceptance_criterion, stopping_rule. Include evidence references and candidate version/identity as metadata. These are preregistration proposals, not enrolled experiments.

## 8. Evidence, acceptance and QA

Private evidence package files: SCI03_SWARM_SCIENTIFIC_REPORT.md, SHORTLIST_PREREG_PROPOSALS.json, HANDOFF.md, SHA256SUMS. Directory 0700 and files 0600. Manifest covers report, shortlist and handoff; do not self-hash the manifest. Record source and task-contract pins, worker identities, scopes, actual resource use, literature references, disagreements, and zero Phase A empirical access/registry changes as applicable. Do not fabricate telemetry, independent verification or empirical results. Preserve immutable inputs.

Sol WEB independent scientific QA verifies completeness, statistical power, accounting, separation of exploratory vs independent evidence, frozen Study 2, ML/DL feasibility and disposition logic. V1/V2 do not substitute. RELEASE_READY refers only to already independently qualified changes/correctness fixes; research proposals and exploratory improvements remain RESEARCH_REQUIRED until separately qualified. DEFERRED includes unavailable data or excessive complexity. Report material blockers and limitations; no extra ceremony.

## 9. Phase B and release integration

Owner may separately authorize 1-3 high-value hypotheses with exact experiment identities, search budget and Registry V2 reservation/access accounting. Freeze prospective endpoints and validation protocol before outcomes; preserve Holdout and B2. Phase B is optional, not a requirement for general release. At cutoff or insufficient evidence, keep NO_STRATEGY_CHANGE and carry research proposals forward to v1.5. Phase A report and independent QA remain required before final integration; do not convert missing experiments to PASS. No automatic dispatch, empirical enrollment, activation or promotion.

## Post-Phase-A continuation

Phase A closed CONCUR_WITH_AMENDMENTS; no release-ready hypothesis. Use PRODUCT_ROADMAP sections 13-14 for v1.5 H1-H4 and Track A/B/C. A1 and A2 foundation and V3-Core Worker deliveries await independent QA. H1 reduced two-arm preregistration after accepted A1; outcome access separately authorized. SCI-EXIT diagnostic and proposed comparison complement existing hypotheses rather than reopen the closed R2. No new trial authority.
