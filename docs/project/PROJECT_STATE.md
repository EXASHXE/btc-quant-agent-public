# QUANT — Project State

**Status date:** 2026-12-08 (UTC+08), 21:00 evidence reconciliation. **Authority:** detailed evidence-backed project status. The compact startup view is CURRENT_CONTEXT; the live queue is ACTIVE_QUEUE. The complete pre-V2 document is preserved in docs/archive/pre-v2-snapshot-20261208.

## 1. Product and production baseline

- Project: personal, local, noncommercial quantitative decision support; not an autonomous trading bot.
- Architecture: quant_transport, quant_core, quant_agent_bridge, quant_research.
- Last documented installed and protected production baseline: v1.5.1, main fae80a266c15dbded0f439388b8273a397c98755 (fae80a2). No later production release is established here.
- Frozen B2 remains the deterministic baseline. It is not evidence of persistent Alpha. S9 remains default-off.
- Default symbols BTCUSDT, ETHUSDT, SOLUSDT; HYPEUSDT and LINKUSDT are opt-in. Timeframes: 1D context, 4H regime, 1H setup, 15m trigger, 5m/quote actionability.

## 2. Product and release evidence

### V6 R4

Candidate 1155d667b6f3a519b1b8ae0e34d0f70134581a54 records six real Feishu acknowledgments (HTTP 200 / code 0, distinct message-ID digests), with 374/374 developer regressions and 60/60 browser layouts reported. The Owner confirmed R4 visuals meet expectations and authorized a bounded real interaction acceptance phase. That is not a release grant. No callback or application-initiated same-card PATCH ran in the R4 send batch.

- Offline interaction/release candidate 84489bdd: source report ACCEPTED_OFFLINE (583 cases; sealed manifest 92/92). Its later live attempt was BLOCKED_PRECONDITIONS (2/2 sealed files). Neither proves live callback, PATCH, or AI delivery.
- Dual-environment relay 0aa75ae1: source report ACCEPTED_OFFLINE with 597 regressions and 61/61 sealed files; live pairing and acceptance were not established. The Owner chose a one-to-one test conversation and approved dual environments with separate test and production credentials and state.
- Unified ingress U1 3182577fc6f24ec437687d394a95ad645021a574: separately Owner-authorized offline implementation, 99/99 sealed files, Worker reports 597 inherited cases, 63 new cases and 2 SDK frame tests. The selected design retains Hermes as the sole WebSocket consumer with QUANT as an internal adapter. Sol Controller review at 3182577f was HOLD on one P1 S9 activation-boundary regression. Downstream a6c843a implements the product-facade correction and is an ancestor of 89eef907; independent QA of the revised head remains pending. No production activation established.

### U2 and V6.1 — evening checkpoint

- DIRECTLY_INSPECTED: local unified ingress branch head 89eef907b3c7da5e9027c3fb99fbec1391af006e, protected main still fae80a266c15dbded0f439388b8273a397c98755. U1 correction a6c843a is an ancestor of the V6.1 candidate.
- U2 receipt PKG-V6-U2-DEPLOYMENT-PREP-20261208 at 44b254aa: 138/138 manifest entries verified. Receipt reports Sandbox provider ACK, durable outbox PROVIDER_ACK, idempotent ALREADY_SENT, five-symbol selection, 40 targeted tests, unified ingress active and Hermes sole WebSocket consumer. Does not establish click-through, native PATCH, AI or production.
- PKG-V6.1-MOBILE-DECISION-TERMINAL-20261208: prior 89eef907 Sandbox delivery reported 280 regressions and five cards with 160 history bars; U1 correction a6c843a is inherited. The earlier 20:21 receipt confirms delivery only.
- Folded-chart delta f0a374ea: four sealed files verify, with 103 regressions reported and one Sandbox provider ACK; fold and independent readable time anchors addressed Owner feedback.
- V6.2 exact head 6455e6290f6ad8e4aca6ad9a98c0d1d99dd2c134: local candidate and four-file seal verified. The sealed Sandbox receipt records provider ACK, ACK/ledger match, 480 closed bars (five symbols, three timeframes, 32 bars each), initial preview custom brain icon, and Owner visual PENDING. The worker reports 284 regressions and signed timeframe callback tests. Provider delivery and tests are not Owner phone evidence; the receipt does not establish app-initiated PATCH or Hermes AI. Production is disabled for this candidate.

### Client and operational qualification

