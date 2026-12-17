> ARCHIVED HISTORICAL DOCUMENT — Folded into docs/architecture/SYSTEM_OVERVIEW.md and docs/RESEARCH_REGISTRY.md on 2026-12-17. Not current instructions.

# QUANT v1.0 — Strategy Runtime and Quantitative Research

This document describes strategy and research architecture. Current qualification and activation status is owned by PROJECT_STATE.md and RESEARCH_REGISTRY.md.

## Research 2.2 and INFRA-2.0 handoff

The [Research 2.2 blueprint](../../../project/STRATEGY_RESEARCH_2_2_BLUEPRINT.md) governs prospective lifecycle discovery, exposed DEV and separate independent confirmation. The [Infra 2.0 contract](../../../architecture/INFRA20_CONTRACTS.md#72-strategypluginv2-additive-abi-wp-5-b15) retains the approved additive StrategyPluginV2 inference seam. Evolve the lifecycle interface only when a real candidate needs it; do not make the full ABI or gateway a research prerequisite. Research supplies candidate identity, pins, feature availability, decision and execution requirements and scoped evidence. Infrastructure owns candidate-specific parity and isolated shadow; neither can authorize promotion alone. Frozen B2 remains intact.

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

quant_research is offline on research/foundation and not installed with production main. It consumes the pinned four-package Base ABI. Current prospective research methods and work packages are defined in the Research 2.2 blueprint; the accepted R2.1 platform remains an offline reference. The package provides:
- point-in-time dataset and manifest handling;
- chronological partitions and causal feature construction;
- historical replay and simulator;
- fees, funding and adverse-fill cost models;
- discrete and continuous strategy contracts and evaluation;
- validation, metrics, reports and research-registry checks.

Research depends on Core contracts; Core does not depend on Research. Dataset acquisition, DEV/Holdout access, outcome materialization and new trials require separate authorization.

## 4. Research qualification rules

- Register the claim, relevant hypotheses, inputs, costs, partitions and comparisons before outcome-bearing work; use proportionate DEV exploration and freeze independent confirmation separately.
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
