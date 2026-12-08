# QUANT — Project State

**Status date:** 2026-12-08 (UTC+08). **Authority:** detailed evidence-backed project status. The compact startup view is CURRENT_CONTEXT; the live queue is ACTIVE_QUEUE. The complete pre-V2 document is preserved in docs/archive/pre-v2-snapshot-20261208.

## 1. Product and production baseline

- Project: personal, local, noncommercial quantitative decision support; not an autonomous trading bot.
- Architecture: quant_transport, quant_core, quant_agent_bridge, quant_research.
- Last documented installed and protected production baseline: v1.5.1, main fae80a266c15dbded0f439388b8273a397c98755 (fae80a2). No later production release is established here.
- Frozen B2 remains the deterministic baseline. It is not evidence of persistent Alpha. S9 remains default-off.
- Default symbols BTCUSDT, ETHUSDT, SOLUSDT; HYPEUSDT and LINKUSDT are opt-in. Timeframes: 1D context, 4H regime, 1H setup, 15m trigger, 5m/quote actionability.

## 2. Product and release evidence

### V6 R4

Candidate 1155d667b6f3a519b1b8ae0e34d0f70134581a54 records six real Feishu provider acknowledgments (HTTP 200 / code 0; six distinct message-ID digests). The developer report records 374/374 regression cases and 60/60 browser layouts; manifests verify 7/7 and 29/29 files. Remaining gates: Owner phone visual review, authenticated callback, and application-initiated update of the original card. Callback and PATCH were not run in this batch. No release, production activation, or trading authority is inferred.

### Client and operational qualification

- CLIENT06C ac501e4c: independent ACCEPTED_OFFLINE; four prior P1 issues and three local refinements closed within the reviewed scope.
- CLIENT07 85165913: Worker delivery only; independent acceptance remains pending. Mock same-card update does not prove a live update.
- OPS-01: observation window elapsed, but qualification remains open. No joined authorized Hermes native AI request -> accepted verifier response -> provider ACK for the original card was verified. Keep Guardian captures and critical-delivery attempts as distinct denominators; do not count deterministic fallback as AI success.

## 3. Research and scientific evidence

### Trial ledger

Canonical post-Trial-32 ledger trial_ledger_v2_after_trial32.sqlite, SHA-256 d8a436077cad4579ab1bd355ea4aef8d17d2b03932365987f680c357be3732d0, records M_global=32 / DSR_INCREMENT=+13 relative to M=19. The prior Trial #31 ledger remains unchanged at SHA-256 8988bfc76be540d2a4cd48f0da6966b3643a1a3b30898db3039348ad63f60caf. Trial #32 consumed its separate single-use Owner grant; no further outcome-bearing trial is authorized by this status update.

- Trial #30 FLOW_VOL_TREND_V1: ACCEPTED_OFFLINE for execution evidence; L2_FAIL / NO_STRATEGY_CHANGE for efficacy. Primary paired net MTM increment -0.054110R/day over 546 OOS days. Close this tested variant; no rerun or post-hoc tuning.
- Trial #31 CROWDING_EXHAUSTION_SWING_REV_V1: ACCEPTED_OFFLINE / L2_PASS, 84 trades over 546 OOS days, +5.6053R total, +0.0667R/trade, 6.5941R marked drawdown. Paired increment +0.045033R/day versus a price-only comparator; 95% CI [-0.020832, +0.104059] crosses zero. This does not prove superiority to Frozen B2 or sustained Alpha. Prospective Stage 2B shadow only, not started.
- DSR: Trial #32 used the primary native k=2 pool (#30/#31) and separate auxiliary k=3 sensitivity pool (adding reconstructed #20). The Trial #32 report records primary DSR=0.2081 and sensitivity DSR=0.2006. Neither is an efficacy pass or strategy qualification.

### Research platform and candidate gates