- CLIENT06C ac501e4c: independent ACCEPTED_OFFLINE; four prior P1 issues and three local refinements closed within the reviewed scope.
- CLIENT07 85165913: Worker delivery only; independent acceptance remains pending. Mock same-card update does not prove a live update.
- OPS-01: observation window elapsed, but qualification remains open. No joined authorized Hermes native AI request -> accepted verifier response -> provider ACK for the original card was verified. Keep Guardian captures and critical-delivery attempts as distinct denominators; do not count deterministic fallback as AI success.

## 3. Research and scientific evidence

### Trial ledger

Canonical post-Trial-32 ledger trial_ledger_v2_after_trial32.sqlite, SHA-256 d8a436077cad4579ab1bd355ea4aef8d17d2b03932365987f680c357be3732d0, records M_global=32 / DSR_INCREMENT=+13 relative to M=19. The prior Trial #31 ledger remains unchanged at SHA-256 8988bfc76be540d2a4cd48f0da6966b3643a1a3b30898db3039348ad63f60caf. The handoff and ledger record a single-use grant for Trial #32; the original pre-outcome authorization and approval evidence remain to be reconciled. No further trial is authorized by this status update.

- Trial #30 FLOW_VOL_TREND_V1: ACCEPTED_OFFLINE for execution evidence; L2_FAIL / NO_STRATEGY_CHANGE for efficacy. Primary paired net MTM increment -0.054110R/day over 546 OOS days. Close this tested variant; no rerun or post-hoc tuning.
- Trial #31 CROWDING_EXHAUSTION_SWING_REV_V1: ACCEPTED_OFFLINE / L2_PASS, 84 trades over 546 OOS days, +5.6053R total, +0.0667R/trade, 6.5941R marked drawdown. Paired increment +0.045033R/day versus a price-only comparator; 95% CI [-0.020832, +0.104059] crosses zero. This does not prove superiority to Frozen B2 or sustained Alpha. Prospective Stage 2B shadow only, not started.
- DSR: Trial #32 used the primary native k=2 pool (#30/#31) and separate auxiliary k=3 sensitivity pool (adding reconstructed #20). The Trial #32 report records primary DSR=0.2081 and sensitivity DSR=0.2006. Neither is an efficacy pass or strategy qualification.

### Research platform and candidate gates

- S1 (f0478e06) and S2 (29dd9bba) received PARTIAL_ACCEPTANCE under QA-RECEIPT-SOL-WEB-V15-S1-S2-20261208; 12/12 seals and 115/115 independent tests passed within reviewed scope. The machine-readable configs/research_registry.json remains v0.3.12; Runtime eligibility remains OPPORTUNITY_ONLY, with no promotion.
- S1 contracts and portfolio_risk_engine are ACCEPTED_OFFLINE. S1-R2 01d2cd2b is ACCEPTED_OFFLINE after independent cross-family QA. Two P2 limitations remain: F02 capture timestamp provenance is incomplete, and HANDOFF.md is not listed in SHA256SUMS. Defer both to Stage 2B shadow wiring; no separate microtask. Stage 2B remains default-off and requires its own Owner authorization.
- Wave B residual audit is CLOSED_WITH_HISTORICAL_LIMITATIONS. Preserve literal-counter, ephemeral-key, and cross-lineage lot_step caveats; these do not block unrelated research.
- S2-R2 d4b4dfaf remains PARTIAL_ACCEPTANCE at that head: S2-F01 closed, S2-F02 and S2-F03 remained P1. On downstream head 3d7d605d9426390eed73ea7f3d7f4427101b8aa0, QA-RECEIPT-SOL-V15-TRIAL32-20261208 closes F03 within the reviewed boundary and retains one P1 F02 finding. No actual prohibited data access was established. Actual executed model/effort is UNKNOWN; do not assert cross-family qualification.
- Trial #32 Option B S02-V2-ATR-FLOOR: Sol WEB independently recalculated the sealed negative efficacy result, L2_FAIL / NO_STRATEGY_CHANGE. Three of six quarters were positive (four required); 8/9 economic gates passed in the sealed report. OOS treatment: 62 trades, +5.5414R net, +0.0894R mean, 8.2905R marked drawdown; paired lift +0.014782R/day; reported primary DSR 0.2081. 7/7 files match the seal; Sol verified the ledger transition 31 to 32. Whole package PARTIAL_ACCEPTANCE on engineering and provenance, not a strategy acceptance. The handoff reports Option A had zero outcome reads. No retry or tuning.
- Orthogonal Alpha L1 exact head 549d8353661622a3c81d7cdcaedcbcbd8b59efc6, six-entry seal verified; Worker reports two L1 passes at zero trials. Sol scoped technical review retains VOL_COMP drop and holds candidate eligibility because of reader and funding/completeness defects; targeted 7/7 tests and seal do not override those defects. See RESEARCH_REGISTRY.

