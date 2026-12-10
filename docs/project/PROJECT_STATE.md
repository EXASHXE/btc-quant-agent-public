# QUANT — Project State

**Status date:** 2026-12-11 (UTC+08), 05:00 scheduled reconciliation. **Authority:** detailed evidence-backed project status. See CURRENT_CONTEXT and ACTIVE_QUEUE for the current snapshot and queue.

## 1. Product and production baseline

- Project: personal, local, noncommercial quantitative decision support; not an autonomous trading bot.
- Architecture: quant_transport, quant_core, quant_agent_bridge, quant_research.
- Local engineering main and GitHub main read back c53acbf21f47d23a34b2dbcd10d5007fa50f8253 after the Owner-authorized Git-only fast-forward from a72cd7ce (12 commits, 48 changed files; NB-03 d150377 is an ancestor). No redeploy accompanied this Git operation. Earlier Runtime/Hermes R3 and Phase 2 bindings remain in history, including 15-minute Radar freshness/background refresh and FAST/STRONG ceilings of 45/60 seconds (not measured latency).
- Frozen B2 remains the deterministic baseline. It is not evidence of persistent Alpha. S9 remains default-off.
- Default symbols BTCUSDT, ETHUSDT, SOLUSDT; HYPEUSDT and LINKUSDT are opt-in. Timeframes: 1D context, 4H regime, 1H setup, 15m trigger, 5m/quote actionability.

## 2. Product and release evidence

### V6.11 production launch — 2026-12-09

- Owner accepted real V6.11 cards and directed UI freeze/integration and Hermes production routing. UI pin e7df491c10879fece578445d77d85e1cb4e51144; production assembly 6dbb8308f84a87f4798749f6f7f7902a55bbfc57; launch compatibility hotfix c84ca117923b08ffbbbd7d4a3254e4206184cc72.
- Evidence PKG-V611-UI-FREEZE-INTEGRATION-20261208 (3/3 manifest) and PKG-V611-HERMES-UI-LAUNCH-20261209 (4/4 UI_LAUNCH_SHA256SUMS). Launch receipt records Owner-authorized UI-first rollout, installed manifest SHA-256 6f2cae9936cfdcfd603f0831178e42bf9c5a32ca9ace6401c7e64b522bcc3a02, production and sandbox enabled, new-ingress AI/PATCH disabled. Base 6dbb830 ACCEPTED_OFFLINE per supplied receipt cited in launch report; c84ca11 delta not independently reviewed.
- Earlier launch receipt said LIVE_DELIVERY_NOT_VERIFIED (00:58); later OWNER_UI_CANARY_20261209.json records production SENT/provider_ack=true, 5 valid facts, 61,742 ms source age. The Owner subsequently accepted the deterministic UI. The 2026-12-09 09:45 scheduled full-plan run under Radar candidate 07fdf0f published five latest cards with multi-horizon coverage; the service exited successfully. Hermes gateway, unified ingress and Radar timer remain active; the Radar oneshot is inactive/dead with Result=success. Do not infer AI success or routine delivery ACK from the earlier UI canary.
- The Owner accepted the production deterministic UI after the real-card canary (OWNER_ACCEPTED_LIVE) and split remaining work into Radar performance and AI Advisory V3. This is not an AI, background PATCH, routine delivery or exact c84ca11 compatibility-delta QA signoff.
- RADAR-PERF-01 07fdf0fb0b334762e757d3accc0504db624da1de: Gemini 4 Neon independent QA ACCEPTED_OFFLINE (12/12 evidence seal, 12/12 adversarial tests, Ruff pass; no offline blockers). Owner authorized rollout. Production now runs the exact four wheels, pinned run_radar.py and manifest; decision.sqlite is 0600; a dedicated 32-byte verifier credential is loaded only by the Radar unit. The 09:45 full-plan live canary published five cards, hit EXACT_CHECKPOINT_HIT with journal_prepare_ms=955, completed 48 attempts / 63 requests / 93 weight / zero retries, and exited successfully (59.566s CPU, 1.4 GiB peak RSS). A separate post-scan systemd process verified the refreshed checkpoint hit in 558ms and confirmed database SHA parity. The original offline same-snapshot benchmark remains 34.9619s baseline / 0.8119s warm (43.06x) with parity; this is a reader benchmark, not a claim that the entire scan is 43x faster. Live rollout receipt: PKG-V611-RADAR-PERF-01-LIVE-ROLLOUT-20261209.
- AI Advisory V3 Stage 1/2: final 3590c1e164c1f46d1c6d215ef165f6056ebcbc6f (implementation cf64d2c). Independent Neon receipt QA-RECEIPT-NEON-V611-AI-ADVISORY-V3-FINAL-20261209 records ACCEPTED_OFFLINE, 101/101 reproduced tests, Ruff clean, 24/24 evidence and 17/17 source seal entries. B01 automatic observation, admission, deduplication and budget wiring are closed offline; auto remains default-off. B02 live provider/model quality, isolation and same-card PATCH ACK remain open. No production activation implied.
- Radar + AI Advisory V3: QA-RECEIPT-NEON-V611-RADAR-AI-INTEGRATION-20261209 marks exact candidate 658b6dea546df05c249e3963d6c296252fc709eb ACCEPTED_OFFLINE (213/213 reproduced). B03 path ownership, Radar context lookup and pre-admission freshness are covered offline. Non-blocking findings: test fixture lint and no standalone integration handoff checksum manifest. Owner authorized merging that exact candidate; local merge 678199d has parents c84ca11 and 658b6de, directly verified. Stage 3 is separate.
- Hermes QUANT deployment from local main 678199d previously reconnected Feishu on v0.23.4. Neon QA-RECEIPT-NEON-HERMES-OLYMPUS-COMPAT-PROBE-20261209 accepted the exact v1.0.0 Olympus compatibility probe offline (21/21 seal), scoped to pinned plugins, Feishu callback overlay, Lark SDK parity and Native Runs source contract. The Owner later authorized G-H3/G-H4 upgrade and basic Feishu/QUANT callback verification, excluding AI V3 activation. The operator staged the Runs source pin db669ac. Cutover evidence logs show 96 Native Runs, 166 Feishu, 37 session reset, 2 frame and 135 QUANT tests passed in their respective suites. The 17:00 stopped-gateway checkpoint is superseded by QA-RECEIPT-NEON-HERMES-OLYMPUS-CUTOVER-GH4-20261209 (ACCEPTED_SCOPED). Cutover and rollback readiness PASS; G-H4 PASS for a genuine QUANT refresh callback and ordinary Feishu message. Direct readback confirms active Hermes and unified ingress, and installed source revision 2e0157d. The retained prior release and rollback evidence are in scope; the archived closeout and post-start manifest now verify ACTIVE_POST_CUTOVER. The consolidated 47-entry SHA256SUMS passed direct verification. G-H5 was not verified: zero live model/provider calls, no original-card update qualification or AI V3 activation.

