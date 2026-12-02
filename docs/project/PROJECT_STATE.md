# QUANT v1.0 — Project State

**As of:** 2026-12-01 17:22:01 UTC / 2026-12-02 01:22:01 UTC+08:00 (Owner authorization reference for parallel P1)
**Status:** RC3 frozen · Wave I progression closed · L2 fix accepted within bounded scope · II-B2, II-C and II-FIX accepted offline · original II-B1 HOLD retained · Sol confirmation pending · P1 docs and bounded live E2E authorized in parallel

This is the single source of truth for current project status. It is not an execution grant.

## 1. Product baseline

QUANT is a personal, local, noncommercial quantitative decision-support system, not an autonomous trading bot.

- Initial/default symbols: BTCUSDT, ETHUSDT, SOLUSDT. Wave I offline implementation supports a configurable 1–10 symbol universe; live expansion is not authorized.
- Intended timeframe stack: 1D background → 4H regime → 1H setup → 15m trigger → 5m/quote actionability.
- Client direction: Feishu bot, deterministic cards, and human-origin interactions. PWA/native app work is deferred.
- Frozen B2 is the preserved deterministic decision baseline. No profitability or Alpha claim is accepted.

## 2. Accepted release and deployment state

- RC3 release source commit: c6d0ea8b79ba14b13a182a03164a2505e0239e27.
- RC3 release manifest SHA-256: 2ea3f781d09448cfa72875ce087fbd569055491ca8ca2aa823d6ce33416db638.
- All four RC3 distributions report version 1.0.0rc3.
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
| PRIVATE_USER_DATA | DEFAULT LOCKED / BOUNDED OWNER FRESH ATTESTATION | Owner reported FRESH for one foreground read-only Layer 2 probe. P1-B requires its own applicable live grant and route verification. |
| TRADE | DISABLED | No order route or automated execution |
| S9 | DEFAULT_OFF | No production strategy activation |
| Proactive AI / Card B | DISABLED IN ACCEPTED RUNTIME | II-FIX closes F01–F06 offline and the integrated Radar path is default-off. Live provider, delivery and operating safeguards require scoped verification. |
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
| PKG-II-FIX-B1-INTEGRATION / Codex Sol | `766489c76ac86679d90ca128cbf32aa6248c0ba3`, `feat/v1.2-wave2-fix` | 1,091 / 1,091 | See supplied QA reference | Neon WEB ACCEPTED_OFFLINE, QA-RECEIPT-NEON-PKG-II-FIX-20261202, 25/25 targeted reproduced. Sol WEB F01–F06 confirmation pending. |

B1: WAVE-II-PKG-IIB1-TRIAGE-SIZING-LLM-GUARDIAN-20261201-R2, AGY-B requested Gemini 4 Neon High, executed model/effort UNKNOWN. Delivered hard admission/soft ranking and pre-filter recording, portfolio Fixed-R with all-position scope, EventAdvisoryV2 zero/fast/strong routing and numeric binding, fixture backend, Owner deterministic fallback and critical-alert bypass, normal/Algo GET-only open orders and REST Guardian with PROTECTION_UNKNOWN. B1 logs have identical pass-marker payloads without summary footers. The Sol WEB HOLD followed QA-REQ-NEON-TO-SOL-PKG-II-B1-20261202 and applies to the original B1 revision.

B2: WAVE-II-PKG-IIB2-DAILY-USE-MVP-20261201, Codex requested gpt-6.2-sol High, executed model/effort UNKNOWN. Durable episode watchlist independent of Event Bus TTL; opt-in quant-s5-daily-use companion using native Hermes registry; authenticated synthetic ingress, journal, bounded memory, GET-only userTrades/income/allOrders history and separate exchange/manual/prospective reconciliation. Historical Algo orders not delivered in B2. Saturated same-millisecond pages halt without advancing cursor. Neon receipt QA-RECEIPT-NEON-PKG-II-B2-20261201, SHA-256 078472498f515fdb054a535fa257b29d27a905d5dc057b4f16a29d71a7442672, independently reports targeted 9/9 reproduced offline and full suite via Worker logs. Live history, gateway, provider and deployment excluded.

C: WAVE-II-PKG-IIC-MULTI-STRATEGY-20261202, Codex requested gpt-6.2-sol High, executed model/effort UNKNOWN. Owner scope recorded in task prompt at 2026-12-01T16:04:56Z (2026-12-02 local): strategy core only. Static FactorSpecV1/FactorRegistryV1, causal finalized-grid/warmup/freshness validation, RegimeRouter/RegimeRoute with two distinct confirmed closes and NO_ELIGIBLE_STRATEGY, S9 shadow-only SWEEP_RECLAIM_SHADOW_V1 and SQUEEZE_OI_SHADOW_V1, B2-only rollback/replay control and idempotent shadow scorecard observations. Subsequent visible finalized 5m bars only; no shadow-to-actual-trade linking or net-return claim. First editable attempt 1068 passed/4 failed (three permission-test umask mismatches, one catalog assertion); final sealed 1072 per mode, zero failed/skipped/non-loopback reported. Existing Radar supplies a single uncertified OI snapshot: Squeeze+OI abstains on that feed; certified OI history is offline tested only. Historical synthetic S9 no-op replay requires original catalog checkout. The Owner deferred macro/sentiment IntelligenceEventV1, intelligence reports and WS Sentinel. Future WS consideration depends on a measured REST gap. No live LLM/Feishu/Binance calls, production activation, Holdout/F2-B runs or strategy promotion reported in B1/B2/C.

