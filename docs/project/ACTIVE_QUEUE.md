# QUANT — Active Queue

**As of:** 2026-12-09 (UTC+08), 01:26 evidence reconciliation. This is the sole live task queue. Closed work is summarized below; full evidence is in PROJECT_STATE and DECISION_LOG. A queue entry is not execution authorization.

## P0 — Production UI follow-through and AI advisory

| Lane | Current state | Next valid action |
|---|---|---|
| V6.11 UI release | Owner accepted/froze e7df491; main c84ca11 installed and remote main matches. Production route active, subsequent canary SENT/provider ACK. | Preserve frozen UI; reconcile exact c84ca11 compatibility-delta QA and observe ordinary Radar delivery/authenticated callbacks. No broad redesign. |
| AI Advisory V3 / OPS-01 | Design kickoff 8aad908 not installed; new-ingress AI and native PATCH disabled. No joined native AI-to-original-card ACK verified. | Continue separately authorized advisory design/implementation and independent QA; validate actual native AI, verifier and original-card update together. Deterministic canary is not AI success. |

## P1 — Hybrid ML data and research

| Lane | Current state | Next valid action |
|---|---|---|
| DATA-01 inventory | COMPLETE; final handoff and replacement T3 completion inspected. | Retain inventory and measured reuse constraints; no repeat dispatch. |
| DATA-02 R2 foundation | 8daa587, COMPLETE; 49 Worker tests, 4/4 sealed files, corrected base per handoff. | Preserve existing exact-head QA if available; F01-F03 corrections and downstream F04/F05 scope documented. No duplicate implementation. |
| DATA-03 R2 | bff3d95, COMPLETE; downstream handoff cites Sol ACCEPTED_OFFLINE (27/27 tests). Active and sealed inventory match; 44 logical entries. | Preserve repaired dataset and documented upstream gaps. Reconcile original QA receipt if needed; no repeat backfill. |
| DATA-04 R2 | fc1db68, COMPLETE; full v2 store 1,119 partitions / 2,815,152 rows; 15/15 evidence seals, actual manifest hash matches; Worker 64 tests and full validation. | Independent Sol QA on exact head, source pin, representative causal joins/grid/gap behavior and materialized files; no blanket re-audit of accepted engine. |
| ML-01 design | COMPLETE; 4/4 seals; proposed ML-PILOT-01 / VOL_COMPRESSION_RELEASE_POOL_V1, not authorized. | Sol independent review of mechanism independence, effective event blocks, cost/label assumptions and preregistration draft; reconcile v2 data coverage with design. |
| ML-02A / ML-02B | PROPOSED, NOT AUTHORIZED. | After DATA04 and ML01 QA, Owner decides outcome-blind feasibility (ML-02A), then separately decides empirical pilot (ML-02B). No Trial #33 or outcome scan now. |
| S2-F02 / orthogonal L1 | Prior scoped ab0a35e2 QA; 549d8353 PARTIAL_ACCEPTANCE/HOLD, VOL_COMP drop retained. | Reuse practical shared-reader fixes; any corrected feasibility is not independent fresh OOS. No repeat of Trial #32. |
| Trial #32 provenance | Negative efficacy independently supported; original grant/signoff not found on disk. | Retain result, evidence caveat and M_global=32; reconcile existing records when available, not a new defensive task. |

T3 list directly confirms original DATA-01/02 launches FAILED and replacement inventory/foundation, DATA03/04 R1, DATA03/04 R2 and ML01 threads COMPLETED. Completion is not QA acceptance. DATA03 R2 + ML01 ran in Wave 1; DATA04 R2 followed in Wave 2 after reported F01/F02 closure. No further dispatch authorized.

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