### V6 R4

Candidate 1155d667b6f3a519b1b8ae0e34d0f70134581a54 records six real Feishu acknowledgments (HTTP 200 / code 0, distinct message-ID digests), with 374/374 developer regressions and 60/60 browser layouts reported. The Owner confirmed R4 visuals meet expectations and authorized a bounded real interaction acceptance phase. That is not a release grant. No callback or application-initiated same-card PATCH ran in the R4 send batch.

- Offline interaction/release candidate 84489bdd: source report ACCEPTED_OFFLINE (583 cases; sealed manifest 92/92). Its later live attempt was BLOCKED_PRECONDITIONS (2/2 sealed files). Neither proves live callback, PATCH, or AI delivery.
- Dual-environment relay 0aa75ae1: source report ACCEPTED_OFFLINE with 597 regressions and 61/61 sealed files; live pairing and acceptance were not established. The Owner chose a one-to-one test conversation and approved dual environments with separate test and production credentials and state.
- Unified ingress U1 3182577fc6f24ec437687d394a95ad645021a574: separately Owner-authorized offline implementation, 99/99 sealed files, Worker reports 597 inherited cases, 63 new cases and 2 SDK frame tests. The selected design retains Hermes as the sole WebSocket consumer with QUANT as an internal adapter. Sol Controller review at 3182577f was HOLD on one P1 S9 activation-boundary regression. Downstream a6c843a implements the product-facade correction and is an ancestor of 89eef907; independent QA of the revised head remains pending. No production activation established.

### V6.6 — Owner visual checkpoint

- Owner accepted market/inspection UI at 4adef2e; 293 regressions and Sandbox ACK. Opportunity long/short visual review separately pending; two synthetic cards with inactive controls received provider ACK. Evidence: OWNER_V66_DEVICE_ACCEPTANCE.md and owner-v66-opportunity-visual-20261208/RECEIPT.json under the V6.1 evidence package.
- Production cadence audit: 15m normal / 5m active; 4h aggregate overview. Dec 8 00/04/08/12/16 sent; 20:00 FAILED_RESERVED; four opportunity events sent. Guardian timer disabled/inactive. No production configuration changed.
- Independent exact-head QA pending; no production release, real AI or original-card PATCH qualification established.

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