## 4. Latest remediation deliveries

| Package | Exact head | Worker evidence | Independent QA |
|---|---|---|---|
| S1-R2 capture remediation | 01d2cd2b | Codex Sol; 71 Worker tests; 4/4 sealed files | ACCEPTED_OFFLINE; two P2 limitations deferred to Stage 2B |
| S2-R2 runner remediation | d4b4dfaf | AGY-B handoff; 69 Worker tests; 5/5 sealed files | PARTIAL_ACCEPTANCE at this head; F01 closed, F02/F03 P1 at this revision |
| Trial #32 Option B empirical run | 3d7d605d | AGY-B requested; 17 tests; 7/7 sealed files | Sol technical QA PARTIAL_ACCEPTANCE; L2_FAIL independently supported; F03 closed within scope, F02 open P1; executed family and original approval chain unverified |

| F02 targeted remediation | ab0a35e27b89c645e6cdb6f28c38a460f6f9d935 | AGY-A requested; 19 tests, 4/4 seal | Scoped Sol technical acceptance of reproduced bypass fixes; raw-connection simulator caller still incompatible; executed family unknown |
| Orthogonal L1 screen | 549d8353661622a3c81d7cdcaedcbcbd8b59efc6 | AGY-A requested; 7 tests, 6/6 seal | PARTIAL_ACCEPTANCE/HOLD; two feasibility candidates, zero trials; independent execution-family telemetry unavailable |

S1-R2 acceptance is offline only. The science conclusion for Trial #32 is closed without a strategy change; do not treat partial package acceptance as release, Stage 2B activation, or additional trial authority.

## 5. Product and research direction

Owner directed a phase closeout and V6/V6.1 personal-use release, while preparing data for full Hybrid ML research. No release number is assigned by this document. Product and research-data tasks can proceed independently. See ACTIVE_QUEUE and HYBRID_ML_ROADMAP for current scope and dependencies.

- DATA-01 and DATA-02 were Owner-authorized, initially dispatched at 20:30 UTC+08 and STARTING at 20:34. A later background T3 readback showed both original launches FAILED. The Owner later reported AGY calls working and two new launches running; direct T3 list and original-thread lookups in this sync returned errors. Exact replacement runs, actual executed models and final delivery remain unverified. The existing Controller is handling the recovery; do not infer service recovery or dispatch duplicates.
- DATA-02 requested research base ab0a35e2; the original local branch was checked and still points to fae80a2. Verify the actual base of any replacement run. DATA-01 has a local coverage CSV but no verified final handoff in this sync.
- Local market-data inventory previously inspected in development store: 1,211,385 Kline rows, 8,757 funding rows, 840,256 OI archive rows, total 2,060,398 data rows; 2023-09-01 to 2026-05-01 (exclusive). OI is modeled-availability, not certified. Treat counts as prior inspected baseline pending DATA-01, not as current expanded dataset.
- T3 Connect incident: local server answered on 3773 while Cloudflare TCP/QUIC 7844 timed out; hotspot and node changes reported by Owner to restore HTTP/2. MCP model catalog/project queries and both dispatches verified. TUN remains off; no further network changes warranted absent recurrence. Exact upstream failure locus not verified.
- No broad defensive-engineering work as a separate priority; preserve existing split integrity, PIT semantics, necessary tests and independent QA. Stage 2B, new trials and any eligibility change remain separate decisions.

## 6. Hard invariants and permission boundaries

HOLDOUT=LOCKED; B2=FROZEN; S9=DEFAULT_OFF; F2-B=CLOSED; TRADE_MODE=DISABLED; TRADE_API_KEY=NOT_CONFIGURED; M_global=32; DSR_INCREMENT=+13.

No live trade, trade key, order route, Holdout access, further outcome-bearing trial, registry promotion, Stage 2B activation, service mutation, deployment, or external provider operation is authorized by this status document. Obtain the exact applicable Owner grant.

## 7. Evidence and conflict resolution

- PROJECT_STATE records detailed status; ACTIVE_QUEUE records only open tasks; RESEARCH_REGISTRY governs research eligibility; DECISION_LOG preserves append-only history.
- Keep DIRECTLY_INSPECTED, REPRODUCED_OFFLINE, WORKER_REPORTED, SUPPLIED_QA_RECEIPT, INHERITED_EVIDENCE, PROPOSED, and NOT_VERIFIED distinct.
- Do not transfer acceptance across candidates or revisions. Verify exact HEAD, write set, seal, executed model family, and independent reviewer.
- Historical snapshots and receipts remain in docs/archive and the evidence store; this file summarizes, not replaces, immutable evidence.
