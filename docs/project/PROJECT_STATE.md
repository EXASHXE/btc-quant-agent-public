# QUANT v1.0 — Project State

**Last runtime snapshot:** 2026-12-06 10:04-10:07 UTC (direct source, manifest, config, service metadata and journal counts)
**Planning/source-worktree overlay:** 2026-12-08 morning sync; see Section 33.
**Status:** Last documented installed baseline v1.5.1 `fae80a2`; V6 R4 real send verified (6/6 Feishu ACKs), phone visual review and native interactions pending. S1-R2 and S2-R2 delivered, independent QA pending. FLOW #30 closed with no strategy change; Crowding #31 remains a prospective shadow candidate only. M_global=31; DSR computability is conditional. See Section 33.

This is the single source of truth for current project status. It is not an execution grant.

## 1. Product baseline

QUANT is a personal, local, noncommercial quantitative decision-support system, not an autonomous trading bot.

- Default universe: BTCUSDT, ETHUSDT, SOLUSDT; opt-in five-symbol preset adds HYPEUSDT and LINKUSDT. Live expansion remains subject to preflight and Owner authorization.
- Intended timeframe stack: 1D background → 4H regime → 1H setup → 15m trigger → 5m/quote actionability.
- Client direction: Feishu bot, deterministic cards, and human-origin interactions. PWA/native app work is deferred.
- Frozen B2 is the preserved deterministic decision baseline. No profitability or Alpha claim is accepted.

## 2. Accepted release and deployment state

- RC3 release source commit: c6d0ea8b79ba14b13a182a03164a2505e0239e27.
- RC3 release manifest SHA-256: 2ea3f781d09448cfa72875ce087fbd569055491ca8ca2aa823d6ce33416db638.
- Historical RC3 distributions reported 1.0.0rc3; current installed distributions report 1.1.0.dev0. RC3 remains a preserved rollback reference.
- M2 A2-I TXN-LITE: accepted as ACCEPTED_M2_RC3_INSTALLED_STOPPED_NOT_RUNTIME_PROVEN. Apply changed exactly five managed files; RC2 was preserved; rollback was NOT_ATTEMPTED. Execution evidence seal: a05066761d3dbcf8d4b7e6addb416d9b1ad45e62300d9566ec875835fac8f408 (9/9).
- M3 Option A: separately Owner-authorized lean startup and Controller closeout accepted as ready for Gate B preparation; RELEASE_MANIFEST placement and B01 proof-tier alignment were deferred to Gate B preparation. At M3, the live 39-GET scan had not run and PREFLIGHT_RADAR remained READ_ONLY_OFFLINE_PREFLIGHT / STAGE4A_DRY, and in-process RC3 runtime remains RUNTIME_UNVERIFIED.
- A2-R-LITE Phase 2: accepted only as an isolated temporary-profile plugin load/registration smoke test. It does not prove production handlers, Feishu connectivity, provider calls, or recurring service behavior.

## 3. Research state

F2-B has one completed DEV-only single-use blind-count event. Its accepted interpretation is BLIND_INSUFFICIENT_POWER / INCONCLUSIVE, not evidence of strategy efficacy.

- M_global=19; DSR increment = 0.
- Zero forward outcome prices read and zero forward outcomes materialized were reported.
- No candidate was promoted.
- Holdout remains locked.
- No additional F2-B invocation, new outcome-based trial, or Holdout access is permitted by the current baseline.

## 4. Personal MVP planning baseline

The Owner accepted the historical personal MVP planning cut; Sol accepted bounded specification corrections LB-F01–LB-F05. Later Owner Roadmap V2.1 supersedes this historical planning scope for future packages; the table below remains a record of the RC3 cut, not the new development scope.

| Disposition | Scope |
|---|---|
| KEEP | quant_transport; quant_core with frozen B2 and Radar V2; quant_agent_bridge for Card A, query, feedback, manual journal and split-role passthroughs; native Hermes quant-s5 with QUANT_S5_RUNTIME_PROBE unarmed; manual s6-radar CLI |
| FREEZE off the MVP path | S9; Layer 2; Proactive AI/Card B; quant_research; background quant-s6-radar timers |
| RETIRE from the operational plan / RC4+ | P2-H custom harness; unbuilt A2-R ctypes correlator; quant-s5-analysis.* timer/stub |

Under LB-F01, do not edit RC3 code or physically remove manifest-verified files, including quant_research and run_analysis.py. The module catalog retains the complete RC3 inventory.

## 5. Current gates

| Gate | State | Boundary |
|---|---|---|
| M2 installation | CLOSED | Installed-stopped scope only |
| M3 Option A startup | CLOSED | Startup accepted; in-process runtime unverified |
| G-03 reliability | STOP-TIMEOUT CORRECTED / OTHER WARNINGS OPEN | Wave 2 prep accepted under QA-RECEIPT-NEON-W2-HOST-PREP-G03-20261201; 240s stop timeout confirmed in prior Wave 3 QA without restart. Other warnings not reverified. |
| Lean Gate B | CLOSED_FOR_WAVE_I_PROGRESSION_BY_OWNER_WAIVER | Owner waiver OWNER-WAIVER-W3-LB06-LB07-20261201T084824Z permits progression; LB-06/LB-07 are waived, not independently accepted or relabeled PASS. |
| Gate C | DEFERRED TO OPTIONAL PHASE 2 / UNAUTHORIZED / NOT RUN | Twelve recurrence/stability scenarios; separate Owner decision and grant |
| PRIVATE_USER_DATA | DEFAULT LOCKED / BOUNDED PROBES | Prior core FRESH and G1 Step 1 open-order success. G1 Step 2 individual routes returned SYNC_COMPLETE; the aggregate PARTIAL_OR_FAIL was reconciled as a probe enum mismatch. Temporary grants removed per receipts. Standing activation and complete protection/history attribution remain unverified. |
| TRADE | DISABLED | No order route or automated execution |
| S9 | DEFAULT_OFF | No production strategy activation |
| Proactive AI / Card B | DISABLED IN ACCEPTED RUNTIME | G0 offline candidate retains default-off integration. P1-B component drill is not scheduled production wiring, true inbound Feishu, or authority to activate. |
| HOLDOUT | LOCKED | No access |

M3 closeout resolved the authorization provenance of the earlier unexpected Gateway-start observation and closed G-01/G-02. G-03 stop-timeout work is reconciled; remaining warnings are not closed. G-04 and separate operating authorizations remain binding. No systemd/unit/config remediation is authorized by this status record.

## 6. Wave 3 Lean Gate B closure and Owner waiver

The Wave 3 execution bundle remains historical evidence: specification 2/2, preparation 4/4, execution 9/9. The execution seal is e11923c9297bcf77d468d514b3f8d9a8e362206f4e18a80ed49d2cac1bf1138c. Sol independently accepted LB-01–LB-05 within bounded evidence scope under QA-RECEIPT-SOL-W3-LEAN-GATE-B-EXEC-20261201; LB-06/LB-07 remained HOLD. The 08:00Z CLOCK_UNCERTAIN run failed closed (1 GET, weight 1); the separately authorized 08:15Z run completed (39 GETs, weight 54, retry=0, 3/3 genuine NO_SETUP cards, 3/3 sealed replay matches and provider acknowledgments). Both grants were revoked. Owner visual attestation is not independent visual observation. Outstanding issues: missing Hermes tool/NOTE/readback proof, feedback redaction, decision.sqlite mode 0644 vs 0600, and separate proxy-diagnostic authorization accounting.

At 2026-12-01 08:48:24 UTC, the Owner issued OWNER-WAIVER-W3-LB06-LB07-20261201T084824Z and authorized direct progression into Wave I Package I-1 offline development. This closes Wave 3 as a progression gate only. It does not convert LB-06/LB-07 into technical PASS, independent QA acceptance, recipient-display proof, or permission for another scan, Feishu send, journal write, service action, or Gate C execution.

## 7. Wave I — v1.1 offline development and consolidation

Isolated branch feat/v1.1-realtime-intel, initialized from frozen RC3 archive SHA-256 79ab4fcf412e656a07bfacedf155082d0ac73a9653336f6453356bd8c70197b8. Local baseline 770a4f201f99f23d30874c040dda1b650751473f. RC3 remains the production baseline.

Accountable Controller: Neon WEB. Existing T3 Codex thread, requested gpt-6.2-sol High, R5 Ordinary. Executed model for runs 2–5 UNKNOWN in provider telemetry. No duplicate dispatch or steer.

| Package | Offline Worker delivery | Final source revision | Python 3.12 editable / wheel | Seal SHA-256 / verified payload count |
|---|---|---|---|---|
| I-1 monitoring, Keep-Alive, event bus | Run 2 completed 09:42:14 UTC | b88baea0d992f5a6e37a77f2aece28a4c154910a | 936/936 each | 2674aa486966ad68f096daeb86aad2289231d0a6110ac4b9e17a4f8a94f61082 (13/13) |
| I-2 event-driven advisory gate | Run 3 completed 10:35:49 UTC | 0ee6db1976b4bf1d7d5710516c78505295f67fc7 | 970/970 each | 5953a9217b8495eb18f611f3ffc922664db0603294e4b13d56032007bac4d5a9 (21/21) |
| I-3 read-only account context | Run 4 completed 11:37:43 UTC | 6f9783ec5f9b49e8ba181f2d3868fcc405a77e4b | 1018/1018 each | beabb47b21347929838661bada7d963637778a4dad86d9947761eaac408cf868 (39/39) |

DIRECTLY_INSPECTED: T3 terminal handoffs, commit lineage and 73/73 evidence payload checks. Test counts are sealed WORKER_REPORTED results, not a new independent pytest reproduction. The initial I-1 63 PASS / 55 FAIL attempt and later 139/139 targeted recovery remain historical. The 09:10:49 UTC Owner scratch exception is synthetic-test-only. I-2 and I-3 offline progression grants are referenced in their task prompts at 10:06:52 and 10:54:24 UTC respectively; original WEB approval transcripts not separately authenticated in this sync.

### Delivered offline capability

- I-1: configurable universe, per-symbol isolation/budget, scan-scoped proxy TLS reuse, safe/off scheduler templates, retention, durable SQLite CandidateEventV1 event bus with deduplication/cooldown/TTL/capacity; frozen AccountContextV1 interface.
- I-2: event leasing and pre-call quota accounting, fixture-based EventAdvisoryV1 generation/verification, deterministic Card A preservation and separate verified Card B composition. No live provider adapter acceptance or actual Feishu delivery. Advisory outcome versus external delivery state separated in the Wave I consolidated fix.
- I-3: three signed GET-only account routes tested over synthetic loopback HTTPS, normalizer, 0600 cache with freshness TTL, account provider and default-locked runner wiring. No real credentials, live account permission verification, account reads or trade actions.
- Broader Feishu journal-write UX, strategy onboarding and unified release packaging are not established by these handoffs; remain pending product scope.

### Wave I consolidated closeout

The two earlier Neon progression receipts and Sol conditional cross-review remain historical evidence. The Owner declared Wave I closed for progression into Wave II at 12:30 UTC. This does not establish a deployed release.

Consolidated task WAVE-I-CONSOLIDATED-FIX-AND-CLOSEOUT-20261201: T3 run 5 COMPLETED at 12:17:04 UTC. Final source ff20718107b0dbf049d677659dee507923a1436a on feat/v1.1-realtime-intel. Worker reports 1019/1019 Python 3.12 tests in each editable and wheel install, 0 failed/skipped/non-loopback attempts. Preserve the initial wheel pre-collection scratch failure; final wheel pass followed fresh synthetic scratch. Four distributions and internal dependency pins updated to 1.1.0.dev0; seven reviewed source pins restored; advisory_status=VERIFIED and delivery_status=NOT_SENT for verified dry runs; task scratch removed. No new test reproduction or dedicated run-5 seal was located in this sync.

## 8. Wave II — architecture baseline and II-A delivery

Joint architecture baseline QA-SOL-WAVE-II-PRAGMATIC-FINAL-20261201 (R01–R04 converged, referenced by the dispatched task). Personal Pragmatic Mode retains core safety and causal-research rails while avoiding institutional ceremony. Four-package boundaries and native Hermes remain controlling.

- Task: WAVE-II-A-RUNTIME-SCORECARD-AND-LAYER2-BRIDGE-20261201.
- Owner approval reference: 2026-12-01 12:38:42 UTC in the Neon WEB session, as recorded in the task prompt; original transcript not independently authenticated here.
- Accountable Controller and opposite-family Worker reviewer: Neon WEB. Codex requested GPT-6.2 Sol High; executed model GPT-6.2 Sol directly reported by T3. R5 Ordinary.
- T3 requested 12:39:39 UTC, started 12:39:45 UTC, completed 13:18:49 UTC. Worker disposition READY_FOR_INDEPENDENT_QA.
- Branch feat/v1.2-wave2-a from ff20718107b0dbf049d677659dee507923a1436a to a780bbe596ce321ab99bc56febbfbabfd4bb7161. DIRECTLY_INSPECTED: clean current tree, no configured Git remotes, 20 changed files (1916 insertions, 178 deletions), all four distribution versions still 1.1.0.dev0. Wave II/v1.2 denotes development scope, not a published version.
- DIRECTLY_INSPECTED: zero source diff from the imported RC3 baseline for engine_v1.py, model.py, risk_v1.py, strategy_v1.py, strategy_b2_adapter.py and clock.py; monitoring_contracts.py unchanged across II-A. No full source audit or independent pytest rerun in this documentation sync.

| Area | II-A offline delivered scope |
|---|---|
| CollectionPlanner | Per-symbol/timeframe finalized-bar watermark planning, bounded gap repair and full-window fallback; reused candles bound to durable receipts. Worker reports warm-cache fixture scan 39 to 27 GETs and B2 replay with rolling cache removed. Full-plan budget reservation retained, actual usage debited. Not a live performance measurement. |
| Transport | Durable single-proxy scan-boundary circuit breaker/backoff; no multi-proxy rotation; retry=0 and 5000 ms clock guard retained. |
| Prospective scorecard | 0600 SQLite, exactly two physical tables for eligible prospective signals/outcomes and separately reconciled actual trades. Capture before cooldown/capacity/ranking/LLM filtering; immutable signal facts, causal completion semantics; MFE/MAE observations are not realized profit. |
| Runtime telemetry | Bounded local per-cycle metrics, default retention 512, request weight/latency/cache/breaker/event-depth/LLM/delivery/resource fields. |
| Account context | Existing AccountContextV1 retained; new AccountRiskSnapshotV1 and PositionSnapshotV1 for single-asset margin mode; missing fills, realized PnL and protective orders not fabricated. |
| Layer 2 bridge | Live-capable foreground refresh CLI plus synthetic loopback tests; exactly three approved signed GET routes for account, balance and positionRisk; default locked; no real credential reads or live requests reported. |

Worker final dual-mode Python 3.12 gate: 1039/1039 PASS per mode, 0 failed, 0 skipped, 0 non-loopback attempts. First full gate had six protected-path failures due to a temporary Git marker; preserve that reported failure and the later isolated successful runs as distinct results. No dedicated II-A SHA256SUMS bundle or independent QA/Controller closeout receipt located in the inspected evidence store at this checkpoint. Counts remain WORKER_REPORTED, not independently reproduced or seal-verified here.

Layer 2 live activation remains distinct from implementation: the dedicated expiring QUANT_LAYER2_LIVE_READONLY_APPROVAL_V1 grant must be valid, unrevoked and bind host/route/credential/CA/profile/universe/TTL; credentials are owner-private outside Git. No grant contents, real secrets or account data were read. The exact approval and current activation status were not verified; do not infer permission from the bridge or from this status record. Roadmap V2.1 now records the Owner data-disclosure decision for sanitized non-private business data; actual provider use still requires applicable operating authorization.

## 9. Roadmap V2.1 and delivered Layer 2 fix

[PRODUCT_ROADMAP](PRODUCT_ROADMAP.md) is the canonical Owner product baseline, superseding conflicting earlier peer recommendations. The current conversation explicitly records default/hard-ceiling per-trade risk 2%/4%, portfolio 6%/10%, Card A fallback on model failure, critical alerts bypassing the model, sanitized non-private business data disclosure and R01–R04.

Owner first foreground read-only probe (USER_SUPPLIED) reported TLS, CA pinning, clock guard and HMAC signing succeeded before DECODED_PAYLOAD_TOO_LARGE. This was the pre-fix probe.

Task PKG-L2-LIVE-FIX-20261201; Owner approval reference 13:50:47 UTC in Neon WEB, as recorded by dispatched task (original WEB transcript not independently authenticated). DIRECTLY_INSPECTED T3 existing II-A Codex thread, run 2 requested 13:51:29 UTC, started 13:51:34 UTC, completed 13:55:32 UTC. Requested gpt-6.2-sol, executed model UNKNOWN. Neon accountable Controller. Worker disposition READY_FOR_INDEPENDENT_QA.