### Data and Hybrid ML delivery — 2026-12-09

T3 thread list directly verifies completed replacement DATA01/02 and DATA03/04 R1/R2 and ML01. Original failed launches remain historical; no duplicate tasks required. Handoff identity is not raw provider attestation.

| Package | Evidence / exact pin | Current disposition |
|---|---|---|
| DATA-01 | PKG-V15-ML-DATA01-INVENTORY-20261208; final handoff, CSV/JSON, backfill plan inspected | COMPLETE; legacy BTC/ETH archives recovered; measured data gaps and timestamp semantics reported. DEV SQLite unavailable in Worker sandbox; prior inspected DEV counts inherited. |
| DATA-02 R2 | 8daa587632fda5f71d133d54fd0fd76346837aa7; 4/4 seals, 49 Worker tests | COMPLETE; adapter, availability, duplicate conflicts and base ancestry corrected per report; reconcile exact independent QA record rather than infer from completion. |
| DATA-03 R2 | bff3d95a1662989585704373502ce8c77e6045ea; 5/5 seals; active inventory hash 904f968d90e9ab4fa2a836cc2d504c5e55bda5e4c1032d155dd52ffd6afcb4fe | COMPLETE; downstream DATA04 R2 handoff cites independent ACCEPTED_OFFLINE, 27/27 tests. Original receipt not separately retrieved in this sync. |
| DATA-04 R2 | fc1db6817dbf2c81453041db888d48cd0c66d7aa; 15/15 evidence seals; 1,119 partitions / 2,815,152 rows / 65 registered features | Sol ACCEPTED_OFFLINE: 64/64 independent tests, 2,086/2,086 source hashes and 1,119/1,119 feature hashes, no time-grid anomalies reported. Feature rows are not independent trade samples; retain derivatives missingness caveats. |
| ML-01 | Four sealed design files; proposed VOL_COMPRESSION_RELEASE_POOL_V1 | Sol offline architecture acceptance, draft PARTIAL_ACCEPTANCE (two P1 and two P2; tracked in ML-02A). |
| ML-02A | a995ca38fbf5220787020032372b5db964b1b7d3 on fc1db68; original 13/13 seal previously verified, follow-up 4/4 verified | Sol ACCEPTED_OFFLINE for cross-block sensitivity. The 72h non-overlap sensitivity reported Kish concentration proxies of 174.27 (training) and 238.15 (validation), above 160/120; all five validation folds passed. The original 48h protocol is unchanged; no efficacy claim. |
| ML-03A | R1.2 blocked on canonical event completeness; R1.2.1 seal 5/5 | QA-SOL-V15-ML03B-20261209 accepted the R1.2.1 integrity repair within its reviewed scope. No empirical authorization follows. |
| ML-02B | R6 75a6cbb94bfc542db69dc6814f0a108ef17ff249 (7/7 seal); M2 892ed3c (5/5 seal) and runner delta a60c408 preceded Trial #33 at 228d811 | Sol R6 QA accepted 53/53 regressions and closed the prior P1 within the single-writer synthetic scope. The separate Trial #33 empirical run completed but failed its scientific gates. |
| ML-03B | 45ede88fa1f7b9c97936884a2f74de0bf133fa62; T3 COMPLETED, seal 7/7 | Sol ACCEPTED_OFFLINE with 104/104 independently reproduced and Ruff passing. Synthetic runner and closed empirical entry accepted within that revision. Trial #34 at ef66236 used a subsequent authorized empirical path; R3 acceptance does not cover its execution chain. |

Actual active data inventory and v2 feature-store manifest SHA-256 directly matched handoffs. DATA03 R2 reports 50 repaired monthly files, 44 logical entries, repaired SOL perp 1,440 missing 5m slots, BTC index 3,456, ETH index 864; SOL index retains 4 verified upstream missing 5m bars. Spot halt, OI gaps and prelisting periods remain explicitly classified, not fabricated values. DATA04 R2 reports 2,086 source files verified, 795 core partitions and 324 extension partitions, 206 documented skips; 1,426,806,407 bytes; pre-boundary 2021-12 to 2026-05-01 exclusive. 5m/15m/1h/4h/1d, BTC/ETH/SOL plus LINK/HYPE. HYPE has no pre-boundary spot basis, early derivative ratios sparse. Native DuckDB unavailable; PyArrow fallback verified per report. Full-store validation and resource telemetry are Worker-reported, not an independent rerun. No labels, outcomes or model fits were included in the DATA-04 delivery.

