# Research Registry Policy (v0.3.12)

> Compact startup status: [CURRENT_CONTEXT](project/CURRENT_CONTEXT.md). Detailed project status: [PROJECT_STATE](project/PROJECT_STATE.md). Current research eligibility is governed by this policy and the machine-readable registry. Current task ownership is in [ACTIVE_QUEUE](project/ACTIVE_QUEUE.md).

The registry governs research qualification and Runtime eligibility. It is not a project-status register, operational grant, execution protocol, or permission to access DEV/Holdout or trade.

## Research 2.2 boundary

The [Owner-ratified Research 2.2 blueprint (V1.1)](project/STRATEGY_RESEARCH_2_2_BLUEPRINT.md) governs prospective strategy research, not machine-readable eligibility. Preserve legacy `M_global=34` and consumed `M_2.0=1` (single-use `F5_B_96H` L2 verification, `L2_FAIL / NO_STRATEGY_CHANGE`). Exact failed and closed identities (`F5_B_96H`, H33/H34, R21 F1) remain closed; no silent retry or retune. Preserve 36 discrete and 12 continuous prior configurations plus the R2.1 WP4 continuation ledger (`seq 2–313`, `m_delta=0`, `M_2.0=1`). DEV `[2021-12-01, 2026-05-01)` UTC is exposed; L3 from `2026-05-01 UTC` remains sealed. No qualification or promotion follows from ratification or offline engineering packages. Runtime registry remains unchanged (`v0.3.12`, `OPPORTUNITY_ONLY`); live registry state was not reverified during document sync.

**Closed Research 2.1 WP4 disposition:** `QA-NEON-R21-WP4-DEV-20261213` closed R2.1 with `NO_NOMINATION / STOP` (`K=0`). A-ETH was inconclusive after funding-time collisions; BTC studies did not clear frozen economic hurdles. WP5 was deferred, L3 remains locked, and the L1 ledger added zero counted trials (`M_2.0=1`). Eligibility remains unchanged.

## Current research state

| Component | Role | Research status | Runtime eligibility | Reuse |
|---|---|---|---|---|
| legacy_price_direction_v022 | DIRECTION | REJECTED | BLOCKED | stopped |
| trend_pullback_opportunity | OPPORTUNITY | SUPPORTED_MOVEMENT | ANALYSIS_ONLY | movement research only |
| breakout_retest_opportunity | OPPORTUNITY | SUPPORTED_MOVEMENT | ANALYSIS_ONLY | movement research only |
| funding_crowding_direction | DIRECTION | INCONCLUSIVE | BLOCKED | stopped |
| xab4h_direction | DIRECTION | REJECTED | BLOCKED | stopped |
| range_boll20_2z_mean_reversion | DIAGNOSTIC | INCONCLUSIVE | ANALYSIS_ONLY | NOT_CANDIDATE |
| active_direction_engine | DIRECTION | REJECTED / NONE | BLOCKED | no qualified engine |

Registry schema is 1.0.0, registry version is v0.3.12, qualified Direction count is 0, maximum Runtime stage is OPPORTUNITY_ONLY, and Final Holdout is SEALED. The v0.3.12 Spot–Perpetual taker-flow component is INCONCLUSIVE/BLOCKED; H33 and H34 were falsified.

## F2-B single-use evidence disposition

F2-B has one completed DEV-only single-use blind-count event. Owner confirmation of OWNER-AUTH-F2B-SINGLE-USE-20261130T093922Z was recorded at 2026-12-01T03:29:55Z, and Neon issued CTRL-CLOSEOUT-NEON-F2B-20261201 at 03:30:00Z. The scope is closed as evidence-only.

- Sol QA disposition: ACCEPTED_SINGLE_USE_DEV_BLIND_COUNT_EVIDENCE_ONLY.
- Scientific interpretation: BLIND_INSUFFICIENT_POWER / INCONCLUSIVE.
- One DEV_ONLY invocation; zero retries.
- Zero forward outcome prices read; zero forward outcomes materialized.
- counts_toward_dsr=0; M_global=19 at that historical event; DSR increment=0. Current M_global=34.
- No candidate promoted; no additional invocation permitted; Holdout remains locked.

B03-ISSUE was binding/issuance-only and did not independently authorize the F2-B execution. The Owner confirmation and Neon closeout resolve the prior authority reconciliation question for this single event only. They do not grant a new trial, DSR increment, strategy promotion, or Holdout access.

## Machine-readable authority

configs/research_registry.json is the sole machine-readable source of research qualification for normal Runtime. Missing files, parse failures, unknown components, invalid schema, or missing evidence fail closed.

## Validation and use

~~~bash
quantctl research-registry validate
quantctl research-registry status
quantctl research-registry show trend_pullback_opportunity
~~~

The validator enforces unique IDs, exact fields, enum values, existing evidence, a sealed Holdout, non-actionability of rejected components, separation of movement and Direction claims, and VALIDATED_FORWARD for LIVE_ELIGIBLE.

Normal QuantService uses RUNTIME_GATED. A deterministic TP/BR detection is looked up before the rejected multifactor Direction and risk chain. Its output is an OpportunityEvidence, never a Signal; legacy_pattern_side remains non-actionable metadata. Existing legacy signals are rechecked by Execution before market refresh or risk calculation and are rejected with RESEARCH_REGISTRY_NOT_ACTIONABLE.

Historical research may opt into LEGACY_RESEARCH_V022 only with configs/frozen/v0.2.2.toml. There is no automatic fallback.

## Reopening governance

A stopped family has eligible_for_reuse=false. Reopening requires a new mechanism ID, a genuinely independent information source, and a written rationale. Changing thresholds, windows, baskets, or signs is not a new mechanism. INCONCLUSIVE never grants Runtime eligibility. Final Holdout access remains separately governed and cannot be opened by a Registry edit.

## Historical evidence

Historical Research 1.0/2.0 documents and prior task plans are archived at documentation commit `f5f79dfd984e88fb3035360c9da31e4480639e02`; consult only for specific evidence or provenance, never as active instructions. Historical Trial #31 remains a limited price-only L2_PASS, default-off with no automatic shadow or promotion. Trials #30, #32, #33 and #34 remain closed negative. Do not reopen failed identities. Evidence retention and count lineage are mandatory; archived planning is not a current eligibility claim.