DIRECTLY_INSPECTED final source HEAD a795203a616bfe336546fba8c50f0625a640d41a on feat/v1.2-wave2-a, clean tree, no configured remotes. Diff from II-A a780bbe comprises four files: account_context.py, layer2.py, test_s6_dependencies.py and test_w2a_layer2_live_bridge.py (126 insertions, 9 deletions). Frozen B2 kernels, adapter, clock.py and monitoring_contracts.py have zero diff from II-A.

WORKER_REPORTED: all three Layer 2 signed GET routes have 4 MiB decoded and wire caps, Layer 1 limits unchanged; 400-symbol synthetic gzip regression covers off-universe exposure/counts, bounded secret-free cache, rejection at 4 MiB plus one byte. Python 3.12 focused gate 74 passed, 0 failed, 0 skipped, 0 non-loopback attempts. No real credentials or live calls reported by the Worker.

Neon WEB independently issued ACCEPTED_WITH_BOUNDED_SCOPE under QA-RECEIPT-NEON-PKG-L2-LIVE-FIX-20261201 (SUPPLIED_QA_RECEIPT). The Owner subsequently reported `{"layer2": "FRESH"}` from a foreground read-only probe (USER_SUPPLIED). The attestation covers that probe. P1-B has a separate verification scope.

## 10. Wave II-B1, II-B2, II-C and B1 integration QA

Prior DIRECTLY_INSPECTED checkpoint at II-C found a clean tree, zero remotes, contiguous ancestry from the L2 fix through B1/B2/C, and frozen B2 kernels/adapter, monitoring_contracts.py and clock.py unchanged from a795203. All 17 B1/B2/C handoff manifest payload hashes matched at that checkpoint. The updated dispositions use the supplied QA references. Full-suite totals are reported per Python 3.12 install mode. Neon reproduced the targeted tests shown below.

| Package / Worker | Source revision and branch | Editable / wheel passes | Evidence manifest SHA-256 / payloads | Independent QA |
|---|---|---|---|---|
| PKG-II-B1 / AGY-B | `4ac46a50817611a3d89fe4729771d7580a2de515`, `feat/v1.2-wave2-b1` | 1,052 / 1,052 | f00d9c4479fdcc048b8a05696d65e18718cf6ea68d353d0ce30c6dda4d8f8391 (5/5) | Sol WEB HOLD_CORRECTIONS_REQUIRED (F01–F06), QA-RECEIPT-SOL-PKG-II-B1-20261202, retained as a historical receipt for this revision |
| PKG-II-B2 / Codex Sol | `272ee55b0d1ba0d32e9629710eaf91913515d825`, `feat/v1.2-wave2-b2` | 1,061 / 1,061 | 098dee2626ac5e5089d55f6fd389634520a7b350b688385d72ead6b7215c3ded (6/6) | Neon WEB ACCEPTED_OFFLINE, QA-RECEIPT-NEON-PKG-II-B2-20261201, 9/9 targeted reproduced |
| PKG-II-C strategy core / Codex Sol | `dccb047f3d4ffd5dfe2a22de22bd960fc4d7aa3b`, `feat/v1.2-wave2-c` | 1,072 / 1,072 | 19a288e9f731ed2ad500311a9cb4c54f17b490b52a215e9b8685fd6b512ebcfe (6/6) | Neon WEB ACCEPTED_OFFLINE, QA-RECEIPT-NEON-PKG-II-C-20261202, 10/10 targeted reproduced |
| PKG-II-FIX-B1-INTEGRATION / Codex Sol | `766489c76ac86679d90ca128cbf32aa6248c0ba3`, `feat/v1.2-wave2-fix` | 1,091 / 1,091 | See supplied QA reference | Neon WEB ACCEPTED_OFFLINE, QA-RECEIPT-NEON-PKG-II-FIX-20261202, 25/25 targeted reproduced. Sol WEB F01/F02 static recheck and F03 offline wiring confirmed; residual F04–F06 recheck remains open. |

B1: WAVE-II-PKG-IIB1-TRIAGE-SIZING-LLM-GUARDIAN-20261201-R2, AGY-B requested Gemini 4 Neon High, executed model/effort UNKNOWN. Delivered hard admission/soft ranking and pre-filter recording, portfolio Fixed-R with all-position scope, EventAdvisoryV2 zero/fast/strong routing and numeric binding, fixture backend, Owner deterministic fallback and critical-alert bypass, normal/Algo GET-only open orders and REST Guardian with PROTECTION_UNKNOWN. B1 logs have identical pass-marker payloads without summary footers. The Sol WEB HOLD followed QA-REQ-NEON-TO-SOL-PKG-II-B1-20261202 and applies to the original B1 revision.

B2: WAVE-II-PKG-IIB2-DAILY-USE-MVP-20261201, Codex requested gpt-6.2-sol High, executed model/effort UNKNOWN. Durable episode watchlist independent of Event Bus TTL; opt-in quant-s5-daily-use companion using native Hermes registry; authenticated synthetic ingress, journal, bounded memory, GET-only userTrades/income/allOrders history and separate exchange/manual/prospective reconciliation. Historical Algo orders not delivered in B2. Saturated same-millisecond pages halt without advancing cursor. Neon receipt QA-RECEIPT-NEON-PKG-II-B2-20261201, SHA-256 078472498f515fdb054a535fa257b29d27a905d5dc057b4f16a29d71a7442672, independently reports targeted 9/9 reproduced offline and full suite via Worker logs. Live history, gateway, provider and deployment excluded.

C: WAVE-II-PKG-IIC-MULTI-STRATEGY-20261202, Codex requested gpt-6.2-sol High, executed model/effort UNKNOWN. Owner scope recorded in task prompt at 2026-12-01T16:04:56Z (2026-12-02 local): strategy core only. Static FactorSpecV1/FactorRegistryV1, causal finalized-grid/warmup/freshness validation, RegimeRouter/RegimeRoute with two distinct confirmed closes and NO_ELIGIBLE_STRATEGY, S9 shadow-only SWEEP_RECLAIM_SHADOW_V1 and SQUEEZE_OI_SHADOW_V1, B2-only rollback/replay control and idempotent shadow scorecard observations. Subsequent visible finalized 5m bars only; no shadow-to-actual-trade linking or net-return claim. First editable attempt 1068 passed/4 failed (three permission-test umask mismatches, one catalog assertion); final sealed 1072 per mode, zero failed/skipped/non-loopback reported. Existing Radar supplies a single uncertified OI snapshot: Squeeze+OI abstains on that feed; certified OI history is offline tested only. Historical synthetic S9 no-op replay requires original catalog checkout. The Owner deferred macro/sentiment IntelligenceEventV1, intelligence reports and WS Sentinel. Future WS consideration depends on a measured REST gap. No live LLM/Feishu/Binance calls, production activation, Holdout/F2-B runs or strategy promotion reported in B1/B2/C.

II-FIX closes F01–F06 within Neon WEB offline acceptance, including default-off wiring in `run_radar.py`. Sol subsequently confirmed F01/F02 statically and F03 offline wiring; residual F04–F06 recheck is not independently completed by Sol. P1-B later exercised live components, not the production loop.

## 11. Historical parallel P1 authorization checkpoint (superseded by section 12 and ACTIVE_QUEUE)

1. Following Neon WEB's II-FIX acceptance, the Owner authorized parallel P1 execution in Neon WEB at 2026-12-01T17:22:01Z / 2026-12-02T01:22:01+08:00, as supplied in the task authorization. P1-A (`PKG-P1-DOCS-SYNC-20261202`) closes the canonical documentation commit and hands it to Neon WEB for independent QA.
2. P1-B (`PKG-P1-LIVE-E2E-ACCEPTANCE-20261202`) is the separate AGY verification task for live read-only account access, a real native Hermes LLM provider and interactive Feishu end-to-end behavior under its applicable grants. `TRADE=DISABLED`, `HOLDOUT=LOCKED`, `S9=DEFAULT_OFF`. Production release, recurring operation and DAILY_USE_READY require their own evidence and acceptance.
3. Sol WEB F01–F06 confirmation and independent II-A closure remain unverified at this checkpoint. Use the [ACTIVE_QUEUE](ACTIVE_QUEUE.md) for P1 scope and review gates.
4. Certified causal OI history, deferred macro/sentiment intelligence and reports, WS Sentinel and historical Algo order coverage remain subject to separate decisions. Wave III/IV remain deferred until stable daily use.

No auto-dispatch. This record grants no live API calls, credential access, service changes, research, trade, deployment or publication.

## 12. G0 Wave II Consolidation, G1 Live Route Probes & G4 Design (2026-12-02 UTC)

Following P1-A docs sync (`5d86e401`), P1-B component-level live E2E acceptance (`PASS` across live public market scan, live 3-route RO `FRESH`, native Hermes LLM `verify_advisory_v2`, and two outbound Feishu acknowledgements with isolated interaction handlers — not actual inbound callback or sustained daily-use proof), the 11-capability architecture audit (`QA-RECEIPT-NEON-PKG-ARCH-AUDIT-20261202`), and the multi-regime shadow strategy suite (`4d48c8b`, `1110/1110` dual-mode, `QA-RECEIPT-NEON-PKG-STRATEGY-REGIME-SUITE-20261202`), Codex Sol delivered disjoint P0 hardening (`66386ff`, `1122/1122`, `QA-RECEIPT-NEON-PKG-P0-HARDENING-20261202`) and P1 architectural simplification (`de0648f`, `1115/1115`, `QA-RECEIPT-NEON-PKG-P1-ARCH-20261202`).

- **G0 Consolidated Candidate (`69bd108be79dfbf51566efb6211d85f09c5356f1`, `feat/v1.2-consolidated`):** Clean two-parent merge of P0 (`66386ff`) and P1 (`de0648f`) with reconciled `test_s6_dependencies.py` pins, `0` bytes diff on frozen B2 kernels / `monitoring_contracts.py` / `clock.py`, `0` remotes, and `1127/1127` Python 3.12 editable & wheel PASS (`WORKER_REPORTED`, 5/5 `SHA256SUMS` OK). Neon WEB independently reproduced 25/25 targeted pin/P0/P1 tests (`REPRODUCED_OFFLINE`) and issued `ACCEPTED_OFFLINE` under `QA-RECEIPT-NEON-PKG-V12-CONSOLIDATED-20261202` (SHA-256 `e26d43f232bc33f2d0e3605ad5c1a8a8b91362d251d49816f04dfd52737de6e8`).
- **Sol WEB Consolidated Co-Audit (`QA-RECEIPT-SOL-WAVE-II-CONSOLIDATED-20261202`):** Co-audited by Neon WEB (`CONCUR_WITH_TIMELINE_UPDATES`); Sol confirmed offline closure of B1 `F01`/`F02` and `F03` offline wiring, while keeping G0–G5 gates controlling for integrated release and daily-use certification.
- **G1 Bounded Live Layer 2 Probes (sealed receipt inspection, not a new live observation):** Step 1 initial receipt at 03:02:35Z records FAIL_BLOCKED / CA_BUNDLE_PIN_MISMATCH. R2 at 03:08:06Z records both open-order sources OK (4,677 ms), account FRESH and Guardian evaluation on a flat account. Step 2 at 03:12:25Z reports all three history routes SYNC_COMPLETE, one page each, BTCUSDT 24h, but the aggregate history_routes.verdict is PARTIAL_OR_FAIL. The 03:27 snapshot held overall G1 acceptance pending reconciliation. The subsequent reconciliation is recorded below. Negative checks blocked unapproved routes locally; cleanup reports temporary approvals/directories removed and original approval unchanged. Dedicated static CA pin preparation, official route semantics, live nonzero protection, complete history attribution and standing grants remain separate. Step 1 manifest 4d4bd2d37d263314d25642860a723145802c4abfd17f9aacf4c5cd77693aeafa (2/2); Step 2 manifest 969d6f8703a52f2a3e9ed6e6ea9a39fde4b59612b93d2c046106fe2bf06164c1 (1/1).
- **G4 Scientific Design:** PKG-G4-CERTIFIED-OI-PREREG-DESIGN-20261202 was WORKER_DELIVERED at the 03:27 snapshot. Design pinned to 69bd108be79dfbf51566efb6211d85f09c5356f1; requested Codex Sol High, executed provider model/effort UNKNOWN. Three report payloads 3/3 verified, manifest 041ebb1572b7e49cd76e5ccb0db75db862e7e97ce14bf9ea5f95eac9e0074da4. CERTIFIED_OI_PROVENANCE_SPEC.md proposes existing rolling receipts with zero extra planned GETs, a 5m minimum visibility lag and independently verified units/timestamps/availability. SHADOW_VS_B2_PREREGISTRATION_PROTOCOL.md proposes 104 weeks, six hypotheses in three router-defined strata, common economic replay, Holm/DSR/power/stress/censoring rules. Design only: no trial, data acquisition, outcome access, strategy promotion, registry mutation or implementation authorization. Neon subsequently accepted the design. The Owner preregistration decision remains pending.

## 13. Current consolidated boundary and next engineering gate

At the 11:27 local documentation inspection, the development checkout is clean at 69bd108be79dfbf51566efb6211d85f09c5356f1 (tree 70f994f27b816a616f3a78a5b64dd7facef1e7ff, parents 66386ff260c7ce4ba591b35da9577a71c98f052b and de0648f30451e4fb4772ee3f50272570f5b8185b). Frozen seven paths have zero diff versus a795203. Consolidation seal e2966d18acdd681fd04c304b1e8edd1ed5dc81e409ec56630c681b35a45438c8 (5/5), P0 seal and receipt verified, G0 Neon detached receipt verified. G0 supersedes the previous integrated-candidate HOLD only for offline scope. No new test execution in this docs synchronization.

The accepted maturity audit at 766489c classified 5 L3, 4 L2, 2 L0 and 0 L4. P0/P1/G0 add functionality but do not automatically re-rate daily-use readiness. P1-B evidence was a genuine NO_SETUP scan plus synthetic opportunity, flat account, one native model drill, two outbound acknowledgements and isolated inbound handler checks. G2 delivered the native production path with offline verification. G3 must qualify recurrence and actual human interaction. P0.2–P0.4 operating gaps are not closed by the offline P0 branch. G4 design QA is complete and empirical execution remains gated. See ACTIVE_QUEUE for live task status, not this historical ledger.

TRADE=DISABLED; HOLDOUT=LOCKED; S9=DEFAULT_OFF; F2-B closed; M_global=19; DSR increment=0. No deployment, additional live calls, service mutation, strategy qualification or follow-on dispatch is granted by this synchronization.

## 13. Path A closeout and active Path B (2026-12-02 UTC)

- **G4 design QA.** Neon WEB issued `QA-RECEIPT-NEON-PKG-G4-DESIGN-20261202`, `ACCEPTED_DESIGN_ONLY` (SHA-256 `92f8a261a853e2a9bcdaa50a74f701fd00a12ee31550aebad6d4b8cca5d59d3d`). `M_global=19`, DSR increment 0, and `HOLDOUT=LOCKED`. Four non-blocking pre-enrollment notes remain: N1 choose the 3- or 5-symbol universe and verify added-symbol evidence availability, N2 verify the 44-bar router warm-up and causal execution tape, N3 preserve the fail-closed rule for insufficient effective sample size in the compression stratum, and N4 verify venue wire timestamp and unit semantics under a separate canary grant.
- **G1 Step 2 read-only reconciliation.** `RECON-NEON-PKG-G1-STEP2-20261202` records `RECONCILED_PROBE_SCRIPT_ENUM_MISMATCH` (SHA-256 `6c0f63e8da1e01837ee55ba547cca6a069f05b988a3dc0700c35ac3334495129`). The inline probe checked `EXCHANGE_HISTORY_AVAILABLE` while `exchange_history.py:279` returns `SYNC_COMPLETE`. All three history routes returned `SYNC_COMPLETE`. The original aggregate `PARTIAL_OR_FAIL` receipt remains immutable (SHA-256 `c849d5d1ab5944fda0dfb7f1db208682464275364b61a6267e745c94c1c44f0e`). Static CA pinning and natural nonzero-position protection remain open for G1 closeout.
- **G2 native daily-use runtime and 5-symbol expansion.** Neon WEB issued `QA-RECEIPT-NEON-PKG-G2-NATIVE-5SYM-20261202`, `ACCEPTED_OFFLINE` (SHA-256 `d0d8b866437ad1ddddc9a99074da90e718dc6a307c497ab1a1d85b6fc80d24dd`). The development branch `feat/v1.2-consolidated` fast-forwarded from `69bd108be79dfbf51566efb6211d85f09c5356f1` to `d90b7810df097a39dc425a5d24f03acacb1c028b`, with a clean tree, zero remotes and a zero-byte diff on all seven frozen paths versus `a795203a`. The Worker reported Python 3.12 PASS at 1137/1137 in each of editable and wheel modes. Neon independently reproduced 85/85 targeted tests offline. `release_manifest.json` SHA-256 is `bcabf900b6c5b57c8b0dcfc9f44ac96bde64ab55395add79935cef9411fabaf8`. BTC/ETH/SOL remains the 39-GET default. The 63-GET BTC/ETH/SOL/HYPE/LINK preset is opt-in. All new services and timers, Layer 2, Proactive AI, and S9 are `DEFAULT_OFF`. `TRADE=DISABLED`.
- **Path B.** `PKG-G3-STATIC-CA-5SYM-PREFLIGHT-PLAN-20261202` is `OWNER_AUTHORIZED / RUNNING` on AGY-B for the offline static CA and preflight runbook and G3 planning, with Sol WEB as opposite-family QA. Live preflight and operational qualification require separate authorization.

