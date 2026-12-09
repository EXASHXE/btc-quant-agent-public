# QUANT — Active Queue

**As of:** 2026-12-09 (UTC+08), 21:00 scheduled reconciliation. This is the sole live task queue. An entry is not execution authorization.

## P0 — Production UI follow-through and AI advisory

| Lane | Current state | Next valid action |
|---|---|---|
| V6.11 production follow-through | Deterministic UI OWNER_ACCEPTED_LIVE; frozen UI e7df491; pre-integration production UI pin c84ca11. | Observe normal delivery and retain exact compatibility-delta QA scope; no visual redesign. |
| RADAR-PERF-01 | 07fdf0f LIVE_ROLLOUT_COMPLETE / LIVE_CANARY_PASS after Neon ACCEPTED_OFFLINE and Owner authorization. 09:45 full plan PUBLISHED 5/5; exact checkpoint hit; post-scan cross-process hit and DB SHA parity verified. | Observe recurring cadence, journal_prepare_ms, checkpoint mode, memory and service result. Keep rollback backup. No additional tuning absent measured regression. |
| Hermes Olympus closeout | G-H3 cutover and G-H4 live Feishu accepted in scoped Neon QA. Post-start manifest ACTIVE_POST_CUTOVER and 47/47 package checksums verified. | Closed within this scope; observe service health and track G-H5 separately. |
| AI Advisory V3 B02 / OPS-01 | Stage 3 live qualification not established. B01 automatic wiring is offline-accepted and default-off. | Plan separately authorized isolated provider/model, output quality, runtime isolation, same-card PATCH with ACK and revision reconciliation; observe actual cache/cost telemetry. |

## P1 — Hybrid ML data and research

| Lane | Current state | Next valid action |
|---|---|---|
| DATA-01 inventory | COMPLETE; final handoff and replacement T3 completion inspected. | Retain inventory and measured reuse constraints; no repeat dispatch. |
| DATA-02 R2 foundation | 8daa587, COMPLETE; 49 Worker tests, 4/4 sealed files, corrected base per handoff. | Preserve existing exact-head QA if available; F01-F03 corrections and downstream F04/F05 scope documented. No duplicate implementation. |
| DATA-03 R2 | bff3d95, COMPLETE; downstream handoff cites Sol ACCEPTED_OFFLINE (27/27 tests). Active and sealed inventory match; 44 logical entries. | Preserve repaired dataset and documented upstream gaps. Reconcile original QA receipt if needed; no repeat backfill. |
| DATA-04 R2 | fc1db68 ACCEPTED_OFFLINE by Sol; 64/64 regressions and 1,119/1,119 feature hashes independently verified. | Reuse exact v2 store pin in both research lanes; account for field missingness in training designs; no repeat full audit. |
| ML-01 design | Sol accepted architecture offline; preregistration draft PARTIAL_ACCEPTANCE (M01-M04). | Assess candidate-pool independence, capacity, validation folds and model-specific metrics in ML-02A delta QA. |
| ML-02A blind feasibility | a995ca38 base; Sol ACCEPTED_OFFLINE for the follow-up cross-block sensitivity, original 48h protocol unchanged. | Retain the sealed feasibility and sensitivity evidence; any empirical pilot remains a separate decision. |
| ML-03A native opportunity discovery | R1.2 blocked; R1.2.1 input-integrity repair accepted in Sol's scoped ML-03B review. | Preserve the sealed preregistration lineage; no claim of real model performance. |
| ML-02B empirical pilot | R5 28ab09b9 PARTIAL_ACCEPTANCE; one P1 synthetic ledger isolation issue. R6 75a6cbb delivered with 7/7 seal; HOLD_BEFORE_OUTCOME. Trusted grant and eligible pilot slot not provisioned. | Obtain independent exact-head R6 QA; comparator, grant and pilot slot remain separate prerequisites before empirical execution. |
| ML-03B native implementation / ML-03C | R3 45ede88 T3 COMPLETED and Sol ACCEPTED_OFFLINE (104/104 independently reproduced), with empirical mode closed. ML-03C NOT AUTHORIZED. | Preserve accepted scope. Validate grant-state and holdout-boundary handling before any future ML-03C; no run or trial allocation now. |
| S2-F02 / orthogonal L1 | Prior scoped ab0a35e2 QA; 549d8353 PARTIAL_ACCEPTANCE/HOLD, VOL_COMP drop retained. | Reuse practical shared-reader fixes; any corrected feasibility is not independent fresh OOS. No repeat of Trial #32. |
| Trial #32 provenance | Negative efficacy independently supported; original grant/signoff not found on disk. | Retain result, evidence caveat and M_global=32; reconcile existing records when available, not a new defensive task. |