- S1 (f0478e06) and S2 (29dd9bba) received PARTIAL_ACCEPTANCE under QA-RECEIPT-SOL-WEB-V15-S1-S2-20261208; 12/12 seals and 115/115 independent tests passed within reviewed scope. The machine-readable configs/research_registry.json remains v0.3.12; Runtime eligibility remains OPPORTUNITY_ONLY, with no promotion.
- S1 contracts and portfolio_risk_engine are ACCEPTED_OFFLINE. S1-R2 01d2cd2b is ACCEPTED_OFFLINE after independent cross-family QA. Two P2 limitations remain: F02 capture timestamp provenance is incomplete, and HANDOFF.md is not listed in SHA256SUMS. Defer both to Stage 2B shadow wiring; no separate microtask. Stage 2B remains default-off and requires its own Owner authorization.
- Wave B residual audit is CLOSED_WITH_HISTORICAL_LIMITATIONS. Preserve literal-counter, ephemeral-key, and cross-lineage lot_step caveats; these do not block unrelated research.
- S2-R2 d4b4dfaf is PARTIAL_ACCEPTANCE: 69/69 Worker tests and ruff pass; S2-F01 is closed; S2-F02 and S2-F03 remain two P1 findings at that exact revision. The downstream Trial #32 pre-outcome commit 3d7d605d reports fixes for F02/F03 and 17/17 tests; independent Sol WEB QA remains pending. Trial #32 handoff reports provider-executed model/effort UNKNOWN, so do not claim cross-family QA until execution identity is verified.
- Trial #32 Option B S02-V2-ATR-FLOOR is Worker-reported COMPLETE under OWNER-AUTH-V15-S02-V2-ATR-FLOOR-TRIAL32-20261208. Its sealed report records 5/5 validity checks, 8/9 economic gates, and L2_FAIL / NO_STRATEGY_CHANGE because only 3/6 quarters were positive (required >=4/6). OOS treatment: 62 trades, +0.0894R mean net, PF 1.2369, marked max drawdown 8.2905R; primary DSR 0.2081. The paired 14d block-bootstrap 95% CI crosses zero. No post-hoc tuning or retry. Option A VOL_COMP_FLOW_RELEASE_V1 had zero outcome reads. The Trial #32 evidence bundle passed 7/7 SHA-256 checks; its ledger integrity_check is ok with zero foreign-key violations. Independent Sol WEB QA is pending.

## 4. Latest remediation deliveries

| Package | Exact head | Worker evidence | Independent QA |
|---|---|---|---|
| S1-R2 capture remediation | 01d2cd2b | Codex Sol; 71 Worker tests; 4/4 sealed files | ACCEPTED_OFFLINE; two P2 limitations deferred to Stage 2B |
| S2-R2 runner remediation | d4b4dfaf | AGY-B; 69 Worker tests; 5/5 sealed files | PARTIAL_ACCEPTANCE; F01 closed, F02/F03 P1 at this revision; downstream fixes on 3d7d605d pending Sol QA |
| Trial #32 Option B empirical run | 3d7d605d | AGY-B requested; 17 tests; sealed empirical bundle | Worker COMPLETE; L2_FAIL / NO_STRATEGY_CHANGE; Sol QA pending; executed model UNKNOWN |

S1-R2 is accepted offline within its reviewed scope. S2-R2 remains partial at d4b4dfaf; downstream F02/F03 fixes on 3d7d605d await independent QA. Trial #32 is complete as a Worker-reported L2_FAIL, not an accepted strategy result. No Stage 2B activation or additional trial is implied.

## 5. Product and research direction

- Product: close V6 native/phone acceptance gaps and OPS-01 evidence; review CLIENT07 separately. Do not broaden the UI redesign without new evidence.
- Research: retain S1-R2 P2 caveats for any future Stage 2B wiring; independently QA the downstream S2-F02/F03 fixes and Trial #32 evidence. Trial #32 Option B is L2_FAIL / NO_STRATEGY_CHANGE and must not be retried. Any future Stage 2B shadow or new trial needs its own Owner decision.
- Stage 3 promotion, Holdout, H4 meta-ranker, registry promotion, and TRADE-01 live activation remain deferred and locked.

## 6. Hard invariants and permission boundaries

HOLDOUT=LOCKED; B2=FROZEN; S9=DEFAULT_OFF; F2-B=CLOSED; TRADE_MODE=DISABLED; TRADE_API_KEY=NOT_CONFIGURED; M_global=32; DSR_INCREMENT=+13.

No live trade, trade key, order route, Holdout access, further outcome-bearing trial, registry promotion, Stage 2B activation, service mutation, deployment, or external provider operation is authorized by this status document. Obtain the exact applicable Owner grant.

## 7. Evidence and conflict resolution

- PROJECT_STATE records detailed status; ACTIVE_QUEUE records only open tasks; RESEARCH_REGISTRY governs research eligibility; DECISION_LOG preserves append-only history.
- Keep DIRECTLY_INSPECTED, REPRODUCED_OFFLINE, WORKER_REPORTED, SUPPLIED_QA_RECEIPT, INHERITED_EVIDENCE, PROPOSED, and NOT_VERIFIED distinct.
- Do not transfer acceptance across candidates or revisions. Verify exact HEAD, write set, seal, executed model family, and independent reviewer.
- Historical snapshots and receipts remain in docs/archive and the evidence store; this file summarizes, not replaces, immutable evidence.