## 14. G4 Certified OI, G2.5 Daily-Use UX & Host Installed-Stopped Checkpoint (2026-12-02 UTC)

- **G4 Certified OI Offline Implementation (`PKG-G4-CERTIFIED-OI-OFFLINE-IMPL-20261202`):** Codex Sol delivered `20b265133e0f53160dd7729d06af458e3cc30aa3` (11 files, `certified_oi.py`, `oi_publication.py`, 5 fail-closed diagnostic codes, 0 incremental GETs, scorecard provenance checks, 1056/1056 dual-mode default testpaths). Neon WEB independently reproduced 145/145 targeted tests including `test_run_radar.py`, verified 0-byte diff on 7 frozen paths vs `a795203a`, and issued `ACCEPTED_OFFLINE` (`QA-RECEIPT-NEON-PKG-G4-OI-IMPL-20261202`, SHA-256 `2a998532b802b17935df3c894d8eaab62c43f85fc1dbcdc8b2c3321d0e2c42f3`). Fast-forwarded into `feat/v1.2-consolidated`.
- **Sol QA on G3 Plan & Owner Pragmatic Triage:** Sol WEB issued `HOLD_CORRECTIONS_REQUIRED` (`QA-RECEIPT-SOL-PKG-G3-PLAN-20261202`, G3-F01..F06) on AGY-B Path B. Under Personal Pragmatic Mode, the Owner accepted the practical engineering gaps (standing read-only TTL, cross-consumer config alignment, real Feishu round-trip check) and declined over-defensive enterprise ceremony.
- **G2.5 Daily-Use UX (`PKG-G25-DAILY-USE-UX-20261202`):** Codex Sol delivered `a26b1b7105bf86413a376cf3b7bee1d252baab4c` (365-day standing read-only Layer 2 & V2 recurrence TTL with `revoked: true` kill-switch, idempotent `bootstrap_daily_use.py` static ASCII `0600` CA & automatic hash alignment, `run_feishu_ingress.py` `CONFIG_RELOAD_REQUIRED` guard, 1158/1158 dual-mode including all 99 Radar tests, `release_manifest.json` `1049e7ff3dc1a124b1284436963aba571cd5f2b02423b94bb8020b949ce75444`). Neon WEB issued `ACCEPTED_OFFLINE` (`QA-RECEIPT-NEON-PKG-G25-DAILY-USE-UX-20261202`, SHA-256 `80cfccf724ab5020219112eb64c14d10ac7132e2ca0722f493dc0c1d97b5e174`) and fast-forwarded `feat/v1.2-consolidated` to `a26b1b71`.
- **Host Installation (Owner-Authorized, Installed-Stopped):** Four `1.1.0.dev0` wheels from `a26b1b71`, seven `0600` managed scripts, and verified `RELEASE_MANIFEST.json` (`1049e7ff...`) installed cleanly on the host with prior RC3 scripts backed up, all SQLite state/credentials preserved, `quant doctor` & `verify_runtime_release()` PASS, and 0 active systemd timers. No live network calls, credential disclosure, S9 activation, Holdout access, or trading occurred (`TRADE=DISABLED`, `HOLDOUT=LOCKED`, `S9=DEFAULT_OFF`, `M_global=19`, `DSR increment=0`).

## 15. v1.3 Wave 1 and scientific planning checkpoint (2026-12-02 UTC)

**Direct observation at 10:46 UTC:** development checkout clean at `a26b1b7105bf86413a376cf3b7bee1d252baab4c` on feat/v1.2-consolidated. The four installed distribution METADATA files report 1.1.0.dev0. Hermes gateway is active/running; quant-s6-radar.timer, quant-s6-guardian.timer and quant-s6-feishu-ingress.service are not found. This is not in-process release verification or proof of all possible scheduler paths. Historical installed-stopped receipt and RC3 backup remain evidence; no new activation.

- **Joint roadmap:** `QA-RECEIPT-NEON-PROPOSAL-G4R-V2-20261202` CONCUR_WITH_AMENDMENTS, detached seal verified. Owner adopted the three-track Wave 1 on 09:18:57 UTC per task handoffs. Preserve B2 as frozen control/rollback; distinguish ENGINEERING_QUALIFIED, ADVISORY_ELIGIBLE, ECONOMICALLY_QUALIFIED. Unvalidated personal advisory requires an explicit separate active policy and visible economic status; no automatic S9 or trade activation. Study 1 (existing intraday G4 design) remains unchanged; Study 2 multi-horizon protocol is separate, with at least 120h purge/embargo and execution delay accounted for.
- **Track 1 Engine Core:** `dc19a9f385d674f5a7148ff330878e4171ce6ed8`, Neon receipt `QA-RECEIPT-NEON-PKG-V13-W1-ENGINE-CORE-20261202`, ACCEPTED_OFFLINE; 65 targeted independently reproduced, 4/4 evidence payloads and detached receipt verified. Manifest bb58b12c3e9864c9bd71865bdb5feaae3601199a64b336755b45953b6b56e990. Per-frame warm-up 1D=64, 4H=96, 1H=168, 15m=64, 5m=64; nominal 3-symbol 39 GET/57 weight and 5-symbol 63 GET/93 weight under pinned assumptions. The 168 hourly bars add one weight per symbol, correcting earlier zero-weight planning. Exact 32-bar B2 adapter slice preserves card replay; B2 dependency code fingerprint changes because admission changes, so S9 selection/release pins require reconciliation. Four-dimensional Router V2, three sparse admission rules, 5-symbol INTRADAY (4-12h), SWING_SHORT (24-48h), SWING_MEDIUM (72-120h) discovery; ENGINEERING_QUALIFIED / UNVALIDATED only. V1 preserved. Seven frozen paths unchanged per receipt; full legacy weight regression deferred. Track 1 acceptance is receipt-based; its checkout was not independently re-opened in this sync.
- **Track 2 Risk and Card R2:** isolated `a3c536217220179da48af17eb79860b575925cb8`, original Sol HOLD_CORRECTIONS_REQUIRED receipt retained by reference. Owner authorized T2-F01..F04 fixes 10:22:22 UTC per task contract. Worker reports pending NORMAL/ALGO exposure and active advisory reservations, latest lifecycle precedence, trusted Owner/candidate-bound metadata, non-aborting NO_SETUP disposition; 30 focused and 95 affected regressions PASS. 4/4 R2 evidence seal verified, manifest 972a8ecadbb0da33461dff6d64d09af9988e50083a0d11c1027afbebe22f51d6. WORKER_DELIVERED / SOL_INDEPENDENT_REVIEW_PENDING, not accepted.
- **Track 3 Research Replay R2:** isolated `f0561a5a676df6721bcd61b0a14a8c34b99a82db`, original Sol HOLD_CORRECTIONS_REQUIRED retained by reference. Owner authorized T3-F01..F04 fixes 10:22:22 UTC per task contract. Worker reports ValidationPlan partition/window/identity binding, BAR_MODELED_REPLAY disclosure (not observed-cost qualification), compatible attribution comparisons, fixed 96h Donchian+ATR identity and common-horizon attribution; 123 research tests PASS. 6/6 R2 evidence seal verified, manifest 914312c556fd5cd874c47dc97b3dde888188a5f0dc3cfdedfa5f4d64410b5e45. WORKER_DELIVERED / SOL_INDEPENDENT_REVIEW_PENDING, not accepted.
- **SCI-01:** `PKG-V13-SCI01-ALPHA-RESEARCH-20261202`, Owner authorization 10:38:48 UTC and Neon XHigh routing 10:45:22 UTC per sealed task prompt. AGY-B / Sol independent QA, R5 Light, report-only alpha mechanism audit and prioritized experiment plan. Prompt seal verified; no deliverables observed and actual dispatch/execution telemetry not verified. ARCH-01 deferred until v1.3 daily use. No real-data access, trial, backtest or registry mutation authorized.
- **Next gate:** Sol independently review both R2 candidates; preserve each R1 receipt and exact revision. Only after acceptance and exact Owner authorization may Wave 2 consolidate all three tracks, reconcile shared source pins and legacy budget assertions, verify full dual-mode suites including Radar, prove B2 parity and unified candidate/risk/delivery path, and create release/rollback manifest. No current merge or release authorization inferred from planning. G3 plan prior HOLD and pragmatic Owner triage retained; rebase preflight/budget/grant instructions against the chosen release. G2.5 supports up to 365-day revocable live read-only/recurrence grants, not a standing grant itself.

TRADE=DISABLED; HOLDOUT=LOCKED; S9=DEFAULT_OFF; M_global=19; DSR increment=0; F2-B closed. No economic qualification or live five-symbol/Guardian/Feishu readiness claim.

## 16. v1.3 integrated release and live observation checkpoint (2026-12-02 UTC)

**Direct observation at 14:33 UTC:** clean main development checkout `feat/v1.2-consolidated@e447fa74fc82957c12659892e8c0b9c19779de36`; all seven frozen paths have no diff versus a795203a. Four installed distribution METADATA files report 1.3.0. Hermes gateway active/running. Radar and Guardian systemd timers loaded, enabled and active/waiting; last triggers 14:30:15 and 14:33:00 UTC respectively. Both corresponding oneshot services reported Result=success and ExecMainStatus=0 when inspected, not proof of all component checks. Named quant-s6-feishu-ingress.service not found; other ingress paths and actual callback delivery not established. Prior installed-stopped state is historical. No credential, private account, raw runtime log, or live approval content read during this documentation sync; activation grant/recipient/policy details require separately authorized review.

- **Wave 2 integrated release:** Owner Wave 2 task authorized 11:00:18 UTC per sealed task; Sol W1 combined review QA-RECEIPT-SOL-V13-W1-T2-T3-R2-20261202 supplied by that task, standalone receipt not present in inspected evidence. Track 3 R2 accepted scoped BAR_MODELED_REPLAY; Track 2 residual T2-F01-R2 and T2-F03-R2 resolved in integrated revision (conservative reservation retention and authoritative qualification/geometry content binding). Neon QA-RECEIPT-NEON-PKG-V13-W2-UNIFIED-TAKEOVER-AND-RELEASE-20261202 ACCEPTED_OFFLINE at e447fa74: 65 targeted reproduced, Worker 1215/1215 each editable and wheel including 99 Radar cases. Manifest 0017120526bdc24f6da7de566466c8892f73245c1330a8cf75b5c84e0472b701 6/6 verified; detached Neon receipt verified; release manifest a2909aa4dcca6c7b5bd4dfcfaf7554aa7307770df0f42862102fe6d8cc5ee8f7. Default-off unified horizon advisory path and exact B2 32-bar slice retained. Installed version and timer state observed directly; no new in-process byte verification by this sync.
- **SCI-01:** sealed reports 5/5, manifest a13aa6792b37166d040d62dd6d551e9c7e84601b99f3e4e26a88a413b6de3eff. ACCEPTED_DESIGN_ONLY per prior committed docs and EXP-0 Owner task referencing QA-RECEIPT-SOL-PKG-V13-SCI01-20261202 (standalone receipt bytes not available here). No outcomes, trials or economic qualification.
- **EXP-0:** PKG-V13-SCI-EXP0-DESIGN-AND-FUNNEL-20261202, Owner authorization 14:06:57 UTC per sealed task; Codex Sol High, Neon independent QA. WORKER_DELIVERED / QA_PENDING; 3/3 seal b9a6c047cd2a94e9f3833235b28f11072153ff465e5053d0297686b2a3e25af5. Reports specify pre-execution manifest/partition authority, entry/exit equivalence, outcome-free funnel versus blinded execution tallies, proposed eight slots/15 Holm tests, separate 104-week Study 2 and fidelity gates. Not a locked protocol or permission to run trials. Study 1 unchanged. Actual partitions, trusted source/runner keys, immutable identities and observed-cost tape remain open.
- **ARCH-01:** PKG-V13-ARCH01-SYSTEM-SIMPLIFICATION-20261202, Owner authorization 14:06:57 UTC per sealed task, Codex Astra XHigh / Neon independent QA, R5 Light. WORKER_DELIVERED / QA_PENDING; 3/3 seal d1288ab8edead889c48be4583517e5952ffe7fb5355526529dff8b5aa8815e61. Worker proposes three reversible changes: reuse verified publication within one horizon acquisition, unify nominal-plan accounting, distinguish no-work ticks in telemetry. No refactor authorized by delivery.
- **Early operational observations (Worker-reported, not reproduced here):** ARCH-01 sample 13:40-14:15:45 UTC: two successful five-symbol runs at 14:00/14:15 used 63 GET/93 weight and 48 GET/73 weight, 18.693s/14.927s; warm reuse 2260/2280 bars. Guardian 9 failed start jobs of 35 completed starts, cause unknown. EXP-0 cohort publications 7/9/10 and failed attempt 8, 15 B2 NO_SETUP cards, no per-scan deployed-commit attestation. Sampled LLM calls zero; actual V2 horizon firing, real model reply, Feishu ack and human inbound round trip NOT_VERIFIED. Radar exit success does not imply horizon delivery success. These limited samples do not establish typical latency, root cause, or G3 qualification.
- **Next:** independently review ARCH-01 and EXP-0; prioritize Guardian reliability and bounded read-only delivery/funnel observability, without duplicating the live scheduler or broadening grants. G3 remains an operational qualification goal; record missing natural cases honestly. Reconcile active policy and activation evidence separately. No automatic implementation, empirical run, restart or new grant.

TRADE=DISABLED; HOLDOUT=LOCKED; S9=DEFAULT_OFF; M_global=19; DSR increment=0; F2-B closed (inherited governance). No new economic qualification. G5 remains deferred.

## 17. Overnight engineering and qualification checkpoint (2026-12-03 UTC+08:00)

**Direct host/repository metadata at 01:56 UTC:** main development branch feat/v1.2-consolidated remains clean at e447fa74fc82957c12659892e8c0b9c19779de36. Four installed distributions still report 1.3.0. Hermes gateway active; Radar and Guardian timers loaded/enabled/active-waiting, last triggered at 01:55:15 and 01:56:00 UTC. Both oneshot services returned Result=success and ExecMainStatus=0 in this snapshot. Named Feishu ingress service not found. This does not establish current capture/delivery success rates, active grants or actual model/Feishu round trips. No raw logs, credentials or account state read. Existing v1.3 Wave 2 offline acceptance remains the installed baseline; no candidate promotion.

### Isolated engineering lanes and evidence

The following task handoffs and seals were read and verified, not independently reproduced by this documentation sync. Earlier report design QA dispositions for ARCH-01/EXP-0 and limited component acceptances are referenced by subsequent Owner task contracts; standalone reviewer receipts were not present in the inspected directories. Preserve those distinctions and the original failed test logs.

| Lane | Candidate / actual result | Evidence SHA256SUMS |
|---|---|---|
| ARCH-SIMPLIFY | d0d8110ab0959401b0144c153d58178a8d377312; eight-file change, 205 passed / 4 failed (reviewed pin drift); limited acceptance supplied by consolidation task | 593d69f0f61aed12d43fe6ea1028152d75d641f45c2d1253bffafac6be23b334 (4/4) |
| SCI-EXP0-IMPL | 7c0496f0b3e84c1d7b26d4da3f57cdcca6739a39; signed admission, VerifiedTape, exit contract and funnel; 48 new tests pass, combined 68 passed / 2 failed (unsigned equivalence and pins); limited offline acceptance supplied | a816dca2417db4cc0f00897eb2d7ff32e986cfddf4ff41ae45b4e4961fa4e2d3 (4/4) |
| CONSOLIDATE-ARCH-EXP0 | afbf62d9debbe8e8a1c9224eca1225903438be08; two parents above, 14 imported paths plus 2 reconciliation test files; full gate HOLD | cb15c5ba6b41f4d9b5d48b569c46adc7251e257c040ed178072d9c9051eb2098 (17/17) |
| T1-WSL-DUALMODE-QUAL | Same-SHA target afbf62d9; sealed first-run preflight HOLD, no tests/manifest; main e447fa74 remains protected | 316677e6a8a7775c5717c9b910ecc5bd1eb03f590a9773f0ff5577ec5bb309e5 (4/4 at observation) |
| GUARDIAN-DIAG-RO | e447fa74 read-only report, Sol QA assigned; historical and recent capture/delivery failure samples | 065633218ad60a94c8115da766a0037ed8e2dbb91d91d9bf09270d27a1daf9dd (5/5) |
| GUARDIAN-P0-FIX | Worker-reported temporary metadata commit 2dc7373febfd938e2b037546cffaf6c09133eb1d; linked branch still e447fa74, five modified files; 136 passed / 3 failed, all 22 new regressions pass; HOLD / review required | d4455cfd183541f7f960c0d4a320992871a7e144d30b7c89d5cdc5990161ebb6 (3/3) |
| CLIENT-01 unified Feishu/Hermes | 606621d55fe9e65e477d664eb3fac78c4a241d60; 11 files; 77 targeted + 117 affected passes, pin audit 9 passed / 1 failed; Sol independent QA pending | f1abf5f8e35a4da604b0dd74fb091ff005f81b558b91bb4e9a9a7f7035cbec79 (10/10) |
| SCI-EXP0A causal adapter prep | afb55ac1fd9016ea39af3f3664a2101b09bbb6bc, sole parent 7c0496f; synthetic-only two additions; final 15 passed incl. 12 new cases; Neon QA pending | 4533ef2ea7ab13306952efc4bc799c8de142b75555c1345d59804c6412dcba93 (5/5) |
| v1.4 strategy onboarding prep | cb47a0e47ada7e6d772a0eea78858bfc3e23ec51; two additions, 22 targeted synthetic passes; Neon QA pending | 38eab62eb7b23af920f0f50359873a54f1cd3bea9b08b764fd0b381e9a773d3b (5/5) |