T3 list directly confirms original DATA-01/02 launches FAILED and replacement inventory/foundation, DATA03/04 R1, DATA03/04 R2 and ML01 threads COMPLETED. Completion is not QA acceptance. DATA03 R2 + ML01 ran in Wave 1; DATA04 R2 followed in Wave 2 after reported F01/F02 closure. No additional dispatch is implied beyond separately recorded Owner grants.

## P1 — Runtime Path & Data Contract Refactoring

| Lane | Current state | Next valid action |
|---|---|---|
| Runtime Foundation / State Portability | Phase 0/1 (handoff 64cf28d) and Olympus Runs pin db669ac merged into local main 8430c6b; no live migration. V1.2 architecture ACCEPTED_FOR_DESIGN. | Keep Phase 2 wiring incremental and separate from the current production baseline and pinned Hybrid ML input. |
| Runtime Foundation + Hermes Closure | R2 f4b9a56 PARTIAL_ACCEPTANCE / HOLD MERGE; three P1 areas. R3 656402d delivered offline, 10/10 seal, independent exact-head QA pending. | Confirm R3 independently before merge; no release or production activation inferred. |

## P2 — Separately gated research progression

| Lane | Current state | Next valid action |
|---|---|---|
| S1-R2 Stage 2B capture remediation | 01d2cd2b ACCEPTED_OFFLINE. Two P2 limitations remain: F02 capture timestamp provenance gap and HANDOFF.md omitted from SHA256SUMS; deferred to Stage 2B wiring. | No standalone microtask. Retain both caveats and address them during any separately authorized Stage 2B shadow wiring. Stage 2B remains default-off. |
| S3-A prospective Stage 2B shadow | CROWDING_EXHAUSTION_SWING_REV_V1 remains a prospective shadow candidate only. S1-R2 acceptance does not itself authorize activation. | Only after a separate Owner grant, propose 30–60 day forward SHADOW_ONLY observation for modeled-to-observed slippage, funding, and B2 correlation. Keep default-off. |

## Deferred promotion

Stage 3 promotion, Holdout single-use verification, H4 meta-ranker, machine-readable registry promotion, and TRADE-01 live activation remain deferred/locked until the relevant qualification gates pass and the Owner separately authorizes each action. Trial #32 Option B is closed at L2_FAIL; do not retry or retune it.

## Closed or non-queue status

- Trial #30 FLOW_VOL_TREND_V1: L2_FAIL / NO_STRATEGY_CHANGE; tested variant closed.
- Trial #31 CROWDING_EXHAUSTION_SWING_REV_V1: L2_PASS against price-only control; prospective shadow candidate only, not production promotion.
- Trial #32 S02-V2-ATR-FLOOR Option B: independently supported L2_FAIL / NO_STRATEGY_CHANGE, 3/6 positive quarters; reported primary DSR 0.2081. Retain M_global=32 and do not rerun. Full package acceptance remains partial.
- S1-R2: ACCEPTED_OFFLINE; two P2 limitations deferred to Stage 2B.
- Wave B residual audit: CLOSED_WITH_HISTORICAL_LIMITATIONS; preserve documented caveats.
- S2-R2 exact head d4b4dfaf: PARTIAL_ACCEPTANCE; S2-F01 closed, S2-F02/F03 remain P1 at that historical revision. On 3d7d605d Sol closes downstream F03 only; F02 remains open.
- CLIENT06C ac501e4c: ACCEPTED_OFFLINE within reviewed scope.
- Original S1/S2 packages: PARTIAL_ACCEPTANCE only; do not treat as fully closed or infer activation.

## Queue discipline

No duplicate dispatch. No automatic follow-on work, empirical trial, Stage 2B activation, production release, or deployment. Name one accountable Controller, exact executor/account, independent reviewer, baseline, write set, resource class, tests, evidence, and stop conditions in the task contract. Apply R4.3/R5 routing and opposite-family QA. A Worker delivery is not QA acceptance.