### Dual empirical pilots — Trials #33 and #34

Sol receipt QA-V15-ML-DUAL-EMPIRICAL-SOL-20261210 independently confirmed 13/13 evidence files, 4/4 ledger snapshots, both trials COMPLETED and two single-use grants. M_global=34 (+15 vs 19); QA consumed zero trials. Both sealed outcomes are FAIL_NO_STRATEGY_CHANGE. Trial #33 had 421 trades and +17.13R, missing the expectancy and drawdown gates. C0 improvement was supported; C1 improvement was not statistically significant. Trial #34 had 105 trades and +1.67R, failing incremental value and robustness. Neither provided a full production Frozen B2 comparison. The package is PARTIAL_ACCEPTANCE: Trial #34 replay followed the preregistered exit but the immutable ledger names a different exit, parts of the execution chain were not sealed, and the disposition summary is empty despite the sealed FAIL result. Preserve history and append clarification; no rerun or promotion. Output timestamps respected the cutoff in the reviewed evidence; full historical I/O was not independently reconstructed.

### Runtime Path & Data Contract Refactoring

The Owner requested a portable path and data contract without migrating the current host. Neon AUDIT-NEON-V15-RUNTIME-FOUNDATION-V11-20261209 returned ACCEPTED_FOR_DESIGN with no remaining P0/P1; two P2 notes concern a service-name correction and missing runbook scripts. Following the approved joint merge, the original T3 attempt failed, and the Owner directed Sol WEB to complete Phase 0/1 remotely without further dispatch. Offline implementation 1f7a4570946b06131d28281c6aea812622505d2c is based on 678199d; 64cf28dfd63e1da09491e6dfcec41a7b78f19712 adds the handoff. The 18/18 seal directly passed. The implementation receipt reports a 44-entry inventory, 101 scoped regression passes, five-wheel build/install validation, retained legacy four-wheel compatibility and Legacy/Linux/WSL2 profiles. The supplied Batch A handoff cites offline QA acceptance. Direct Git inspection confirms the Phase 0/1 handoff and Olympus Runs source pin db669ac as parents of local main 8430c6b. The full CI matrix, Phase 2 service adoption and actual platform permission parity are separate. No physical migration, source-lineage rewrite, production adoption or effect on the pinned Hybrid ML store.

Neon V1.2 architecture review was ACCEPTED_FOR_DESIGN per Controller closeout. Integrate the Hermes version and plugin compatibility contracts into Runtime Foundation without restarting Phase 0/1. Standalone bounded cutover does not prove Phase 2 integration, platform portability or new environment install/restore.

The separate Runtime Foundation + Hermes Closure candidate covers Olympus plugin compatibility, RuntimePaths integration, state portability and a unified release workflow. R2 f4b9a56 was held. Sol QA-V15-RUNTIME-HERMES-CLOSURE-SOL-20261209-R3 accepted exact R3 656402df6a229356d97672e369e57af80af5c1bd offline: four R2 findings closed, 78 tests passed with three historical assertions deselected, and 10/10 sealed files. Direct Git comparison confirmed that integration 7762b169a8907096509aa5fd13e0823525f13fef has the exact accepted R3 file tree. The subsequent Phase 2 delta 9a7a53bd2965cdbbd7bc4078184c43ea2d931066 integrates Feishu ingress/gateway and Radar defaults; Phase 2 first entered main at merge 81d09536. R3 acceptance does not extend to this new delta.

At the initial R3 integration checkpoint, the Owner reported production activation. Readback verified the Linux runtime profile with Hermes configuration, active Hermes/Feishu services and Radar timer; the services' start times predate both merges. Sol's post-integration readback also reported the installed runtime distribution, but no new release-state manifest. This verifies configuration and service availability, not the new code loaded by every caller, a unified release transaction, or live G-H5 and original-card AI writeback.

### G-H5 production QA — 2026-12-10