### Release gate and operational reliability

- **Consolidation HOLD:** 1,215 baseline nodes retained plus 74 new (1,289 total), editable 1,078 passed / 211 failed, zero skipped. Worker reports sandbox fixture root was inside a Git checkout and loopback denied; these contaminate the gate but do not prove all failures environmental. Wheel and manifest unrun. Source pins 10/10, EXP-0 48/48, legacy replay 12/12 in failed editable run; seven frozen paths unchanged per handoff. Proposed v1.3.1 is a candidate label only; actual package metadata remains 1.3.0. Native WSL T1 first preflight rejected inconsistent contract assertion requiring both protected checkouts at candidate SHA while main must stay at base. Clarify target=afbf62d9, main=e447fa74 with no main update; preserve preflight evidence, obtain explicit clarification/authorization for recovery and use verified outside-Git scratch with loopback and non-loopback guard. Do not rerun or move main to satisfy the incorrect condition.
- **Guardian read-only diagnosis:** Worker reports historical 9/35 failures (13:41-14:15 UTC Dec 2) and later 5/34 completed failures (17:00-17:35 UTC Dec 2, one in progress). All 14 recorded critical deliveries NOT_SENT. Same GUARDIAN_ACCOUNT_UNAVAILABLE / LAYER2_CAPTURE_FAILED signature; transient transport/proxy/TLS hypothesis, precise exception/route and sink failure reason NOT_VERIFIED. Historical snapshot deletion on capture failure can starve sizing. No current success rate inferred from a single healthy oneshot.
- **Guardian P0 fix:** Worker reports sanitized step/route error classification, pinned TLS reuse without retrying sent GETs, fail-closed pending capture and historical retention, revocation/sticky halt clearing, bounded sink diagnostics and cache schema v2. Existing v1-only reader rejects migrated v2; preserve rollback/backup plan. Two legacy TLS assertions and one reviewed-source pin test fail; no authorized reconciliation in that task. Candidate commit is reported in temporary Git metadata, not linked branch HEAD; confirm durable custody and exact diff under separate authorization before integration. No deployment. Treat this as P0 because missing protection alerts and unavailable sizing affect safety.
- **CLIENT-01:** offline premium JSON 2.0 unified card, exact decimals, truthful unavailable values, collapsed details, dual-card fallback, opt-in update and authenticated callback seam, native loopback Runs contract. Separate update outbox, monotonic revisions, ambiguity/terminal guards. Production mode remains unchanged; runtime integration, Core ATR/exit-fraction interface, shared pins, real Feishu update/callback and Hermes endpoint verification open. Synthetic/demo receipts are not production proof.
- **EXP0A / onboarding:** causal 4H grid, receipt-time bounds, denominator conservation, price-only Stage 2A, absent L2 liquidity and certified OI explicitly unknown; unsupported B2/Sweep predicates not fabricated. Separate real DEV projection and Part B authorization; no trials. Onboarding validates static spec/catalog, factor/window fit, horizon, exits, risk and qualification; zero production onboarding touchpoints eliminated, no new strategy registration/activation. Its v1.4 label is not a release.
- **Next gate order:** Guardian P0 scope/QA and native WSL T1 qualification recovery are highest priority; Sol reviews CLIENT-01 and Guardian diagnostic, Neon reviews Codex EXP0A/onboarding and Guardian fix/consolidation. Any merge, release, installation, real canary, DEV projection or empirical admission requires exact separate Owner grant. G3 and genuine human delivery remain open. No automatic retry or dispatch.

TRADE=DISABLED; HOLDOUT=LOCKED; S9=DEFAULT_OFF; F2-B=CLOSED; M_global=19; DSR increment=0 (inherited governance). No protected research data accessed or new empirical trial claimed. G5 deferred.

## 18. Science-first v1.4 and A/B/C integration checkpoint (2026-12-03 05:12 UTC)

**Directly inspected:** main development checkout remains clean at e447fa74fc82957c12659892e8c0b9c19779de36, four installed distributions 1.3.0. Hermes active/running, Radar and Guardian timers enabled/active, last triggers 05:10:15 and 05:12:00 UTC. Radar oneshot success; Guardian oneshot activating at inspection, not an exit or capture result. Named Feishu ingress service not found. No new deployment or actual delivery proof inferred. All seven frozen paths unchanged in inspected commits afbf62d9, 016582e, 2dc7373, a59cf916, afb55ac1 and cb47a0e4.

### A/B/C engineering gates (supersede section 17 current dispositions)

- **A / T1 same-SHA native WSL recovery:** target afbf62d9debbe8e8a1c9224eca1225903438be08, protected main e447fa74 unchanged. Run 2 sealed 4/4, manifest a54c4c5fa1d0a12da17f6512b7f55f2ab3118038d5ee6db5e26a8e4aa560ced8. Final full logs directly inspected: editable 1289 passed in 685.28s; wheel 1289 passed in 693.45s; no failed/errors/skipped in final runs; Worker reports zero non-loopback marker, native loopback bind PASS and JUnit counts match. Release manifest generation and verification SHA-256 f1c634092e8278ea8af27e0ee5bc80f857f4e2bce330d53b589696d50afb2970. Earlier sandbox 1078/211 and T1 Run 1 preflight HOLD retained; preliminary 1190-node run with historical fixture errors and interrupted preliminary wheel run also retained. Do not describe all attempts as green. Final QA remains Controller-owned; the later SCI-02A sealed task names afbf62d9 accepted (supplied acceptance, standalone receipt unavailable here). Main not fast-forwarded, no installed v1.3.1.
- **B / Guardian P0:** linked target branch now points to 2dc7373febfd938e2b037546cffaf6c09133eb1d with sole parent e447fa74. Updated sealed handoff records authorized import of identical temporary commit, clean tree and zero remotes; commit custody issue resolved at branch level. Updated seal e074f1110d4c3bbb894abb1a9e2d6ea1474f8bc88a3eef4a2b9bafa59161d48e (3/3 verified); historical seal and handoff state remain recorded in section 17. Full focused gate unchanged 136 pass / 3 fail, 22 new regressions pass; legacy TLS taxonomy assertions and pin reconciliation open. Do not infer full acceptance or operational remediation. v2 cache rollback compatibility remains required.
- **C / CLIENT-01:** prior Bridge 606621d5 ACCEPTED_OFFLINE_SCOPED and admitted to C per sealed C task quoting QA-RECEIPT-SOL-CLIENT01-OFFLINE-20261203, 77 targeted independently reproduced (supplied receipt reference, no standalone bytes here). Runtime integration candidate a59cf916851ea77edea172eef0b5923081cfc2e2, sole parent 606621d5, 23 changed files, sealed 11/11 at 0699600a63e813a6c7f4dd274babde011badf6c4f98a12137c234b45fec9caf9. Worker reports 141 targeted + 125 affected + 99 Radar + 8 pin/AST passes (373 total), 2 source-pin failures, 12 deselections, additional port-8642 suite excluded. Not full dual-mode qualification. C fixes leverage formatting and adds causal ATR sidecar, typed opportunity view, V4 opt-in wiring, 4H all-symbol overview, distinct summary/update stores, revision-bound callbacks, native Runs loopback contract. Production DUAL_CARD unchanged; live PATCH, ingress, port 8642 and model replies NOT_VERIFIED. Sol independent QA pending. A/C run_radar semantic reconciliation of unified delivery and summary errors plus shared pins/manifest are deferred to authorized integration; no A/B merge in C.

### Science-first convergence and SCI-02 Round 1

The three sealed SCI-02 contracts cite Owner authorization under CONVERGENCE-SOL-NEON-V14-SCIENCE-FIRST-20261203. The full joint planning text and standalone peer receipt are not in the inspected local evidence; preserve the contract-supported requirements below and do not reconstruct unobserved amendments. Prompt seals verified; execution/session telemetry and final deliveries not observed at 05:12 UTC.

| Lane | Base and requested route | Scope / admission |
|---|---|---|
| SCI-02A causal funnel/router | 016582e7724aff763f77e9da012bbd4b0c0778ae, parents afbf62d9 and afb55ac1; Codex Sol max, Neon QA | Synthetic VerifiedTape-to-publication adapter, full grid and receipt bounds, ER predicate/confirmation lag, pre-veto diagnostic without threshold change, explicit attrition/unsupported states and normative C-F02 disposition contract. Research leaf only. |
| SCI-02B mechanism and Study 2 lock | afbf62d9 read-only; AGY-A Neon XHigh, Sol QA | R5 Light, report-only, empty repo writes. Mechanism critique, fixed 8-slot/15-Holm design and margins, DEV feasibility vs prospective power, exact trial accounting, finite stopping/decision matrix. |
| SCI-02C exit/cost/portfolio | afbf62d9; Codex Sol max, Neon QA | Synthetic common-entry/exit and native 96h vs controlled 48h/120h comparison, settlement and cost semantics, paired-entry integrity, occupancy and synchronized portfolio panels. Reuse existing replay engine. |

EXP0A afb55ac1 is accepted for SCI-02A ancestry per sealed task and merge commit (standalone Neon receipt not observed). Onboarding cb47a0e4 remains a separate static preparation candidate; no new receipt inspected. SCI-02A/C exclusive research write sets are disjoint, common EXP0 tests/pins read-only; B writes reports only. No reverse Core/Radar dependency on Research. Requested max is a routing request, actual provider model/effort UNKNOWN absent telemetry. No new empirical trial or threshold tuning.

**Scientific decision constraints per SCI-02B contract:** preserve Study 1 and Sweep EXP-3 identity unless amended before outcomes; Stage 2A DEV/WF BAR_MODELED_REPLAY screening separate from Stage 2B prospective confirmation. Reconcile +0.05R absolute/+0.02R incremental margins against +0.20R/+0.17R alternatives, eight slots/15 Holm tests, variance-scaled n_eff=562 at SD=1R, arm-specific complete-fill/valid-pair floors and fold activity. Prior 365d cadence figures TREND 2.0%, SWING_SHORT 4, SWING_MEDIUM 6, SWEEP_RECLAIM 125 are supplied in the task, not independently reproduced here. No outcome access before feasibility/admission. Proposed +3 original EXP-1 arms only upon separately authorized Gate R3 enrollment; no current count change. Seven-calendar-day one-wave time box and Guardian emergency A+B escalation criterion (>10% verified failure rate or live protection blind spot) are planning requirements, not automatic release authority.

**Next:** review B/C and three SCI-02 outputs when delivered, reconcile final scientific protocol and finite decision rule, maintain separate R1 synthetic/report-only, any future causal coverage and empirical admission decisions. FINAL-INTEGRATION-ABC-SCI is a future gate, not authorized by this documentation update; emergency A+B route still requires release evidence and Owner decision. Keep main and installed runtime unchanged until valid release approval. G3 not qualified; actual Guardian protection and live Feishu/LLM path remain open.

TRADE=DISABLED; HOLDOUT=LOCKED; S9=DEFAULT_OFF; F2-B=CLOSED; M_global=19; DSR increment=0. No trial enrollment, live mutation, merge, deployment or new dispatch performed by this synchronization.

## 19. Three-wave strategy-line planning and branch checkpoint (2026-12-03 08:14 UTC)

This section records the Owner-requested documentation synchronization of the Neon/GPT three-wave plan. It updates the next-step planning overlay only; it does not rewrite earlier SCI-02 receipts or grant execution authority.

**Directly inspected source state:** the protected development branch remains `feat/v1.2-consolidated@e447fa74fc82957c12659892e8c0b9c19779de36` and was clean. W1-A has an assembled two-parent merge base `a46c82cc9f41dcd107cc86306c8db63f7ace643a` (`66173ab` + `9632553`) on `feat/v1.4-sci02-dev-bridge`; the merge base is `afbf62d9`, and the two parents' changed-path sets have no intersection. W1-B has an isolated clean branch `feat/v1.4-sci02-registry-v2` at `afbf62d9`, with no new implementation commit observed. W1-C Guardian and CLIENT-01 worktrees are clean at `2dc7373` and `a59cf916` respectively.

**W1-A contract reconciliation:** the current merge delta from `afbf62d9` includes `simple_baseline.py`, which is outside the supplied W1-A exact write set; `test_v14_sci02_dev_bridge.py` is absent from the W1-A tree; and `exp0_admission.py` is present but unchanged from base. Resolve these points by an explicit contract/write-set reconciliation before W1-A implementation acceptance. Do not silently widen the write set. No project tests or QA were run during this documentation sync.

| Wave / task | Current evidence-backed disposition | Next gate |
|---|---|---|
| W1-A `PKG-V14-SCI02-DEV-BRIDGE` | BASE_ASSEMBLED at `a46c82cc`; A1/A2/A3/A5 bridge implementation and 156-test gate not verified | Reconcile exact write set; Codex Sol High/Max request; Neon independent QA |
| W1-B `PKG-V14-SCI02-REGISTRY-AND-ADDENDUM` | Isolated worktree at `afbf62d9`; no W1-B delivery commit observed | Implement ledger V2, synchronize registry policy and append R2 addendum; Sol independent QA |
| W1-C Guardian | Candidate `2dc7373`; 136 PASS / 3 FAIL reported, 22 new tests reported passing | Neon read-only audit; if exactly three legacy assertion/pin issues remain, define one bounded correction and verify v2→v1 rollback |
| W1-C CLIENT-01 | Candidate `a59cf916`; 373 PASS / 2 pin failures / 12 deselected reported | Sol independent runtime QA; any Codex patch requires a separate exact write set |
| W2-A Gate R1/R2 | PLANNED / BLOCKED | W1 acceptance plus one explicit Owner public-DEV blind authorization; zero return reads and zero trial consumption |
| W2-B ABC operations pre-integration | PLANNED / BLOCKED | W1-C Guardian and CLIENT-01 acceptance plus exact Owner integration authorization |
| W3-A EXP-1 Stage 2A | PLANNED / NOT_AUTHORIZED | W2-A feasibility pass plus separate Owner Gate R3 authorization and atomic +3 ledger reservation |
| W3-B FINAL-INTEGRATION-ABC-SCI | PLANNED / NOT_AUTHORIZED | W2-B candidate, W3-A decision or Day-7 default, full WSL dual-mode gate, manifest and final Owner release authorization |

The detailed task scope, exact write sets, model routes, gates and open contract checks are in [V14_THREE_WAVE_STRATEGY_EXECUTION_PLAN_20261203](V14_THREE_WAVE_STRATEGY_EXECUTION_PLAN_20261203.md). The seven-day hard cutoff is `2026-12-10 UTC`. Earlier SCI-02 Round 1 contracts remain predecessor evidence; do not duplicate-dispatch them alongside the consolidated W1 packages.

**Scientific and operational invariants:** `M_global=19`, DSR increment `0`, F2-B closed, `HOLDOUT=LOCKED`, `TRADE=DISABLED`, `S9=DEFAULT_OFF`. W2-A must read zero return/outcome prices and consume zero trials. W3-A may reserve `S2-EXP1-S01..S03` (+3, to `M_global=22`) only after a separate Owner Gate R3 authorization and successful atomic reservation. No strategy promotion or runtime activation is automatic.

**Documentation-sync boundary:** no task was dispatched; no source code, runtime configuration, service, timer, credential, account data, research store, Holdout, main branch or installed release was changed. No tests, empirical run, trial reservation, merge, deployment or release were performed.

## 20. W1 closure by supplied acceptance, W1.5 admission remediation and W2 Stage 0 HOLD (2026-12-03)

Direct observation at 12:14 UTC: clean protected main e447fa74fc82957c12659892e8c0b9c19779de36; installed four distributions 1.3.0. Hermes running; Radar/Guardian timers active/waiting, last triggers 12:10:15 and 12:14:00 UTC. Both oneshot services inactive/dead with Result=success and ExecMainStatus=0 at inspection. Named Feishu ingress service not found. This is a metadata snapshot, not proof of all capture/delivery, authorization, or G3 qualification. No raw account, credential or research database was opened by this sync.

