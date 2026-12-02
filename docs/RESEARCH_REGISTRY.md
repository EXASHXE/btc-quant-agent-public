# Research Registry Policy (v0.3.12)

> Current project status: [PROJECT_STATE](project/PROJECT_STATE.md). Current research eligibility is governed by this registry policy and the machine-readable registry. Current task ownership is in [ACTIVE_QUEUE](project/ACTIVE_QUEUE.md).

The registry governs research qualification and Runtime eligibility. It is not a project-status register, operational grant, execution protocol, or permission to access DEV/Holdout or trade.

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
- counts_toward_dsr=0; M_global=19; DSR increment=0.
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

## Historical research record

### 2026-10-22 — R8-8 loss diagnosis and Argon engineering

R8-7 is a negative fixed-8h X-only modeled reference: 545 events, ex-funding PnL -11,802.83 USDT and PF 0.719. R8-8 reconciled only the existing ledger and selected forced-liquidation flow exhaustion for future source-feasibility work; no new outcomes were read. R8-A/B/C/D completed synthetic engineering (48/82/76/43 tests respectively), but remained unmerged and provided no Alpha evidence. Funding-inclusive R8-7 net and R8-D real joint-feature coverage remain unknown. The metadata-only source-feasibility task was PREPARED_NOT_DISPATCHED; its historical prompt is not current execution authority.

H33 and H34 were falsified. Historical synthetic results, test counts, and source-feasibility proposals must not be treated as new trials, empirical outcomes, promotion evidence, or permission to access Holdout.

## Wave II shadow design boundary (2026-12-02)

The three G0 shadow strategies are engineering SHADOW_ONLY observations, not additions to this registry's qualified Direction count or LIVE_ELIGIBLE identities. B2 remains the sole eligible deterministic baseline in the Wave II runtime. G4 design PKG-G4-CERTIFIED-OI-PREREG-DESIGN-20261202 is WORKER_DELIVERED / independent QA pending; its proposed 104-week, six-test protocol and OI provenance spec create zero trials. Before any future empirical enrollment, require an approved immutable protocol, causal tape, exact strategy identities and ledger reservation; account for actual cumulative trials. No current registry version change, no new result, M_global=19, DSR increment=0, F2-B closed, HOLDOUT=LOCKED. See [PROJECT_STATE](project/PROJECT_STATE.md).

## v1.3 research planning overlay (no registry mutation)

Joint architecture review QA-RECEIPT-NEON-PROPOSAL-G4R-V2-20261202 preserves existing G4 Study 1 (three intraday shadow arms vs Frozen B2) as design-only until approved enrollment. Separate Study 2 for multi-horizon discovery requires a distinct immutable manifest, independent partitions, at least 120h purge/embargo and execution delay, compatible risk/cost and horizon comparisons, and explicit trial accounting. No outcome-selected expansion of the existing cohort.

Track 1 ENGINEERING_QUALIFIED / UNVALIDATED is not a research promotion. Track 3 R2 f0561a5 delivers a BAR_MODELED_REPLAY research tool (Worker-reported 123 tests; independent QA pending), not observed-cost qualification. SCI-01 is authorized for mechanism audit and experiment proposals only, without accessing real research data or running backtests. Keep F2-B closed, M_global=19, DSR increment=0, HOLDOUT=LOCKED. No machine-readable registry change or new empirical trial is authorized.
