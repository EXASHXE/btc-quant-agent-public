# QUANT v1.0 — Strategy Runtime and Quantitative Research

This document describes strategy and research architecture. Current qualification and activation status is owned by PROJECT_STATE.md and RESEARCH_REGISTRY.md.

## Research 2.1 and INFRA-2.0 handoff

The [Research 2.1 blueprint](../project/STRATEGY_RESEARCH_2_1_BLUEPRINT.md) governs offline measurement, exposed DEV, sealed or prospective independent confirmation and operational qualification. The [Infra 2.0 contract](INFRA20_CONTRACTS.md#72-research-21-strategypluginv2-additive-abi-wp-5-b15) governs additive StrategyPluginV2. Research supplies exact candidate identity, pins, feature availability, scoped evidence and requirements. Infrastructure owns parity and isolated shadow; neither can authorize promotion alone. Frozen B2 remains intact.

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

quant_research is offline on research/foundation and not installed with production main. It consumes the pinned four-package Base ABI. Current research methods and work packages are defined only in the Research 2.1 blueprint. The package provides:
- point-in-time dataset and manifest handling;
- chronological partitions and causal feature construction;
- historical replay and simulator;
- fees, funding and adverse-fill cost models;
- discrete and continuous strategy contracts and evaluation;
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

## Historical designs

Historical Research 1.0/2.0 documents and prior task plans are archived at documentation commit `f5f79dfd984e88fb3035360c9da31e4480639e02`; consult only for specific evidence or provenance, never as active instructions.