| Lane | Current source and scope | Verified evidence seal / result |
|---|---|---|
| W1-A | 22c3ee75 initial delivery; F01 correction 43e77cc608d578fad010bc4821a2850ca1ad702f admits authorized DEV/WF partitions with purge/embargo and negative boundary checks | Run 1 seal 459b6954db25f7d00d883d1eb3c90cd10d0437c30b2f0bfbff6d940238f8aaa5 4/4; F01 seal d91844a882bde27febddca76b6beb640e0b683755f2efd07478805b5df10bf46 4/4; 152 Worker-reported passes in six sealed suites, not the original proposed 156 count |
| W1-B | fb26b05f initial delivery; F01-F03 correction 0dfd6935908a4875d1af700b8416ee740293b699 adds SQLite duplicate/replace guards, immutable slot/envelope/horizon policy, binding and prospective continuation constraints | Run 1 e8e6fb19d9dad533c3724f20decbfc7e2dc532ec776393a66664a47f114777be 4/4; fix ee0e41dcf9799da1920b584f297551c0d04e016f3b282bb7e1a4a39e05c4098f 4/4; 94 Worker-reported passes |
| W1.5 merge/projector | c147e39e544f481cfffcdcaf49243bdcf08dae8f merges exactly 43e77cc and 0dfd693; direct child 0afbf60bd2041c1a633a6a1b8676c7116119da05 adds DEV_ONLY SQLite projection, receipt/grace binding and signed tape path | 625c0e6b4df87910718905ebd7630dcd856b7a91d7eb9d4e71a8cfd50782f42a 4/4; 251 Worker-reported passes, inherited lint/format diagnostics disclosed |
| W2-A first authorized attempt | pinned 0afbf60, single-use OWNER-AUTH-W2-GATE-R1R2-BLINDED-DEV-20261203 consumed by Stage 0 attempt; HOLD_DATA_SCHEMA_MISMATCH | 7a5b760a0ce525affc2f2940a9fcc1fe7987651aa12876375a126daf2b7a860c 6/6; report and handoff read, audit DB only hash checked |
| W1.5B | 2772cbe04972249c84b2a6d677607cb8023da81c direct child of 0afbf60, four authorized paths, synthetic funding jitter admission correction | 12957625410238a7c4d4c76259aa81fc2bdfa910e016b4533cc78d0816189baf 4/4; 261 Worker-reported passes, independent Neon QA pending |
| W1-C Guardian | 6a0259c184adc6c2bd7ec907cd5c05c10c88e0a5 direct child of 2dc7373, two test files/three changed lines, legacy TLS expectation and reviewed source-pin reconciliation | 9a8a0f8acef347a84666007fcef1899e53cc392fe73e11c1daf7bc557ab7027d 4/4; 139/139 Worker-reported; original 136/3 seal retained, independent Neon acceptance and rollback verification remain open |
| W1-C CLIENT-01 | a59cf916 unchanged; existing runtime C delivery | 0699600a63e813a6c7f4dd274babde011badf6c4f98a12137c234b45fec9caf9 11/11; 373/2/12 reported, Sol independent QA not reverified |

Acceptance provenance: sealed W1.5 task explicitly references accepted W1-A 43e77cc and W1-B 0dfd693 (including Neon QA of the Codex W1-B correction); W2 task explicitly references QA-RECEIPT-NEON-PKG-V14-SCI02-MERGE-PROJECTOR-20261203 at 0afbf60. These are SUPPLIED_QA_RECEIPT references, not direct standalone receipt inspection. W1 initial write-set questions are historical: W1-A initial handoff reports ten authorized paths relative to a46c82cc; do not conflate inherited parent delta with the task write set. Original W1B AGY work and subsequent Codex correction have distinct QA scopes. No tests independently reproduced here.

### Actual W2 Stage 0 finding

The sealed blinded report says DEV funding failed exact UTC eight-hour slot matching: first BTCUSDT event 2023-09-01T16:00:00.001Z; 169/1266 DEV funding rows per symbol off-grid. Across the inspected envelope each of BTC/ETH/SOL has 878 affected rows, 2634 symbol-timestamp observations total, offsets +1 to +16 ms. WF1-WF6 were not projected; no signed tape admitted, no R1 funnel or R2 feasibility tally. No swing-starvation conclusion, no RH-1 structural switch. The report records outcome_prices_read=0, NON_LOOPBACK_ATTEMPTS=0, HOLDOUT=LOCKED; evidence-local ledger global_trial_count and reserved_upper_bound both 19, DSR increment 0. These are report-supported claims, not an independent protected-store audit. Stage 0 failure is not an economic or statistical result.

W1.5B allows only DEV Stage 2A funding positive settlement jitter 0..60000 ms inclusive; nominal slots for gap/coverage, actual funding event and availability timestamps preserved verbatim in signed bytes and decoded records. Reject early/excessive jitter, duplicate nominal slots, overlapping/undeclared gaps; exact-grid synthetic funding, bars and OI unchanged. Both event and availability remain below exclusive partition end. Synthetic DEV/WF1 end-to-end tested per handoff. Do not round archived timestamps, silently drop rows, infer real-data admission, or reuse the consumed W2 grant. Fresh explicit W2 authorization after independent QA is the next data gate, separate from the optional pre-outcome RH-1 rerun.

### R2 protocol and ledger corrections

Original SCI-02B seal 567aa5d158def1e142b03dcada0f1603de43a420e93899530218534278beba1f verifies 5/5. R2 addendum digest 17640268bcab6136e1f85e936dae0d703b73968a90ab58a09002177559f2fdd2 verified against its sidecar. Four branches are explicitly defined: EMERGENCY_AB_PREEMPTION, NO_STRATEGY_CHANGE, SHADOW_ONLY_RETENTION_ONLY, MINIMAL_SHADOW_IMPLEMENTATION_STAGE2B_PREP (maximum SHADOW_ONLY). Earlier missing-fourth-branch question is resolved by inspected R2 bytes. Ledger V2 storage revision 3 separates reserved_upper_bound (includes RESERVED) from global_trial_count (ACCESS_GRANTED/COMPLETED counted); authorized reservations alone do not increment the latter. Three authorized EXP-1 slots would raise the reservation upper bound to 22, then actual counted trials to 22 only on all three access transitions. No reservation or access transition occurred in W2. Preserve original Study 1 and EXP-3, two envelope bindings and no automatic promotion.

Next: independent Neon QA of W1.5B and Guardian reconciliation, Sol CLIENT-01 runtime QA; confirm v2-to-v1 rollback compatibility before release. Fresh Owner authorization for W2 blind recovery, then actual feasibility decision. W2-B operations pre-integration and W3-A Gate R3/W3-B release remain gated. Day-7 cutoff 2026-12-10 UTC retained. R4.3 balanced Codex/AGY-A/AGY-B applies to new proposals, not retroactive route changes. TRADE=DISABLED, HOLDOUT=LOCKED, S9=DEFAULT_OFF, F2-B=CLOSED, M_global=19, DSR increment=0 per sealed reports; no new live or empirical action by this sync.

## 21. Three-lane QA closure, Guardian P0 escalation, Wave 2 R2 running & TRADE-01 extension (2026-12-03 12:56 UTC)

This section supersedes Section 20's pending QA statuses and integrates Sol's stage quality audit and product extension (`PLAN-QA-SOL-NEON-V14-TRADE01-20261203`) plus CLIENT-01 independent QA (`QA-RECEIPT-SOL-PKG-V13-CLIENT01-RUNTIME-INTEGRATION-20261203`).

### Independent QA closures & active science run

| Lane | Commit / Scope | Independent QA & Status | Evidence / Key Notes |
|---|---|---|---|
| **W1.5B** Funding Jitter Admission | `2772cbe04972249c84b2a6d677607cb8023da81c` ← `0afbf60b` | **Neon WEB**: `ACCEPTED_OFFLINE_SYNTHETIC` (`QA-RECEIPT-NEON-PKG-V14-W15B-FUNDING-JITTER-20261203`) | `261/261 PASS` `REPRODUCED_OFFLINE` on Python 3.12; preserves raw `funding_time_ms`/`available_ms` verbatim for `0..60,000 ms` DEV jitter; `0` frozen/pin diff. |
| **W1-C Guardian P0** | `6a0259c184adc6c2bd7ec907cd5c05c10c88e0a5` ← `2dc7373` | **Neon WEB**: `ACCEPTED_OFFLINE_SCOPED` (`QA-RECEIPT-NEON-PKG-V13-GUARDIAN-P0-R2-20261203`) | `130/130 PASS` `REPRODUCED_OFFLINE` + `139/139` Worker; closed `G-F01` (2 `TLS_ERROR` + 2 pins) & `G-F02`; `G-F03` v2→v1 cache backup note retained. Textual merge with `CLIENT-01 a59cf916` verified `CLEAN_NO_CONFLICT`. |
| **W1-C CLIENT-01** | `a59cf916851ea77edea172eef0b5923081cfc2e2` ← `606621d5` | **Sol WEB**: `SOURCE_AND_CONTRACT_PASS / INDEPENDENT_REGRESSION_PENDING_RESOURCE_LOCK` (`QA-RECEIPT-SOL-PKG-V13-CLIENT01-RUNTIME-INTEGRATION-20261203`) | Source, AST, pure-stdlib, and 11/11 seal passed; shared R5 lock timed out at 180s (environmental, not a code regression). Three integration notes tracked: `C-INT-01` (wire `with_unified_review_buttons()` in outbound path via `TRADE-01C`), `C-INT-02` (Task A/C `_delivery_failed` reconciliation in ABC integration), `C-INT-03` (verify render vs backend rollback in combined qualification). |
| **Wave 2 R2** Gate R1+R2 Blind DEV Audit | Pinned read-only `2772cbe0`; `OWNER-AUTH-W2-R2-GATE-R1R2-BLINDED-DEV-20261203` | **RUNNING** on T3 Codex (`PKG-V14-GATE-R1R2-BLINDED-DEV-AUDIT-R2-20261203`) | As of 12:54 UTC: `4/7` partitions passed signed admission with zero schema or boundary violations (max funding offset `16 ms` verbatim). Do not treat R1/R2 as passed until completed report, anti-leakage scan and independent acceptance exist. |

### Operational Guardian P0 escalation (Sol 2-hour live systemd audit)

- Directly inspected by Sol WEB over a 2-hour window on installed `v1.3.0 e447fa74`: Radar `24/24` successful exits (`0` failures); Guardian `89/120` successful exits, `31` failures (**`25.83%`** failure rate, exceeding the agreed **`10%`** emergency decision threshold).
- Action: Elevate Guardian operational reliability to **`P0-A`**. Evaluate a bounded **`A+B` emergency release slice** (`afbf62d9` + `6a0259c1`, with v2 cache rollback verification and explicit Owner release authorization) without waiting for `EXP-1` or `TRADE-01` to finish. Science (`P0-B`) and `TRADE-01` (`P1-A`) proceed in parallel.

### Pragmatic quality governance & `TRADE-01` product extension

- **Pragmatic Governance (Adopted Prospectively):** Package-level Owner authorization (instead of per-file/per-command approval), reuse of accepted commit evidence, incremental diff review, bounded retry within an authorized offline package, and no release blocks on cosmetic formatting or unrelated host wall-clock jitter. Explicit gates remain binding for live order submission, actual trial enrollment, Holdout access, host deployment, and live trading activation.
- **`TRADE-01` (Owner-Confirmed Trading Execution):** Added to the pre-release product roadmap (`TRADE_EXECUTION_CONTRACT.md`) across the existing four packages and native Hermes: Opportunity/Position/Order Feishu cards + natural-language `TradeIntentV1` drafting + durable SQLite state machine + Binance USD-M normal & Algo order adapter + `FixtureExchange`. Release target: `TRADE_IMPLEMENTED=TRUE`, `TRADE_OFFLINE_QUALIFIED=TRUE`, **`TRADE_MODE=DISABLED`**, **`TRADE_API_KEY=NOT_CONFIGURED`**, `LIVE_TRADING=FALSE`, `AUTONOMOUS_TRADING=FALSE`.
- **Governed State Unchanged:** `TRADE=DISABLED`, `HOLDOUT=LOCKED`, `S9=DEFAULT_OFF`, `F2-B=CLOSED`, `M_global=19`, `DSR increment=0`. No new dispatch, deployment, or live mutation occurred in this documentation update.

## 22. Four-lane execution sequence (Owner-supplied 21:25 UTC+08:00 plan)

This overlay refines section 21 and the existing TRADE-01 contract, rather than adding another architecture or task family. Direct metadata at 14:00-14:01 UTC: protected main e447fa74 clean; A afbf62d9, B 6a0259c1, C a59cf916 and research 2772cbe remain on separate worktrees; four installed packages still 1.3.0; Hermes running and both Radar/Guardian timers active. The historical 31/120 Guardian failure sample is retained as previously documented Sol evidence, not remeasured in this sync. No new live delivery or protection qualification.

| Lane | Current scope | Next decision |
|---|---|---|
| P0-A emergency operations | A afbf62d9 + B 6a0259c1, both prior offline accepted scopes per section 21 | Owner package-level offline integration grant; verify v2-to-v1 cache backup/rollback and dual-mode release qualification, then separate Owner deployment decision without waiting for EXP-1 or TRADE-01 |
| P0-B science | Wave 2 R2 on 2772cbe: 5/7 partitions admitted as reported by Owner-supplied 21:25 Neon plan (earlier 4/7 documented) | Final sealed report, Neon anti-leakage/15-state conservation QA and Sol joint Gate R2 statistical convergence; no R3 result inferred |
| P1-A.1 CLIENT-01 | a59cf916; source/contract pass, regression pending shared R5 lock | Sol one targeted regression on unchanged SHA when lock is available, no code rewrite; retain C-INT-01/02/03 |
| P1-A.2 TRADE-01 | Shared interface contract exists; three disjoint offline proposals | One Owner package-level grant naming all three lanes, exact bases, write sets and reviewers; Codex High A / AGY-A High B / AGY-B High C |
| P1-B final assembly | TRADE-01-INT then FINAL-INTEGRATION-ABC-SCI-TRADE | Merge accepted ABC operations, qualified offline TRADE-01 and science decision or Day-7 NO_STRATEGY_CHANGE; reconcile pins once, full native WSL editable/wheel regression and release manifest, final Owner release decision |

Science decision: pass R2 -> separate Gate R3 authorization for S2-EXP1-S01..S03; reserve +3 capacity (upper bound 22), count only ACCESS_GRANTED/COMPLETED trials (M_global reaches 22 after all three counted access transitions). Swing starvation meeting predeclared criteria -> at most one outcome-free RH-1 structural amendment and authorized R1/R2 rerun. Insufficient evidence or 2026-12-10 UTC cutoff -> NO_STRATEGY_CHANGE for release, research may continue offline; no scientific result fabricated and no waiver of operations qualification. Keep M_global=19 as last documented count until new access evidence.

TRADE-01 A is transport/FixtureExchange (Neon QA); B deterministic planner in Core plus SQLite coordinator/contracts/store in Bridge (Sol QA); C CLIENT-01 V4 cards, C-INT-01 outbound buttons and native Hermes NL draft (Sol QA). Exact implementation paths and typed interfaces remain owned by TRADE_EXECUTION_CONTRACT. One writer per path, shared R5 heavy admission, R4.3 balanced routes. Resolve actual base ancestry and remaining interface/wiring choices in the authorized task contracts; do not add an extra ceremony phase. Preserve C-INT-02 delivery semantics in ABC and C-INT-03 rollback/render verification in combined qualification.

Final target, not current achievement: TRADE_IMPLEMENTED=TRUE, TRADE_OFFLINE_QUALIFIED=TRUE, TRADE_MODE=DISABLED, TRADE_API_KEY=NOT_CONFIGURED, LIVE_TRADING=FALSE, AUTONOMOUS_TRADING=FALSE. Real key provisioning/activation remains a separate post-release decision. No automatic strategy execution, Holdout access or new trial enrollment. R4.3 and mandatory pragmatic proportional governance apply.

Evidence limitation: the inspected R2 evidence directory contained only the task prompt and its checksum, not a sealed final report. The 5/7 figure is OWNER_SUPPLIED, not independently reproduced. Existing QA dispositions are inherited from section 21; no independent QA rerun. No A+B or TRADE-01 candidate branch was observed in the inspected worktree list. This is documentation synchronization only, not dispatch, merge, test, deployment or live authority.

## 23. Five-lane master plan and sealed W2 R2 delivery (2026-12-03 16:10 UTC inspection)

Supersedes the progress/scheduling snapshot in section 22, not historical receipts. See [Master Plan](V14_MASTER_FINAL_PLAN_20261203.md) and [SCI-03 contract](../architecture/SCI03_SWARM_EXECUTION_CONTRACT.md). Neon-supplied 14:40 UTC snapshot: 7/7 signed admissions, minimum WF stream coverage 99.983%, R1 5/7 completed, host swap pressure. This is historical supplied progress.

