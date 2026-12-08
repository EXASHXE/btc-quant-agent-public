# QUANT — Active Queue

**As of:** 2026-12-08 (UTC+08), post R2 QA and Trial #32 Worker report. This is the sole live task queue. Closed work is summarized at the end; full evidence is in PROJECT_STATE and DECISION_LOG. A queue entry is not execution authorization.

## P0 — Current product and qualification blockers

| Lane | Current state | Next valid action |
|---|---|---|
| V6 R4 product acceptance | Candidate 1155d667 has 6/6 Feishu provider ACKs; 374/374 regression and 60/60 browser layouts reported; Owner phone visual review pending. Callback and original-card PATCH not run. | Owner reviews phone rendering. Then separately verify authenticated callback and application-initiated same-card PATCH under the applicable grant. No release inferred. |
| OPS-01 operational qualification | Observation elapsed; no joined native AI-to-original-card trace verified. | Verify one authorized Hermes AI request, accepted verifier result, original card identity, and provider ACK for its update. Keep Guardian and critical-delivery denominators distinct. |

## P1 — Research runner QA and client review

| Lane | Current state | Next valid action |
|---|---|---|
| S2-R2 residual hardening | Exact R2 head d4b4dfaf is PARTIAL_ACCEPTANCE: 69/69 Worker tests and ruff pass; S2-F01 closed; S2-F02 and S2-F03 remain P1 at that revision. Downstream Trial #32 pre-outcome commit 3d7d605d reports both fixes and 17/17 tests. | Sol WEB independently reviews exact 3d7d605d code and negative bypass tests. Verify provider-executed family before claiming cross-family QA; Trial #32 handoff reports executed model/effort UNKNOWN. |
| Trial #32 Option B empirical result | Worker handoff COMPLETE; S02-V2-ATR-FLOOR is L2_FAIL / NO_STRATEGY_CHANGE; M_global=32, DSR_INCREMENT=+13; no retry or strategy change. | Sol WEB independently reviews exact pre-outcome code, authorization, sealed evidence, ledger transition, and L2 disposition. Keep the Worker result unaccepted until that review. |
| CLIENT07 | Candidate 85165913 Worker-delivered; independent acceptance not established. | Review exact candidate and evidence; do not treat mock same-card update as live behavior. |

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
- Trial #32 S02-V2-ATR-FLOOR Option B: Worker-reported COMPLETE; L2_FAIL / NO_STRATEGY_CHANGE; 3/6 positive quarters; primary DSR 0.2081; independent Sol QA pending. Option A received zero outcome reads.
- S1-R2: ACCEPTED_OFFLINE; two P2 limitations deferred to Stage 2B.
- Wave B residual audit: CLOSED_WITH_HISTORICAL_LIMITATIONS; preserve documented caveats.
- S2-R2 exact head d4b4dfaf: PARTIAL_ACCEPTANCE; S2-F01 closed, S2-F02/F03 remain P1 at that revision. Downstream fixes on 3d7d605d await independent QA.
- CLIENT06C ac501e4c: ACCEPTED_OFFLINE within reviewed scope.
- Original S1/S2 packages: PARTIAL_ACCEPTANCE only; do not treat as fully closed or infer activation.

## Queue discipline

No duplicate dispatch. No automatic follow-on work, empirical trial, Stage 2B activation, production release, or deployment. Name one accountable Controller, exact executor/account, independent reviewer, baseline, write set, resource class, tests, evidence, and stop conditions in the task contract. Apply R4.3/R5 routing and opposite-family QA. A Worker delivery is not QA acceptance.