Sol QA-V15-GH5-AI-ADVISORY-V3-SOL-20261210 on a72cd7c returned PARTIAL_ACCEPTANCE / BLOCKED. The receipt verified deployed source and Skill assets, enabled production advisory and auto triggering, and 92 targeted test passes. Of 21 durable reviews, 9 failed and 12 became stale; 17 Hermes Runs backend responses returned with no confirmed executed-model identity, zero verified outputs and zero original-card ACKs. The recorded blockers are inconsistent session-versus-request budget accounting, missing executed-model provenance, disabled original-card delivery, and unverified output quality and runtime isolation. No full G-H5 acceptance. The Owner subsequently authorized QUANT-only R1 on a72cd7c for direct WEB implementation, offline regression and historical replay, without T3, a push, merge, live calls or production changes.

Sol WEB reported R1 delivery at 5b111b4; the local worktree and 66/66 sealed files were directly verified. Neon receipt QA-NEON-GH5-R1-20261210 returned BLOCKED on that head: optional Hermes title generation could reject a valid primary inference (B-01), ingress rejected supported budget configurations (B-02), and independent full-suite regression at the final head was missing (B-03). The full-suite result on 7a9f733d does not transfer to 5b111b4.

Neon QA-NEON-GH5-R1_1-20261210 accepted exact head 415b87c offline, closing B-01, B-02, B-03 and NB-01. Direct checksum verification matched 57/57. The receipt recorded 104 independent targeted passes, one deselection, and a 2,108-test full-suite comparison: 2,096 passed and the same 12 baseline failures, with no new regressions.

For NB-02, the closure report verifies read-only Hermes evidence access in the live ingress service after a controlled ingress restart. This closes the mount prerequisite, not adoption of the new application reader. R1.2 207dd4f was verified on its candidate branch locally and remotely; its regression summary reports 2,113/2,125 passed and the same 12 baseline failures. The branch's earlier results do not qualify the integrated head or establish production deployment. The work was subsequently included in the Git-only integration at c53acbf.

For NB-03, the model canary summary records four successful Skill 3.0.1 runs with verified execution evidence. The Owner separately authorized a private Sandbox end-to-end test only. The earlier T3 task ended interrupted; its earlier runs do not supply final acceptance. Sol WEB performed the final Sandbox test directly. The Owner accepted the UI and functional test at d150377. The evidence hash matched the handoff; it records five real market contexts and a READY Sandbox publication, verified model identity and isolation, one primary model call (15.302 s), the same original Feishu card, one PATCH receipt (HTTP 200, provider code 0), and revision 1 to 2 with navigation later reaching revision 4. The evidence records temporary routing removed and production ingress restored. The subsequent Neon QA-V15-GH5-NB03-FINAL-LIVE-20261210 receipt returned PARTIAL_ACCEPTANCE overall, with no blockers to cleanup: real Sandbox callback, verified AI, same-card acknowledgment and revision reconciliation passed. Idempotency was tested offline only (113 targeted tests for the candidate); native production publication and automatic pre-click original-card PATCH were not qualified live.

### Runtime Finalization — live acceptance

Neon QA-V15-RUNTIME-FINALIZE-REINSTALLABILITY-FINAL-20261210 accepted the Runtime Finalization scope on c53acbf with zero blockers. All three evidence digests matched. Paths no longer depend on old version names within the verified production scope; actual uninstall/reinstall preserved data and restored product health. The natural five-symbol Radar Scan 1045 published independently of the Owner-confirmed manual Scan 1044; the receipt verified a single logical lineage across 3,954 cards. The read-only Layer 2 path rebinding closed without expanding scope. Production card updates remained disabled.

The installed v1.3.0-runtime-c53acbf is the production-compatible composite (source c1c9e2b), not the full engineering main checkout. T3 did not deliver final operational acceptance; direct Sol WEB closeout and Neon independent QA superseded that run's terminal state. Native G-H5 Manifest integration, automatic production Feishu PATCH, verifier refinement and full integrated regression remain deferred to the global refactor and its separately authorized live qualification.

### Global Refactoring R3 Core Edition planning checkpoint — 2026-12-10

The Global Refactoring R3 Core Edition supersedes R2.2. The Neon planning blueprint and two execution prompts verified against 3/3 sealed checksums on c53acbf.

Stage A W1 5d575e6 and W2 78a567d are verified commits. T3 records Codex Sol completing W2; the Worker reported 628 offline passes, four pin/isolation checks and zero new package diagnostics. Sol Stage A technical review QA-R3-CORE-STAGE-A-REVIEW-20261211 independently checked Git, LOC and dependency SCCs, finding source reductions from 104,031 to 96,201 lines (including research) and SCCs from five to two. Its recommendation to proceed is not final cross-family QA. Open checks include stale release references, coverage after test retirement, golden card behavior on the final candidate, and reviewer assignment based on actual implementation family.