DIRECTLY_INSPECTED at approximately 16:10 UTC: main e447fa74 clean, research 2772cbe, Guardian 6a0259c, CLIENT a59cf916. W2 R2 report and HANDOFF now exist; SHA256SUMS 8/8 PASS, digest 825ef7c4236fc1bb087ede1ebb3e4163f6229422259ce289e6918c97c87054d2. Worker disposition INCONCLUSIVE. Report claims 7/7 admission, 408897 conserved lane decisions, WF hourly/4h Swing Short 32/5; frozen complete fills S01/S02/S03 310/21/5, RH1 310/94/37. Neon anti-leakage/conservation QA and Sol Gate R2 statistical co-review remain pending; no new R3 admission, RH1 rerun or final scientific decision inferred. Evidence-local M_global=19, upper bound 19, DSR increment=0 (report, not protected production ledger inspection).

TRADE-01B/C task contracts and detached checksums verified; branch heads remain at e447fa74/a59cf916 respectively. Both prompts cite Owner offline authority, but exact grant and T3 execution state were not independently verified; no delivery seal observed. Do not duplicate existing launches. TRADE-01A and emergency A+B delivery not observed. SCI-03 Phase A proposed only, R5 Light, 7-9 roles; Phase B optional with separate grant/accounting. Keep prior W1.5B and Guardian scoped QA and CLIENT-01 pending regression. Last directly observed operational failure sample 31/120 (25.83%) remains historical, not a new runtime measurement.

Final sequencing: P0-A emergency release independent; P0-B completed R2 QA and science decision; P0-C SCI-03 Phase A with Sol QA; P1-A CLIENT regression and TRADE-01 offline; P1-B TRADE-01-INT plus FINAL-INTEGRATION-ABC-SCI-TRADE. Day-7 cutoff 2026-12-10 UTC is a science decision deadline only. Final integration requires SCI-03 accepted decision, not a profitable model. Retain B2 if no qualified change. No new execution authorization by documentation sync.

## 24. Five-lane QA closure & P1-B final offline integration accepted (2026-12-04 12:36 UTC)

Supersedes Section 23's pending QA and integration statuses while preserving all historical receipts. All five pre-release lanes and the final offline integration candidate (`P1-B`) have closed independent opposite-family QA. Protected `main` (`quant-v1.1-dev`) remains clean and untouched at `e447fa74fc82957c12659892e8c0b9c19779de36` (v1.3.0 installed); no host deployment or live activation has occurred.

| Lane / Package | Verified Commit / Seal | Independent Opposite-Family QA | Key Verified Evidence |
|---|---|---|---|
| **P0-A** Emergency A+B (`PKG-V13-EMERGENCY-AB-SLICE-PREP-20261203`) | `4e0eb86e8a62e3650299049e7909e458b4e5dd79` (`11/11` OK; manifest `b90379a9...`) | **Neon WEB**: `ACCEPTED_OFFLINE` (`QA-RECEIPT-NEON-PKG-V13-EMERGENCY-AB-SLICE-PREP-20261203`) | `58/58` targeted `REPRODUCED_OFFLINE`; Worker `1,311/1,311` editable + wheel PASS; `G-F03` v2→v1 cache rollback proven in `ROLLBACK_PROOF.md`. |
| **P0-B** Wave 2 R2 Blind DEV Audit (`PKG-V14-GATE-R1R2-BLINDED-DEV-AUDIT-R2-20261203`) | Read-only `2772cbe0` (`8/8` OK; `825ef7c4...`) | **Neon WEB** (`ACCEPTED_BLIND_AUDIT_INCONCLUSIVE`) + **Sol WEB** (`QA-RECEIPT-SOL-R2-STATISTICAL-CONVERGENCE.md`) | **Dual-controller closed `INCONCLUSIVE / NO_STRATEGY_CHANGE` (Branch 1).** `408,897` conserved decisions, `0` leaks, `outcome_prices_read=0`; RH1 WF1–WF6 trend share `12.47%` in `[10%, 45%]`, but S03 RH1 remains `37 < 45` complete fills; `M_global=19`, `DSR_INCREMENT=0`. |
| **P0-C** `SCI-03 Phase A` 6-Role Swarm (`PKG-V14-SCI03-QUANT-STRATEGY-ML-RESEARCH-SWARM-20261203`) | Read-only `2772cbe0` (`0700/0600`; `3/3` OK; `03678ed1...`) | **Sol WEB**: `CONCUR_WITH_AMENDMENTS` (`QA-RECEIPT-SOL-SCI03-PHASE-A.md`) | 12-section report + 4 ranked preregistration proposals (`SCI03-H1..H4`, all `RESEARCH_REQUIRED`, `RELEASE_READY=NONE`); Adaptive Router V3 (`WARMUP_V3=64`), `OpportunityScoreV2`, and proportional `L1–L4` framework accepted as research deliverables with documented amendments for future Phase B / v1.5 preregistration. |
| **P1-A** `CLIENT-01` (`a59cf916`) | `a59cf916851ea77edea172eef0b5923081cfc2e2` | **Sol WEB**: `ACCEPTED_OFFLINE_SCOPED` (`QA-RECEIPT-SOL-CLIENT01.md`) | Canonical R5 heavy lock restored (`0600`, inode `467420`); Sol independently reproduced `86/86 PASS` (`7.26s`, `0` non-loopback). |
| **P1-A** `TRADE-01A / B / C R2` | `A` `967bfb34` · `B` `5eb30f1a` · `C R2` `ae6a8f17` | **Neon WEB** (`A`: `ACCEPTED_OFFLINE`, `48/48`) · **Sol WEB** (`B`: `ACCEPTED_OFFLINE_COMPONENT`, `17/17`; `C R2`: `ACCEPTED_OFFLINE_COMPONENT`, `109/109`) | `C-BLOCK-01/02/03` closed and `C-INT-01` preserved; `TRADE-01C` R1/R2 evidence dirs remediated to `0700/0600` (`6/6` & `3/3` OK); `B-INT-01` & `B-OBS-01` routed cleanly into `P1-B`. |
| **P1-B** Final Offline Integration (`PKG-V14-P1B-FINAL-INTEGRATION-ABC-SCI-TRADE-20261204`) | **`e0ed3b053ca0b6a97f651d780c586623edf4219c`** (`feat/v1.4-p1b-final-integration`; `0700/0600`; `9/9` OK; `913f1cc5...`; manifest `64fdb6d0...`) | **Neon WEB**: **`ACCEPTED_OFFLINE`** (`QA-RECEIPT-NEON-PKG-V14-P1B-FINAL-INTEGRATION-ABC-SCI-TRADE-20261204`) | Executed by Codex (`gpt-6.2-sol` high; `executedModel: gpt-6.2-sol`). Merges `4e0eb86e` + `967bfb34` + `5eb30f1a` + `ae6a8f17` (`a59cf916`); closes `B-INT-01` (`CoordinatorTradeTransportAdapter`), `B-OBS-01`, `C-INT-02/03`, 3 `TRADE-01C R2` display/over-close clarifications, and unified `test_s6_dependencies.py` pins. Neon independently reproduced `117/117 PASS` (`21.23s`, `0` non-loopback) + `0`-byte diff on 7 frozen paths, `quant-s5/__init__.py`, and Guardian `G-F03` paths; Worker full native WSL2 dual-mode `1,437/1,437` editable & `1,437/1,437` wheel PASS. |

### Current release posture & invariants

- **Offline Qualification Complete:** `TRADE_IMPLEMENTED=TRUE`, `TRADE_OFFLINE_QUALIFIED=TRUE`, `TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`, `LIVE_TRADING=FALSE`, `AUTONOMOUS_TRADING=FALSE`, `HOLDOUT=LOCKED`, `B2=FROZEN`, `S9=DEFAULT_OFF`, `F2-B=CLOSED`, `M_global=19`, `DSR_INCREMENT=0`, `HERMES=UNIQUE_HARNESS`.
- **Sol QA Bundle Reference:** `PKG-SOL-NEON-HANDOFF-QA-20261204` (`10/10` OK; manifest SHA-256 `8efc4c91cc534a7db670e5faa8538a940c7a06149cdf5186b6ec9e1fbb2c6b88`).
- **Next Valid Gate:** Separate explicit Owner release authorization for host deployment of `e0ed3b05` (with `G-F03` v1 cache backup before first Guardian write; `TRADE_MODE=DISABLED` retained on release). Future live trading / Layer 3 API-key setup and any `SCI-03 Phase B` / Gate R3 empirical access remain separate post-release Owner decisions.

## 25. v1.4 deployed baseline and v1.5 Wave 1 deliveries (2026-12-05 UTC+08:00)

This section supersedes section 24 release-pending status and older runtime/queue snapshots. Retain section 24 accepted offline evidence: P1-B Neon 117 independently reproduced, 1,437 per Worker dual-mode, R2 INCONCLUSIVE / NO_STRATEGY_CHANGE (408,897 decisions, S03 RH1 37 < 45), SCI-03 Phase A CONCUR_WITH_AMENDMENTS, CLIENT-01 and TRADE components accepted within offline scopes. No new independent QA performed in this documentation sync.

### DIRECTLY_INSPECTED deployment metadata

- Protected source main clean at e0ed3b053ca0b6a97f651d780c586623edf4219c. Installed release manifest digest 64fdb6d00780be4390b1b94b76c84206a23d5554a5486470d04d2a63944745e4; manifest head matches main, package release_version 1.3.0 retained, profile V13_MULTI_HORIZON_ADVISORY; 167/167 installed Python payloads hash match. This is the v1.4 integration release, not the old e447fa74 binary.
- Earlier 2026-12-04 runtime inspection found V2 release manifest pin mismatch and Radar exit failure. Latest recurrence manifest pin matches; Hermes gateway active/running, loopback 127.0.0.1:8642 listening, Radar/Guardian timers active/waiting; latest triggers 02:35:15 and 02:38:00 UTC+08:00, both oneshots inactive/dead with Result=success and ExecMainStatus=0. Do not confuse healthy oneshot exit with inactive scheduling.
- Current config has five symbols BTC/ETH/SOL/HYPE/LINK, event_advisory enabled v2, UNIFIED_PREMIUM_V4, four-hour summaries. Daily-use Skill and plugin files now exist. Config plugins.enabled reports rtk-rewrite and quant-s5 only; actual daily-use tool registration/activation has not been established by this inspection. Prior missing-asset/listener findings are historical; actual model-backed delivery and callback UX still need evidence.
- OPS-01 soak remains the existing active observation task. The historical 31/120 Guardian failure rate (25.83%) is not a current rate. A successful latest exit is not a comparable 2h/24h soak result or protection/delivery proof. Do not repeat the completed release installation solely because the metadata version is 1.3.0.

### Sealed offline Worker deliveries (all direct children of e0ed3b05; clean isolated worktrees)

| Package / requested route / QA | Candidate and evidence | Delivered result and next decision |
|---|---|---|
| PKG-V15-RESEARCH-FOUNDATION-20261205 / Codex High / Neon | d7c84dc9eba2c76a3df1616aeee53ac6093eb39c; 5/5 seal 133d374b9be470a69af61d6b1d153ae775a99ff867489fa10664da1650537146 | A1 friction/funding stress, Tier 3 18 bps round trip, MTM returns, effective-day DSR, SCI-EXIT-01/03 helpers; A2 causal funding and BASE/BASE_ASSET OI normalization. Worker 20 focused PASS; 208 broader PASS with one historical source-pin assertion failed on earlier run then deselected. Neon QA pending, A1/A2 split-acceptable; reconcile authorized replay pin change before integration. |
| PKG-V15-ADAPTIVE-ROUTER-CORE-20261205 / AGY-A High / Sol | 26ad71b527d380249d9d36cbbab9390b67e0033a; 4/4 seal f4ad48582c0635d51612418098dcff105d01ccf6d9f1d36d1fe44c906b1094ee | V3-Core and dedicated tests only; Worker 24 new + 10 dependency tests = 34 PASS. M-02 resolved to 64-bar requirement with insufficient-warmup abstention at live 45 1D bars; no cache change. M-03 immutable RegimeSnapshotV3 interface, stateless disjoint A-F, explicit shock cooldown, provisional liquidity telemetry only. Sol QA pending. |
| PKG-V14-CLIENT02-V4-RUNTIME-AND-VISUAL-POLISH-20261205 / AGY-B High / Sol | cb5da34f8a2dda003d118c4a552795d382ba2552; 5/5 seal c2d65af8eaf528489c89551c76ab415ebc969704eaa07c08a6061227d58181e9 | Worker 290 PASS. V4 deterministic rendering independent of AI availability; AI_DISABLED/AI_UNAVAILABLE states; mobile summary and causal 4H return with zero extra GET; three reviewed source pins reconciled. Sol QA pending; not installed. |

T3 read-only list directly observed Track A and CLIENT-02 completed (ordinal 1), configured models Sol/Neon and Codex/agy_b; Track B delivery is established by sealed handoff and Git, not independently confirmed T3 completion telemetry in this sync. Requested effort and provider-executed model must remain distinct. No Track C scoring worktree or delivery observed; verify thread/grant before a new launch. The three delivered packages occupy the three R4.3 routes; CLIENT-02 is not Track C. No new integration or deployment inferred.

### Current research and release decisions

Roadmap section 13 already includes PLAN-SOL-NEON-V15-SCIENCE-FIRST-ROADMAP-20261204 with Neon CONCUR_WITH_AMENDMENTS and REPORT-V15-SCI-EXIT-ATTRIBUTION-20261204. See roadmap section 14 for consolidated follow-up. SCI-EXIT-01/03 offline foundations are delivered in A1, not new implementation tasks; production scorecard adoption, complete coverage/episode attribution and empirical validation remain separate. SCI-EXIT-02 is proposed, not implemented/qualified. H1 requires accepted A1 plus its new versioned preregistration and Owner empirical grant; do not wait unnecessarily for unrelated B/C/CLIENT work. H2 depends on applicable A2; H3/H4 remain staged proposals. Keep V3/ScoreV2 passive until qualified. Historical support-target counterfactuals are exploratory, not evidence of positive expectancy.

Current manifest trade DISABLED; inherited accepted posture TRADE_IMPLEMENTED=TRUE, TRADE_OFFLINE_QUALIFIED=TRUE, TRADE_API_KEY=NOT_CONFIGURED, LIVE_TRADING=FALSE, AUTONOMOUS_TRADING=FALSE. B2 frozen, S9 default-off, F2-B closed, Holdout locked, M_global=19, DSR_INCREMENT=0 per accepted R2 and new synthetic handoffs; no protected ledger inspected or modified. Preserve R4.3 and proportional governance. Documentation sync only.

## 26. Current checkpoint — 2026-12-05 13:32-13:37 UTC

This section supersedes all earlier status snapshots. Older sections are retained as historical records, not current instructions.

### Production and operational boundary

- DIRECTLY_INSPECTED: protected main `787e07e43e74bca9b5a2a9629798ccfd3ffa4af7`, clean. Installed release manifest head matches; manifest SHA-256 `e396596d12a72386ef41aa1fc7b8074f1868c69679c5bbe6fa22e000ac9916e3`, distribution version 1.3.0, profile V13_MULTI_HORIZON_ADVISORY. This is the v1.4 CLIENT-02 R2 production baseline, superseding e0ed3b05. No new installed-payload hash sweep in this documentation sync.
- DIRECTLY_INSPECTED: Hermes gateway active, Radar and Guardian timers active; latest oneshots exited successfully (ExecMainStatus=0). Event advisory v2 enabled, UNIFIED_PREMIUM_V4, native_provider absent. Native AI not yet established. Do not conflate fixture verification, provider ACK or service metadata with real model calls or mobile display.
- Accepted CLIENT-03B diagnosis: 5/5 scheduled summaries ACKed in the observed December 5 UTC+8 window, 67.933-98.165s; Guardian 21/809 (2.60%) versus historical 31/120 (25.83%), different windows; worker-reported 15 TLS and 6 read timeouts. Natural nonzero position protection remains unverified.
- TRADE_IMPLEMENTED=TRUE, TRADE_OFFLINE_QUALIFIED=TRUE, TRADE_MODE=DISABLED, TRADE_API_KEY=NOT_CONFIGURED, LIVE_TRADING=FALSE, AUTONOMOUS_TRADING=FALSE; no trading activation. HERMES=UNIQUE_HARNESS.

### Accepted offline engineering inventory (not deployed)