II-FIX closes F01–F06 offline at the new integration revision, including default-off end-to-end wiring in `run_radar.py`. Neon WEB acceptance covers that offline scope. Sol WEB confirmation of corrections against its original findings remains pending. Real provider, Feishu and live account behavior remain P1-B verification targets.

## 11. Next gates

1. Following Neon WEB's II-FIX acceptance, the Owner authorized parallel P1 execution in Neon WEB at 2026-12-01T17:22:01Z / 2026-12-02T01:22:01+08:00, as supplied in the task authorization. P1-A (`PKG-P1-DOCS-SYNC-20261202`) closes the canonical documentation commit and hands it to Neon WEB for independent QA.
2. P1-B (`PKG-P1-LIVE-E2E-ACCEPTANCE-20261202`) is the separate AGY verification task for live read-only account access, a real native Hermes LLM provider and interactive Feishu end-to-end behavior under its applicable grants. `TRADE=DISABLED`, `HOLDOUT=LOCKED`, `S9=DEFAULT_OFF`. Production release, recurring operation and DAILY_USE_READY require their own evidence and acceptance.
3. Sol WEB F01–F06 confirmation and independent II-A closure remain unverified at this checkpoint. Use the [ACTIVE_QUEUE](ACTIVE_QUEUE.md) for P1 scope and review gates.
4. Certified causal OI history, deferred macro/sentiment intelligence and reports, WS Sentinel and historical Algo order coverage remain subject to separate decisions. Wave III/IV remain deferred until stable daily use.

No auto-dispatch. This record grants no live API calls, credential access, service changes, research, trade, deployment or publication.

## 12. G0 Wave II Consolidation, G1 Live Route Probes & G4 Design (2026-12-02 UTC)

Following P1-A docs sync (`5d86e401`), P1-B component-level live E2E acceptance (`PASS` across live public market scan, live 3-route RO `FRESH`, native Hermes LLM `verify_advisory_v2`, and two interactive Feishu deliveries — not sustained daily-use proof), the 11-capability architecture audit (`QA-RECEIPT-NEON-PKG-ARCH-AUDIT-20261202`), and the multi-regime shadow strategy suite (`4d48c8b`, `1110/1110` dual-mode, `QA-RECEIPT-NEON-PKG-STRATEGY-REGIME-SUITE-20261202`), Codex Sol delivered disjoint P0 hardening (`66386ff`, `1122/1122`, `QA-RECEIPT-NEON-PKG-P0-HARDENING-20261202`) and P1 architectural simplification (`de0648f`, `1115/1115`, `QA-RECEIPT-NEON-PKG-P1-ARCH-20261202`).

- **G0 Consolidated Candidate (`69bd108be79dfbf51566efb6211d85f09c5356f1`, `feat/v1.2-consolidated`):** Clean two-parent merge of P0 (`66386ff`) and P1 (`de0648f`) with reconciled `test_s6_dependencies.py` pins, `0` bytes diff on frozen B2 kernels / `monitoring_contracts.py` / `clock.py`, `0` remotes, and `1127/1127` Python 3.12 editable & wheel PASS (`WORKER_REPORTED`, 5/5 `SHA256SUMS` OK). Neon WEB independently reproduced 25/25 targeted pin/P0/P1 tests (`REPRODUCED_OFFLINE`) and issued `ACCEPTED_OFFLINE` under `QA-RECEIPT-NEON-PKG-V12-CONSOLIDATED-20261202` (SHA-256 `e26d43f232bc33f2d0e3605ad5c1a8a8b91362d251d49816f04dfd52737de6e8`).
- **Sol WEB Consolidated Co-Audit (`QA-RECEIPT-SOL-WAVE-II-CONSOLIDATED-20261202`):** Co-audited by Neon WEB (`CONCUR_WITH_TIMELINE_UPDATES`); Sol confirmed offline closure of B1 `F01`/`F02` and `F03` offline wiring, while keeping G0–G5 gates controlling for integrated release and daily-use certification.
- **G1 Bounded Live Layer 2 Probes (`DIRECTLY_INSPECTED` on `69bd108`):** Using Owner-authorized 30-minute temporary approvals (immediately deleted afterward; production 3-route approval untouched), all five extended read-only GET routes succeeded live: `/fapi/v1/openOrders` & `/fapi/v1/openAlgoOrders` (`normal_orders_status=OK`, `algo_orders_status=OK`, `4,677 ms`; flat account, `0` orders), and `/fapi/v1/userTrades`, `/fapi/v1/income`, `/fapi/v1/allOrders` (`SYNC_COMPLETE`, 1 page each on `BTCUSDT` 24h). Negative fail-closed checks confirmed unapproved routes remained blocked locally (`LAYER2_NOT_AUTHORIZED`). Note: OS system CA bundle rotation triggered `CA_BUNDLE_PIN_MISMATCH` prior to Owner-authorized re-pin; future daily use should pin a dedicated static CA bundle outside OS auto-updates.
- **G4 Read-Only Scientific Design (`PKG-G4-CERTIFIED-OI-PREREG-DESIGN-20261202`):** Dispatched to T3 Codex Sol (`R5 Light`, read-only on `69bd108`, zero Holdout/F2-B access) to specify `CertifiedOiSeriesV1` and the pre-registered Shadow-vs-B2 qualification protocol.