Stage B Codex Sol committed W3 aebac6a, W4 7e5bdae and W5 a7c6e66 before the T3 run stopped during closeout. At the Owner's request Sol WEB finished the missing test supplements and evidence seal without changing source. The clean candidate and 61/61 checksums were directly verified. The handoff records 1,778 unique offline passes, zero functional failures, zero AST cycles, unchanged V6.11 golden payloads, 13/13 pinned files and no research source changes. Reported source LOC fell from 104,031 to 93,699, a 10,332-line reduction on the same counting scope.

The required Track C internal timing assertion passed, but the full-command 10-second gate did not. The baseline also exceeded the full-command threshold; this is not evidence of an introduced computation regression or a gate waiver. Final Neon independent exact-head QA remains open. Engineering main remains c53acbf; no merge, deployment, native production publication, or automatic production original-card PATCH is established by this delivery.

The Owner's scope upgrade calls for retiring superseded generations, redesigning surviving non-strategy components and retaining TRADE-01 offline drafting, planning, confirmation cards and reconciliation. TRADE remains disabled. Preserve the V6.11 card contract, RuntimePaths, reinstallability, lineage, Radar freshness, Frozen B2 and research interfaces. The blueprint estimates non-research source and infrastructure at 84,712 to about 65,700 lines on its narrower counting scope; this is an estimate, not a quota or measured reduction. Independent exact-head QA remains required; native production G-H5 and automatic original-card writeback are not accepted by the plan.

### Global Refactoring R4 planning and dispatch checkpoint

The consolidated R4 S1–S3 plan verified against its one-file checksum seal. It is based on a7c6e66 and proposes closing R3 residuals, simplifying Hermes and Feishu integration while retaining offline trade support, and separating runtime and research branches. This has not been implemented. T3 has an idle record with no runs and a separate failed attempt whose trace reports a quota limit. The failed run requested Gemini Hydrogen despite the plan naming Codex Sol; actual execution identity was not recorded. Neither an R4 implementation branch nor the proposed research branch was found. The R3 exact-head gate and independent QA remain open.

### Operations and next phase

- Preserve the deterministic Feishu route while Hermes version compatibility and AI Stage 3 qualification are evaluated separately.
- The Neon portfolio peer audit supports the parallel ML architecture; it does not supersede formal Sol independent QA. Initial repair worktrees were blocked by incorrect base binding; replacement R3 ancestry was verified against the two intended commits. Both lanes remain pre-outcome, with no new trial or research eligibility change. The later exact-revision ML-03B acceptance does not transfer to an empirical run or to ML-02B.
- Network incident Dec 8: T3 native TCP 7844 intermittent; earlier AGY ACP session startup timeouts and missing proxy variables. Owner reported recovery with Japan/Taiwan node switch. Added exact RDC service/Supabase routes to T3-Control and Linux AGY process-name rules; TUN off, no forced restart. Reload correlated with renewed T3 Connect failures; node cache/definition changes observed; no causal isolation or durable fix established. At this sync T3 MCP thread list works, so no current network intervention. Preserve dedicated routing, avoid broad proxy changes while tasks run.

## 6. Hard invariants and permission boundaries

HOLDOUT=LOCKED; B2=FROZEN; S9=DEFAULT_OFF; F2-B=CLOSED; TRADE_MODE=DISABLED; TRADE_API_KEY=NOT_CONFIGURED; M_global=34; DSR_INCREMENT=+15.

No live trade, trade key, order route, Holdout access, further outcome-bearing trial, registry promotion, Stage 2B activation, service mutation, deployment, or external provider operation is authorized by this status document. Obtain the exact applicable Owner grant.

## 7. Evidence and conflict resolution

- PROJECT_STATE records detailed status; ACTIVE_QUEUE records only open tasks; RESEARCH_REGISTRY governs research eligibility; DECISION_LOG preserves append-only history.
- Keep DIRECTLY_INSPECTED, REPRODUCED_OFFLINE, WORKER_REPORTED, SUPPLIED_QA_RECEIPT, INHERITED_EVIDENCE, PROPOSED, and NOT_VERIFIED distinct.
- Do not transfer acceptance across candidates or revisions. Verify exact HEAD, write set, seal, executed model family, and independent reviewer.
- Historical snapshots and receipts remain in docs/archive and the evidence store; this file summarizes, not replaces, immutable evidence.