| Lane | Immutable tip | Disposition and evidence |
|---|---|---|
| A Research Foundation | d7c84dc9 | Neon ACCEPTED_OFFLINE, 69/69 independent; cost/funding/MTM/DSR, SCI-EXIT-01/03 helpers and causal data fixes |
| B V3-Core R3 | 8cc3ffae | Sol accepted, M-03 frozen (acceptance referenced in sealed Neon CLIENT03C cross-audit); R3 seal 3/3 |
| C ScoreV2 R2 | fb467715 | Sol accepted (referenced in same sealed cross-audit), 4/4 worker seal; shadow rank only |
| Lane 2 H1/EXIT-02 | 02d2a4be -> 081d92d6 | Neon accepted preregistration, four-arm exit harness and H1-L1-PRE-01/02 patch; exact-cut pairing and signed causal DEV projector |
| Lane 3 V3 cache/telemetry R2 | 204e7ac7 | Sol ACCEPTED_OFFLINE, L3-F01 CLOSED, 18/18 independent; 64 daily bars and passive telemetry, not live |
| CLIENT-03A V5 | 54452d75 | Neon ACCEPTED_OFFLINE; four stale V4 copy assertions deferred to integration, real mobile acceptance pending |
| CLIENT-03B G1-G6 / Option B | 13f67338 | Sol OPTIONB-F01 CLOSED / ACCEPTED_OFFLINE, 167/167 independent (77.60s), 9/9 extra probes, 4/4 QA seal; original SOLUSDT broken-target exclusion retained, no real native model call |

CLIENT-03B policy: genuine pre-trigger WATCH only when pending trigger is the sole target blocker, verified B2 preview schema, positive first obstacle, matching plan/episode obstacles, directional room beyond entry band and no independent veto. FAST commentary does not change admitted=False; missing or broken geometry gets deterministic-only, zero calls. Canonical equality validates consistency, not independent upstream authentication.

### Latest scientific result: H1 S01 Stage 2A

SUPPLIED_QA_RECEIPT (sealed Neon receipt verified): QA-RECEIPT-NEON-PKG-V15-H1-S01-GATE-R3-STAGE2A-20261205, source 081d92d68f10524a15b7621f9d871970e7dc6e86, ACCEPTED_EMPIRICAL_STAGE2A / L2_FAIL / BRANCH_1_NO_STRATEGY_CHANGE. Original v1.4 R2 remains closed INCONCLUSIVE; this is the separately authorized reduced H1 family, not a reopening of that three-arm gate.

- S01 Donchian 96h L1 PASS (313 complete WF fills, BTC/ETH/SOL 105/99/109, 6/6 active folds, 100% coverage, zero censoring). S02 RH1 Swing Short 48h L1 INCONCLUSIVE (102 complete fills but only 1 exact-cut matched pair versus floor 60, 1/6 paired-active folds, 826 invalid pairs). S02 and S03 not enrolled.
- S01 WF1-WF6: n=313, sum -20.612385R, mean -0.065854R (hurdle +0.08R), n_eff=203; 0/3 positive symbols and LOSO, 3/6 positive folds, marked DD 41.561R (limit 12R), six negative stresses. DEV separate +0.062086R (n=228); bootstrap 80% lower -0.137383R, 95% upper +0.072258R. Modelled replay, not live execution. No strategy promotion.
- Trial ledger according to Neon direct audit: counted 20, S01 RESERVED -> ACCESS_GRANTED -> COMPLETED; M_global=20, cumulative DSR_INCREMENT=+1 relative to prior 19 baseline. Zero S02/S03 rows, zero Holdout reads. No new outcome access or trial in this documentation sync. Registry eligibility unchanged, economic_status=UNVALIDATED. HOLDOUT=LOCKED, B2=FROZEN, S9=DEFAULT_OFF, F2-B=CLOSED. H4 Donchian-dependent ranker condition not met.

### Active integration and next gate

DIRECTLY_INSPECTED T3: PKG-V15-STAGE2-CONSOLIDATED-INTEGRATION-20261205 RUNNING, AGY-B (requested gemini-4-neon); Sol independent QA after delivery. Base 787e07e; five exact tips 081d92d6, 204e7ac7, fb467715, 54452d75, 13f67338. Integrate once; reconcile source pins, stale 45-to-64 cache assertions and four legacy V4 copy assertions. Contract requires full phase02 editable regression and combined v1.5 wheel-mode regression, seven frozen paths unchanged. No final SHA or QA inferred. Do not duplicate task. Neon joint planning receipt RECEIPT-NEON-SOL-V15-CLIENT03C-NATIVE-AI-ADVISORY-20261205 concurs with simplified single integration and one separately authorized bounded release/canary/plugin switch; no automatic dispatch. H2, alternative S02 pairing design and SCI-EXIT-02 outcome study remain separate research decisions, not authorized by this sync.

### Stage 2 consolidated delivery update (2026-12-05 14:58 UTC)

This update supersedes the running status immediately above; earlier receipts remain historical. DIRECTLY_INSPECTED T3: PKG-V15-STAGE2-CONSOLIDATED-INTEGRATION-20261205 completed on AGY-B, ordinal 1, provider-reported executedModel gemini-4-neon-high. Final candidate `d054f95b03c60369fdcbb0753c7a7cf57381b327`, branch feat/v1.5-stage2-consolidated, clean. All five exact accepted tips are ancestors. Seven frozen paths and configs/research_registry.json have zero diff versus 787e07e; git diff --check passes. Installed manifest still binds 787e07e, version 1.3.0; no v1.5 deployment observed. Worker evidence directory 0700, files 0600, 3/3 SHA256SUMS PASS, manifest digest `fe85da42e1f81c20d10e8f47d253ccc375b293e3ba6684d336acf1da745dab78`.

WORKER_REPORTED: 1,227 phase02 editable tests passed (11m11s) and 281 combined v1.5 wheel-mode tests passed (1m39s), zero failures/errors and zero non-loopback attempts. The sealed logs show progress reaching 100%, wheel imports from site-packages; final count/timing comes from HANDOFF, not an independent rerun. Wheel coverage is targeted, not full phase02. No textual merge conflicts; semantic integration changed _v5_ai_line in feishu_card.py at 829d1db to render deterministic-only correctly. Final reconciliation commit changes six test files (source pins, 45-to-64 cache expectations, V5 labels including G6). Independent Sol integrated QA is next: verify these changes and preservation of Option B, delivery identity, V5, B2, source pins, cache/telemetry, research and wheel provenance. No new acceptance, authorization or dispatch by this documentation update.

H1 scientific conclusion and current M_global=20, cumulative DSR_INCREMENT=+1 unchanged; this sync and engineering integration consume zero new trials. Do not repeat S01 or enroll S02/S03 under the closed decision. H2, SCI-EXIT-02 and revised S02 research design remain separate proposed work. After integrated QA, a separately authorized bounded release/canary/plugin switch remains the next product gate.

## 27. Current checkpoint — 2026-12-06 10:04-10:07 UTC

Supersedes previous status snapshots. This is documentation reconciliation, not a new QA receipt or execution grant.

### Production and runtime
- DIRECTLY_INSPECTED: local production main and installed manifest head both fae80a266c15dbded0f439388b8273a397c98755 (product v1.5.1; distributions 1.3.0; profile V13_MULTI_HORIZON_ADVISORY). Worktree clean; manifest digest 9b4f5a5b0cb2e1e7e01e65ae5e71101c32bced6a2eb12c0dd9cd405bcc20effc. All seven Frozen B2 paths unchanged vs 787e07e. Hermes active/running; Radar and Guardian timers active/waiting; latest oneshot exits successful. Event advisory v2 enabled, native_provider=gemini, model_requested=gemini-4-hydrogen, render mode UNIFIED_PREMIUM_V4 (compatibility identifier, actual V5.1 renderer).
- DIRECTLY_INSPECTED journal service-manager message counts after 01:22 UTC through the snapshot: Radar 104 starts, 102 successful deactivations, 2 failure messages; Guardian 524 starts, 517 successful deactivations, 7 failure messages. These are aggregate journal events, not reconciled invocation or business delivery counts. Investigate failures within OPS observation; no claim of zero failures or completed soak.
- Stage 2 d054f95 accepted offline by Sol on Dec 5: 5/5 ancestors, 7/7 frozen files, independent 122 wheel tests and 160/160 source parity, Worker 1227 editable / 281 wheel. Receipt QA-RECEIPT-SOL-PKG-V15-STAGE2-CONSOLIDATED-INTEGRATION-20261205 (conversation receipt). Worker seal fe85da42e1f81c20d10e8f47d253ccc375b293e3ba6684d336acf1da745dab78.
- Sealed release Worker handoff: d054f95 installed, native provider configured, five quant-s5-daily-use tools registered and old quant-s5 disabled, 160 installed Python files matched, 64 daily bars per symbol; deterministic V5 inspection SENT. Native canary incomplete; memory exceeded 1000 MiB target. CP-3 completed Dec 5 17:16:56 UTC, before previously planned v1.4 soak endpoint 19:26 UTC. Exact superseding waiver/authorization and full old soak closeout not inspected in this sync; do not retroactively declare it passed. New v1.5 OPS-01 start Dec 5 17:32:06 UTC, nominal 24h endpoint Dec 6 17:32:06 UTC (Dec 7 01:32:06 UTC+8), with intervening hotfix requiring version-aware interpretation. REL-OBS-02 remains open (earlier warm-cache cgroup peak 1476.8 MiB; no OOM reported in diagnostic).
- CLIENT-04 V5.1 db3433e Worker 224 PASS; merged with cleanup and P0 runtime/UX/H3 hotfix fae80a2. Hotfix Worker 336 affected PASS, full run 1568 PASS/1 environment-dependent benchmark failure; same benchmark passed separately. Release handoff cites Neon offline QA. Installed hotfix and fresh deterministic V5.1 inspection SENT ACK are evidenced; final independent release QA and Owner real-mobile acceptance not established in inspected records.
- Native diagnostic on Dec 6 01:10 UTC completed in 10.937s (gemini/gemini-4-hydrogen corroborated by matched Hermes telemetry), 17382 input, 1529 reported output, 1231 reasoning tokens, 22 polls. Strict 512-token verifier rejected reply INVALID_ADVISORY_V2_REPLY; no VERIFIED advisory and no model-to-card delivery proof. Do not confuse completed provider run with successful advisory. No retry in that one-shot task. Prior poll timeout remediation installed; live retry path not exercised in this canary. H3 observer code wired but default-off; prior point-in-time OI and spread projection fixed, certified OI history and vp7/vp14 depth still distinct availability constraints. Evidence: PKG-V151-BOUNDED-HOTFIX-RELEASE-AND-LIVE-CANARY-20261206; PKG-V15-RUNTIME-AI-DATA-H3-QUALIFICATION-20261206.

### Pending offline work
| Lane | Source pin | Evidence disposition |
|---|---|---|
| Wave B admission fix / blind feasibility | 295eb297981a7755b081c111c724b53f7e4803ac | AGY-B completed; sealed 273 PASS; Sol independent delta QA pending in inspected handoff |
| CLIENT-05 V5.2 Sol design | bac0a6c693a2900f6f1053fbeb1c093002cd7779 | Codex completed; 249 affected PASS; supplemental 104 PASS / 1 historical-object test excluded after failure; Neon QA and Owner comparison pending |
| CLIENT-05 V5.2 Neon design | 5a2890843de24c9c4ebd6e793bd4228050ba595e | AGY-A completed; 247 PASS, 1 SKIP, 1 historical fixture FAIL; Sol QA and Owner comparison pending |

Both V5.2 lanes share fae80a2 base, are isolated and not deployed; offline browser approximation is not actual Feishu. They address common-basis gross/net R, full-precision exits, holding cap vs research horizon, compact cards, callbacks and visible vs reasoning token accounting. No automatic merge or activation. See current queue and roadmap.

### Scientific state
H1 S01 closed L2 FAIL / NO_STRATEGY_CHANGE; original S02 exact-cut L1 INCONCLUSIVE, not enrolled. Wave B worker blind counts (not independently reproduced): faithful SCI-EXIT-02 DEV/WF eligible 57/58, common four-arm valid cohort 0; B/D zero valid in both, forced-entry diagnostic B/D 5/7 valid of 394/475. H2-A 12h DEV/WF 167/186, 24h 166/184; H2-B 11/18 with WF6 empty. Counts are feasibility, not outcome performance or power certification. S02-V2 and Protocol V2 corrections delivered; no new outcomes or enrollment reported. M_global=20 (S01 counted once), cumulative DSR increment +1, current sync increment 0. Holdout locked; B2 frozen, S9 default-off, F2-B closed, trade disabled; no candidate economically qualified. H4 original conditional training remains deferred.

### Repository topology and publication
Local workspace reorganized under a single quant root with repo, docs, worktrees, evidence, data and archive subdirectories. Legacy project/worktree paths are historical; resolve current canonical paths before executing. Public default main was switched during cleanup; at this snapshot remote main=65f2a80 while local/installed main=fae80a2. Do not infer GitHub code parity or push production code from a docs task. Documentation branch base c3051e0. Twelve recent Worker evidence manifests independently hash-checked; private raw evidence, recipient IDs, account/config data and local absolute paths excluded from public docs. T3 latest listed project packages completed, not necessarily independently accepted. No new test run, deployment, source change, research access or dispatch by this sync.

## 28. Owner-directed four-lane continuation — 2026-12-06 11:30 UTC

Supersedes section 27's task routing, not its measured runtime snapshot.

Owner-directed routing (2026-12-06 11:30 UTC): existing Sol WEB leads CLIENT-05 product/UI, Neon QA; joint OPS-01 audit; Neon leads science, new Sol WEB performs independent QA; Owner controls deferred H4 and TRADE-01 activation. This is task-level coordination, not permanent hierarchy. Do not duplicate the active UI task.

T3 directly shows PKG-V15-CLIENT05-V52-PREMIUM-NATIVE-UI-20261206 RUNNING on Codex. Wave B worktree clean at 295eb297981a7755b081c111c724b53f7e4803ac; 3/3 sealed entries verified, SHA256SUMS digest 937a7abf4a229fb0fa71ecc615888d25d0cdef0a9e6c0c5bf7f3cdaeeb81413d. Worker 273 PASS, independent QA pending. No new QA verdict or runtime requalification.

Product: native UI and token verifier, Neon QA, one bounded v1.5.2 release and mobile test under applicable grant. OPS: after Dec 7 01:32 UTC+8, audit version-segmented failures, RSS and genuine verified AI-to-card delivery. Science: Wave B delta QA first, then H2-A empirical research and SCI-EXIT-02 causal target/exit improvement. H4 and trade activation deferred until stable operation and credible net-positive research evidence, then separate Owner decision. Preserve M_global=20, HOLDOUT locked, Frozen B2, S9 off, F2-B closed and trade disabled. No new outcome access or dispatch.

## 29. Current state and priority reset — 2026-12-07 03:04 UTC (11:04 UTC+08)

This section supersedes the current status and routing in Sections 27–28; historical receipts remain unchanged. It is a documentation reconciliation, not a new task dispatch, empirical grant, source-code change, deployment, registry mutation, or trading authorization.

### Priority map

| Priority | Lane | Current truth | Next useful action |
|---|---|---|---|
| P0 | OPS-01 operational qualification | 24h window elapsed; version-aware failure and memory findings remain; verified AI-to-card not demonstrated | Close the post-window audit with the measured evidence below and address the material reliability gaps |
| P0 | Product / V6 Decision Terminal | Integrated CLIENT-07B/08/09/10 candidate delivered; 522 tests and 256 browser layouts pass; independent QA pending | Existing Sol product conversation performs Codex QA of V6 and its speculative CLIENT-07 parent, then prepares one bounded release and real mobile/API acceptance |
| P1 | Scientific mainline | H2-A, N2, N3, SCI-EXIT-02 V2.1 and SCI-EXIT-04 Stage 2A outcomes are L2_FAIL / NO_STRATEGY_CHANGE; FLOW_VOL_TREND_V1 is L1_PASS at zero trials | New Sol closes Wave B evidence-certification work and independently reviews FLOW L1; Neon prepares a prospective FLOW Stage 2A protocol |
| P2 | Secondary research / future expansion | H2-B and S02-V2 remain separate secondary hypotheses; H4 deferred; TRADE-01 activation not authorized | Revisit only when a distinct mechanism or new evidence gives it higher decision value |

Product, OPS and research lanes proceed in parallel. A negative empirical result is a valid closeout, not an invitation to retune the same outcomes. A feasibility pass is permission to propose the next study, not evidence of alpha.

### Production and product

- DIRECTLY_INSPECTED: production repository main is clean at fae80a266c15dbded0f439388b8273a397c98755; installed release is v1.5.1. Hermes gateway is active/running; Radar and Guardian one-shot services are inactive between runs while both timers remain active/waiting. Frozen B2, S9, Holdout and trade settings remain unchanged.
- CLIENT-06C candidate ac501e4c0209a259b4e15a91286f7a41cee7eb04 has Neon independent disposition ACCEPTED_OFFLINE. This does not establish live Feishu API, real mobile or production activation.
- CLIENT-07 parent 85165913e1e0b1fdc24d00e7ff5ab712310d5fe6 has Worker-reported 506 passing tests but remains a speculative dependency without independent acceptance.
- V6 Integrated Decision Terminal package PKG-V15-V6-CLIENT07B-10-INTEGRATED-DECISION-TERMINAL-20261207 is completed by AGY-A / Gemini 4 Neon High. Candidate f514f074286e4ff2d814c7db39d1b139ee134a64 on feat/v1.5-v6-client07b-10-integrated, based on 85165913. Worker reports 522/522 tests, 256 browser layouts, 106 native cards, 34/34 financial parity cases, 5/5 charts, 15/15 callbacks and a wheel build. Evidence manifest verified directly: 101/101 entries; SHA256SUMS digest 649efc5cb684b0ce947d0d2c4e097ad0d00178dcb750698e0e1ff2568613cea7. Status is READY_FOR_INDEPENDENT_CODEX_QA, not accepted or released.
- The V6 evidence directory currently has observed mode 0755 and files 0644, rather than the package's requested 0700/0600. Hash integrity passes; reconcile the mode discrepancy during QA. No merge, production deployment, live Feishu PATCH, real Android/iOS rendering, live Hermes invocation or Layer-2 refresh is established for V6.

### OPS-01 — completed observation window, open qualification

The nominal 24h window was 2026-12-06 01:32:06 to 2026-12-07 01:32:06 UTC+08. The v1.5.1 fae80a2 release transaction committed at 2026-12-06 09:09:11 UTC+08, so the window must be split by release:

| Component | Pre-hotfix d054f95 | Post-hotfix fae80a2 | Full 24h |
|---|---:|---:|---:|
| Radar service starts / failures | 91 / 3 (3.30%) | 197 / 4 (2.03%) | 288 / 7 (2.43%) |
| Guardian status records / unavailable | 458 / 15 (3.28%) | 982 / 41 (4.17%) | 1,440 / 56 (3.89%) |

Guardian failure reasons across the window: TLS_ERROR 36, READ_TIMEOUT 10, CONNECT_TIMEOUT 8, CLOCK_UNCERTAIN 2. Guardian delivery records: 24 SENT and 32 NOT_SENT. Radar error records: 5 TLS_OR_WIRE_FAILURE and 2 CLOCK_UNCERTAIN. These are service/status and delivery observations, not a single blended business-success metric.

Post-window observation through 2026-12-07 11:04 UTC+08: Radar 1 failure / 115 starts (0.87%); Guardian 4 unavailable / 578 status records (0.69%), with all four corresponding Guardian notices SENT. Both timers remain active.

Memory snapshot at 11:04 UTC+08: Hermes main-process RSS 710,688 KiB (about 694 MiB); cgroup current 738,992,128 bytes (about 705 MiB); cgroup high-water 1,401,925,632 bytes (about 1,337 MiB). The high-water is since cgroup creation, not a 24h-only peak, and remains above the 1,000 MiB target.

Live canary: one Gemini 4 Hydrogen call completed in 10.937s with 17,382 input and 1,529 output tokens; verify_advisory_v2 rejected the reply against the 512-token output cap. One deterministic V5.1 Feishu card received SENT, with zero native model calls and zero trade buttons. Therefore verified AI-to-Card advisory delivery remains unproven. OPS-01 status: OBSERVATION_WINDOW_ELAPSED / QUALIFICATION_OPEN, not PASS.

### Scientific results and current candidate

Latest sealed N3 handoff reports M_global 28 -> 29 and cumulative DSR_INCREMENT +10 from the M=19 baseline. The machine trial ledger was not independently read during this documentation pass; reconcile it before any future reservation. No trial increment came from the zero-trial feasibility scans. HOLDOUT=LOCKED, B2=FROZEN, S9=DEFAULT_OFF, F2-B=CLOSED and TRADE_MODE=DISABLED.

| Study | Evidence / decision basis | Result |
|---|---|---|
| H1 S01 | WF mean net -0.065854R | L2_FAIL / NO_STRATEGY_CHANGE |
| H2-A 12h | 167 WF fills; mean net -0.2148R; marked DD 41.41R; 4/4 L2 criteria failed | L2_FAIL / NO_STRATEGY_CHANGE; M 20 -> 21 |
| SCI-EXIT-02 V2.1 | 53 common WF fills; arms A/B/C/D net -0.0487/-0.0588/-0.0448/-0.0589R | L2_FAIL / NO_STRATEGY_CHANGE; M 21 -> 24 |
| N2 funding carry | WF mean net -0.0935R; PF 0.448; 0/3 positive symbols | L2_FAIL / NO_STRATEGY_CHANGE; M 24 -> 25 |
| SCI-EXIT-04 horizon ablation | WF E0/E1/E2/E3 net -0.0445/-0.3476/-0.3618/-0.1786R | L2_FAIL / NO_STRATEGY_CHANGE; 6h E0 remains the better tested baseline; M 25 -> 28 |
| N3 XS momentum | WF mean net +0.0265R below +0.05R floor; L1WO -0.0098R | L2_FAIL / NO_STRATEGY_CHANGE; no tuning; M 28 -> 29 |
| FLOW_VOL_TREND_V1 | 0-trial pre-cut scan; 10 tests passed; 100% flow completeness, 27/27 causal probes, 39 worst-case 504h lower-bound opportunities across 3 symbols and 6 quarters | L1_PASS; next candidate for independent Sol QA and prospective Stage 2A protocol, not alpha or an enrolled trial |
| N2-HEDGED | 0-trial funding-only Stage 0 audit; 3 WF episodes versus 12 required, all in WF1 | HARD_KILL_AT_0_TRIALS |

Wave B candidate 295eb297981a7755b081c111c724b53f7e4803ac retains its 273 Worker-pass suite and sealed outcome-blind report. Initial Sol Delta QA returned HOLD_CORRECTIONS_REQUIRED for signature-parameter binding and WF partition whitelist bypass. Neon later reported both source blockers closed with 66/66 targeted regression and a 7/7 evidence seal. However, no final independent rerun certifying the blind-feasibility counters was found in the current evidence directory. The original report's runner preload, read-counter provenance, SQLite-root authority, extra runner/aggregate artifacts outside the seal and temporary signing-key provenance still need a focused evidence review. No actual leakage or Holdout read has been established. Also verify that lot_step is an explicit entry input rather than silently defaulted. Do not repeat the unchanged 273-test suite merely for ceremony.

The five L2_FAIL studies are closed for their tested hypotheses; no post-hoc retuning or repeated run under the same identity. H2-B (11 DEV / 18 WF, WF6 empty), S02-V2 and the SCI-04 design blueprint remain secondary/design evidence. SCI-04 used zero trials and did not change the production baseline. Its recommendations do not override Frozen B2. No candidate is economically qualified and the machine-readable research registry has not been promoted.

### Current operating invariants

M_global=29 and DSR_INCREMENT=+10 are the latest sealed N3 handoff values, pending ledger reconciliation before another reservation. HOLDOUT=LOCKED; B2=FROZEN; S9=DEFAULT_OFF; F2-B=CLOSED; TRADE_MODE=DISABLED; TRADE_API_KEY=NOT_CONFIGURED. No new trial, deployment, live trade or registry promotion is authorized by this documentation update.

## 30. Current documentation checkpoint — 2026-12-07 07:49 UTC

Section 29 retains the last measured runtime/OPS sample; this checkpoint reconciles later delivery and QA, not a new production inspection or release grant. Engineering checkout main remained clean at `fae80a2`. The V6 candidate is not established as installed. Frozen B2 remains the engineering baseline, not proof of sustained Alpha. Holdout remains locked and trade disabled.

| Lane | Latest scoped evidence | Outstanding gate |
|---|---|---|
| Product / V6 | `57ff2ef` on `f514f074`: `QA-SOL-V6-RUNTIME-CLOSURE-20261207` accepted the offline delta, 540/540 targeted tests and 256/256 browser layouts, with two non-blocking presentation findings (stale alignment and missing incident coverage). Existing Sol product chat reports six authorized simulated Feishu sends after retry. Its last checkpoint did not verify a real callback. | Neon independently reviews the speculative CLIENT-07 parent; product chat verifies real click, original-message update, Android experience and temporary ingress cleanup. Simulated sends do not prove release, native model delivery or trading. |
| OPS-01 | No new official operational disposition found; retain Section 29 version-split counts and distinct recipient delivery metrics. | Join one authorized native AI request, accepted verifier response, original card ID and provider-acknowledged same-card update. Keep Guardian captures and critical delivery attempts separate. |
| Science / FLOW | `dd19c1b` delivered V2 preregistration, 29-count canonical ledger and 20 synthetic tests. T3 Trial #30 completed; sealed `92080ea` reports 80 treatment fills, -0.0737R/fill, -0.054110R/day vs matched control, and Worker `L2_FAIL / NO_STRATEGY_CHANGE`. Its separate completed working ledger reports M=30 / cumulative count increment +11 from 19; the readiness snapshot remains M=29. No Holdout reads reported. | New Sol independently reviews the counted trial, evidence and disposition. No promotion, rerun or reinterpretation of the comparator as a qualified strategy. DSR remains unavailable. |
| Science / Crowding | `64bfe11` delivered a preregistration draft, simulator/comparator and cadence audit; 10 focused and 29 cross-module passes reported, zero empirical trials. | Sol independent review; a separate Owner grant is needed for any outcome run. |

Seals: Trial #30 6/6, readiness 6/6, Crowding 4/4 and V6 Sol QA 56/56 matched. T3 completion is delivery evidence, not acceptance. Wave B residual evidence certification is unchanged unless a newer independent receipt is located.

## 31. Evening checkpoint — 2026-12-07

Engineering main directly verified at `fae80a2`; installation and OPS metrics remain as last measured in Section 29. No strategy, production or authorization change is inferred.

- **FLOW #30** (`92080eaf`): independent Sol `QA-RECEIPT-SOL-WEB-TRIAL30-20261207` accepted execution offline (28/28 synthetic tests, six sealed entries). L2_FAIL / NO_STRATEGY_CHANGE; paired MTM increment -0.054110R/day. Close tested TBI filter; do not promote the non-selectable control. Ledger 29 to 30.
- **Crowding #31** (`f758480b`): independent Sol `QA-RECEIPT-SOL-WEB-TRIAL31` accepted offline and L2_PASS, 9/9 economic gates, 47/47 tests; CROWD-F01..03 closed. Over 546 OOS days: 84 trades, +5.6053R, +0.0667R/trade, 6.5941R marked drawdown; paired increment +0.045033R/day versus price-only control (95% CI [-0.020832, +0.104059]). This does not establish superiority over Frozen B2 or sustained alpha. Ledger 30 to 31, cumulative counted increment +12 from 19; DSR unavailable. Prospective Stage 2B shadow candidate, not started by this update.
- **V6 UI**: Neon independently accepted visual remediation `5d9ad7c8` offline (254 tests; 40/40 seals). Author-side `dfca8afd` native delta: PARTIAL, 255 targeted tests and 37/37 seals; temporary setup blocked by a security check, no new native sends, callback or PATCH. Prior temporary setup restored per sealed receipt; no production change. Prior six simulated sends remain evidence for their earlier candidate only.
- **OPS-01**: no new qualifying disposition or joined verifier-to-original-card trace verified. Retain version-split observations and separate Guardian capture / delivery denominators.

## 32. S1/S2 cross-family QA closure & Wave B closeout — 2026-12-08 (UTC+08)

Supersedes Section 31's open Wave B and DSR-unavailable notes; Trial #30 (`L2_FAIL`), Trial #31 (`L2_PASS`, `f758480b`), V6, OPS-01, and protected `main` (`fae80a266c15dbded0f439388b8273a397c98755`, `v1.5.1`) remain unchanged. Canonical ledger `trial_ledger_v2_after_trial31.sqlite` (`SHA-256 8988bfc76be540d2a4cd48f0da6966b3643a1a3b30898db3039348ad63f60caf`) remains unchanged at **`M_global=31` / `DSR_INCREMENT=+12`**.

Both zero-trial packages branched from `f758480b` with disjoint write sets (`6` S1 files, `5` S2 files), clean worktrees, `12/12` combined seals PASS, and `115/115` independent regression PASS under `QA-RECEIPT-SOL-WEB-V15-S1-S2-20261208`:

| Package / Commit / Seal | Independent Sol WEB Disposition | Accepted Scope vs. Blocking Remediation |
|---|---|---|
| **S1** `PKG-V15-RESEARCH-SHADOW-PLATFORM-S1-20261207` (`f0478e06`, `AGY-A` `gemini-4-neon-high`, `5/5` seal `a958ddd4...`, `50/50` PASS) | **`PARTIAL_ACCEPTANCE`** | **Accepted offline:** 4 shared stdlib contracts + extracted `portfolio_risk_engine` within tested scope. **Stage 2B activation `HOLD`:** remediate `S1-F01` (P1 foreign SQLite validation before init), `S1-F02` (P1 causal vs post-decision score/observation provenance & non-negative bid guard), `S1-F03` (P1 full Trial #31 execution lifecycle parity beyond signal-only fixtures), and `S1-F04` (P2 immutable/atomic shadow persistence replacing `INSERT OR REPLACE`). |
| **S2** `PKG-V15-ALPHA-PIPELINE-WAVE2-S2-20261207` (`29dd9bba`, `AGY-B` `gemini-4-neon-high`, `7/7` seal `6b18fab2...`, `65/65` PASS) | **`PARTIAL_ACCEPTANCE`** | **Wave B residual audit:** **`CLOSED_WITH_HISTORICAL_LIMITATIONS`** (preserve literal-counter, ephemeral-key, and cross-lineage `lot_step` caveats; do not block unrelated new research). **DSR audit:** `k=2` native pool (`#30/#31`, annualized benchmark `1.1955`) + `k=3` reconstructed legacy sensitivity (`#20`, `1.2182`) establish conditional computability for Trial `#32` (small-k dispersion uncertainty retained; not a DSR pass). **Trial `#32` runner remediation required:** `S2-F01` (P1 align `build_daily_mtm_series` close-phase/time-exit reasons & midnight funding/MTM conservation for `TIME_EXIT_7D`), `S2-F02` (P2 reproducible SQL/query blind-screen provenance instrumentation), `S2-F03` (P2 bind native Sharpe artifacts to seal/Trial ID/ledger & separate primary vs sensitivity pools). |

`VOL_COMP_FLOW_RELEASE_V1` (`67` raw / `63` `48h`-debounced, `59.70%` exact same-direction overlap with closed `FLOW`, `1.49%` `±24h` vs Crowding) and `S02-V2-ATR-FLOOR` (`110/146` corridor pass, `60` debounced, `1.82%` exact `FLOW` overlap, `0.00%` `±24h` Crowding overlap) screening counts remain `WORKER_REPORTED` feasibility/overlap findings, not net-return or diversification proof. Hard invariants unchanged: `HOLDOUT=LOCKED`, `B2=FROZEN`, `S9=DEFAULT_OFF`, `F2-B=CLOSED`, `TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`.

This sync inspected sealed manifests directly and read the independent dispositions. It did not rerun QA, change the evidence or grant runtime authority. B2 frozen, Holdout locked, trade disabled.

## 33. Morning evidence checkpoint — 2026-12-08 (UTC+08)

- **V6 R4 tone polish:** The Owner found the preceding R3 layout largely satisfactory and requested softer title and text colors. On exact candidate `1155d667b6f3a519b1b8ae0e34d0f70134581a54`, the sealed live-send receipt records **6/6 Feishu provider ACKs** (HTTP 200, code 0, six distinct message ID digests). The same-candidate developer report records 374/374 regression cases and 60/60 browser layouts; the two manifests verify 7/7 and 29/29 files. Owner phone visual review is pending in the checked conversation; authenticated callback and original-card PATCH were not run in this batch. There is no release or production activation evidence here. This supersedes the blocked send finding for the older `dfca8afd` candidate only for R4 send evidence; it does not transfer acceptance across candidates.
- **CLIENT06C / CLIENT07:** Neon independently accepted `ac501e4c` offline (four prior P1 blockers and three local refinements verified closed; 10/10 files match the seal). The distinct CLIENT07 `85165913` delivery remains Worker-complete pending independent acceptance in the sources checked (506 tests, 144 browser checks, 94/94 files match the seal). Its mock same-card update does not establish a live update.
- **S1-R2 / S2-R2:** The two remediation packages are now delivered. S1-R2 `01d2cd2b` is a Codex Sol delivery (71 Worker tests; 4/4 sealed files), routed to Neon or another verified opposite-family reviewer. S2-R2 `d4b4dfaf` is an AGY-B handoff (69 Worker tests; 5/5 sealed files), routed to Sol WEB subject to exact-run family verification; requested Gemini Neon is not executed-model telemetry. No exact-head independent disposition surfaced for either repair. These deliveries do not close the earlier partial dispositions or authorize Stage 2B or Trial #32.
- **OPS-01 and research accounting:** No joined verified Hermes-to-original-card provider ACK was found in the checked evidence. Observation elapsed; qualification remains open. Keep separate Guardian capture and critical delivery denominators. The last documented installed baseline remains v1.5.1; protected main was checked at `fae80a2`. No new counted trial: `M_global=31`; Trial #32 DSR remains conditionally computable, not a pass. Shadow stays default-off; Frozen B2, Holdout and trade settings are unchanged.
