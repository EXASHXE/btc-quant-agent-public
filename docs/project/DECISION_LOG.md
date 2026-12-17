# QUANT v1.0 — Decision and Evidence Ledger

This is an append-only index of Owner decisions, independent QA receipts, Controller closeouts, release identities, and evidence seals. It does not reproduce raw receipts or grant contents.

Full raw QA and execution evidence remains in the Owner-controlled private evidence store. Public records contain identifiers and digests only.

> **V2 navigation note (2026-12-08):** This ledger remains append-only. Historical references to numbered sections in PROJECT_STATE, ACTIVE_QUEUE, or PRODUCT_ROADMAP refer to the pre-V2 documents preserved in docs/archive/pre-v2-snapshot-20261208, not the compact V2 files. Use docs/project/DOCS_V2_MIGRATION_MAP.md for the crosswalk.

| Date (UTC) | Decision / event | Receipt or authority | Accepted scope / result | Evidence digest |
|---|---|---|---|---|
| 2026-11-29 | RC3 release candidate frozen | RC3 source commit and release manifest | Offline release identity; not production runtime | Source c6d0ea8b79ba14b13a182a03164a2505e0239e27; manifest 2ea3f781d09448cfa72875ce087fbd569055491ca8ca2aa823d6ce33416db638 |
| 2026-11-30 | A2-R-LITE Phase 2 accepted | QA-RECEIPT-NEON-A2R-LITE-PHASE2-20261130; CTRL-CLOSEOUT-SOL-A2R-LITE-20261130 | Isolated plugin load/registration smoke test only | de1827aba48b982ae9ac134bf1066369af5a1c8516c315dd25a8b39195e8ccf9 |
| 2026-11-30 / 2026-12-01 | F2-B single-use DEV evidence closed | QA-RECEIPT-SOL-F2B-SINGLE-USE-BLIND-AUDIT-20261130; CTRL-CLOSEOUT-NEON-F2B-20261201; Owner authority OWNER-AUTH-F2B-SINGLE-USE-20261130T093922Z | One DEV-only event; BLIND_INSUFFICIENT_POWER / INCONCLUSIVE; no DSR increment or promotion | Private evidence seal; M_global=19, DSR increment=0 |
| 2026-12-01 | M2 RC3 installation accepted | OWNER-M2-LIVE-DEPLOY-20261130-R3; QA-RECEIPT-SOL-M2-A2I-TXN-LITE-EXECUTION-20261201; CTRL-CLOSEOUT-NEON-M2-20261201-REAFFIRMED | RC3 installed-stopped; five managed files changed; rollback not attempted; no runtime claim | a05066761d3dbcf8d4b7e6addb416d9b1ad45e62300d9566ec875835fac8f408 |
| 2026-12-01 | M3 Option A startup accepted | OWNER-AUTH-M3-PROD-START-20261201T023727Z; QA-RECEIPT-SOL-M3-PROD-START-20261201; CTRL-CLOSEOUT-NEON-M3-20261201 | Bounded startup scope accepted; in-process runtime remains unverified; G-01/G-02 closed; G-03 warnings open | Full receipt and host evidence remain private |
| 2026-12-01 | Personal MVP planning cut accepted | ARCH-DECISION-NEON-PERSONAL-MVP-CUT-20261201; QA-RECEIPT-SOL-PERSONAL-MVP-CUT-20261201 | KEEP/FREEZE/RETIRE planning baseline accepted with LB-F01–LB-F05 corrections | Decision and QA receipt IDs |
| 2026-12-01 | Documentation architecture audit | PEER-REVIEW-NEON-DOCS-ARCH-20261201 | ACCEPT_WITH_CORRECTIONS; identified CJK inventory, stale status, link and publication risks | Review source retained in the project conversation |
| 2026-12-01 | Documentation consolidation | Owner instruction in the current project conversation | Canonical 17-file active architecture; English-only Markdown; role UI/copy contract; isolated branch and PR workflow | Branch docs/engineering-refactor-20261201; base 899f6640f41390b4757717448685206e93ce5ce7 |
| 2026-12-01 | Wave 3 Lean Gate B Worker delivery | WAVE-H-W3-3A-LEAN-GATE-B-EXEC-20261201; post-execution review PEER-REVIEW-SOL-W3-LEAN-GATE-B-EXEC-20261201 | Worker LB-01–05 PASS, LB-06/07 HOLD; later closed for progression by Owner waiver, not by technical PASS | Spec df93a2a8a7a610b84ac2b1dc4396737584d02d13bf49b9e720e6bd5c04975405 (2/2); prep 8fb80be65dae84b0dea864953e9c69fb8cd648df1134709b4fbf619276aa0207 (4/4); execution e11923c9297bcf77d468d514b3f8d9a8e362206f4e18a80ed49d2cac1bf1138c (9/9), directly verified hashes only |
| 2026-12-01 | Wave 3 Owner waiver and Wave I Package I-1 dispatch | OWNER-WAIVER-W3-LB06-LB07-20261201T084824Z; WAVE-I-PKG-I1-MONITORING-MULTISYMBOL-EVENTBUS-20261201 | Wave 3 closed for progression with LB-06/LB-07 waived; isolated v1.1 offline I-1 development dispatched to Codex under Neon Controller. I-1 remains RUNNING; no final QA or evidence seal yet | RC3 source c6d0ea8b79ba14b13a182a03164a2505e0239e27; archive SHA-256 79ab4fcf412e656a07bfacedf155082d0ac73a9653336f6453356bd8c70197b8; first test attempt 63 PASS / 55 FAIL |
| 2026-12-01 | Owner test-scratch scope extension and I-1 targeted regression | Owner response in the active I-1 T3 thread at 2026-12-01T09:10:49Z; WAVE-I-PKG-I1-MONITORING-MULTISYMBOL-EVENTBUS-20261201 | Private temporary storage approved for synthetic pytest scratch only; evidence reports remain in the authorized evidence directory. Affected suites subsequently passed 139/139; full offline suite in editable and wheel-install modes still running with partial editable-mode failures; final totals pending | No final I-1 seal or handoff yet |
| 2026-12-01 | Wave 3 bounded independent QA (historical reconciliation) | QA-RECEIPT-SOL-W3-LEAN-GATE-B-EXEC-20261201 | LB-01–LB-05 accepted; LB-06/LB-07 HOLD before Owner progression waiver; diagnostic authorization accounting open | e11923c9297bcf77d468d514b3f8d9a8e362206f4e18a80ed49d2cac1bf1138c |
| 2026-12-01 | I-1 offline delivery and I-2 progression | QA-WAVE-I-PKG-I1-NEON-20261201T0952Z (referenced by subsequent task); Owner 10:06:52 UTC | 936/936 each install mode; conditional offline progression | b88baea0d992f5a6e37a77f2aece28a4c154910a; 2674aa486966ad68f096daeb86aad2289231d0a6110ac4b9e17a4f8a94f61082 (13/13) |
| 2026-12-01 | I-2 offline delivery and I-3 progression | QA-WAVE-I-PKG-I2-NEON-20261201T1050Z (referenced by subsequent task); Owner 10:54:24 UTC | 970/970 each install mode; I-3 offline only | 0ee6db1976b4bf1d7d5710516c78505295f67fc7; 5953a9217b8495eb18f611f3ffc922664db0603294e4b13d56032007bac4d5a9 (21/21) |
| 2026-12-01 | I-3 offline delivery | WAVE-I-PKG-I3-LAYER2-READONLY-ACCOUNT-CONTEXT-OFFLINE-20261201 | 1018/1018 each install mode; synthetic Layer 2 only | 6f9783ec5f9b49e8ba181f2d3868fcc405a77e4b; beabb47b21347929838661bada7d963637778a4dad86d9947761eaac408cf868 (39/39) |
| 2026-12-01 | Full Wave I conditional cross-review | HANDOFF-WAVE-I-FULL-NEON-TO-SOL-20261201T1140Z; QA-RECEIPT-SOL-WAVE-I-FULL-20261201T114656Z (inherited references) | Bounded evidence/static review; full independent reproduction and release HOLD; F01–F07 and OBS-W1-01/02 tracked | 73/73 sealed payload hashes matched; no new test reproduction |
| 2026-12-01 | Consolidated offline correction | WAVE-I-CONSOLIDATED-FIX-AND-CLOSEOUT-20261201; Owner-submitted run 5 at 11:56:29 UTC | RUNNING as observed; advisory/delivery split, dev0 bump, re-pinning, docs/scratch cleanup, dual-mode regression; no release/live grant | Starting HEAD 6f9783ec5f9b49e8ba181f2d3868fcc405a77e4b; final evidence pending |
| 2026-12-01 | Wave I consolidated Worker closeout | WAVE-I-CONSOLIDATED-FIX-AND-CLOSEOUT-20261201; completed 12:17:04 UTC | 1019/1019 each install mode, 1.1.0.dev0, advisory/delivery split and re-pinning; final Worker results; dedicated seal not located | ff20718107b0dbf049d677659dee507923a1436a |
| 2026-12-01 | Wave I progression closure and Wave II convergence | Owner declared Wave I closed at 12:30 UTC; QA-SOL-WAVE-II-PRAGMATIC-FINAL-20261201 (task reference) | Pragmatic architecture convergence; not release or live activation | Wave I baseline ff20718107b0dbf049d677659dee507923a1436a |
| 2026-12-01 | Wave II-A offline dispatch | WAVE-II-A-RUNTIME-SCORECARD-AND-LAYER2-BRIDGE-20261201; Owner approval reference 12:38:42 UTC | Offline engineering only; Codex run started 12:39:45 UTC | Base ff20718107b0dbf049d677659dee507923a1436a |
| 2026-12-01 | Wave II-A Worker delivery | Same task; T3 completion 13:18:49 UTC; READY_FOR_INDEPENDENT_QA | 1039/1039 editable and wheel Worker-reported; source clean, no remotes; frozen B2/clock and AccountContextV1 checks; QA/closeout not verified | a780bbe596ce321ab99bc56febbfbabfd4bb7161; dedicated seal not located |
| 2026-12-01 | Owner Roadmap V2.1 locked | Owner decisions supplied in current project conversation; QA-SOL-NEON-PRODUCT-ROADMAP-FINAL-20261201 task reference | Fixed-R defaults/ceilings 2/4 and 6/10 percent; deterministic fallback; critical bypass; sanitized non-private LLM data scope; R01–R04; sequential B1/B2/C | PRODUCT_ROADMAP |
| 2026-12-01 | Owner foreground RO probe and L2 fix dispatch | PKG-L2-LIVE-FIX-20261201; approval reference 13:50:47 UTC; T3 run 2 start 13:51:34 UTC | Probe reported DECODED_PAYLOAD_TOO_LARGE; offline scoped fix RUNNING; Owner FRESH retest pending; no independent successful live result | Base a780bbe596ce321ab99bc56febbfbabfd4bb7161 |
| 2026-12-01 | L2 live fix Worker delivery | PKG-L2-LIVE-FIX-20261201; T3 run 2 completed 13:55:32 UTC | 4 MiB route-scoped decoded/wire cap; all-position aggregate regression; 74 focused tests PASS reported, 0 failed/skipped/non-loopback; QA and Owner FRESH pending | a795203a616bfe336546fba8c50f0625a640d41a; four-file diff, frozen paths unchanged |
| 2026-12-01 | II-B1 Worker delivery | WAVE-II-PKG-IIB1-TRIAGE-SIZING-LLM-GUARDIAN-20261201-R2; QA-REQ-NEON-TO-SOL-PKG-II-B1-20261202 | 1052 each mode reported; Sol QA receipt not located | 4ac46a50817611a3d89fe4729771d7580a2de515; f00d9c4479fdcc048b8a05696d65e18718cf6ea68d353d0ce30c6dda4d8f8391 (5/5) |
| 2026-12-01 | II-B2 offline acceptance | QA-RECEIPT-NEON-PKG-II-B2-20261201 | ACCEPTED_OFFLINE; targeted 9/9 independently reproduced by Neon; 1061 each mode Worker-reported; B1 excluded | 272ee55b0d1ba0d32e9629710eaf91913515d825; 098dee2626ac5e5089d55f6fd389634520a7b350b688385d72ead6b7215c3ded (6/6); receipt 078472498f515fdb054a535fa257b29d27a905d5dc057b4f16a29d71a7442672 |
| 2026-12-01 | II-C Owner strategy-core scope | WAVE-II-PKG-IIC-MULTI-STRATEGY-20261202 task prompt; Owner reference 16:04:56 UTC | Macro/sentiment and intelligence reports explicitly deferred; WS conditional | Scoped task prompt included in C seal |
| 2026-12-01 UTC / 2026-12-02 local | II-C strategy-core Worker delivery | WAVE-II-PKG-IIC-MULTI-STRATEGY-20261202; Owner reports completion | 1072 each mode Worker-reported; 6/6 seal verified; independent QA receipt not located; S9 off, no promotion | dccb047f3d4ffd5dfe2a22de22bd960fc4d7aa3b; 19a288e9f731ed2ad500311a9cb4c54f17b490b52a215e9b8685fd6b512ebcfe |
| 2026-12-01 | Layer 2 fix bounded independent acceptance | QA-RECEIPT-NEON-PKG-L2-LIVE-FIX-20261201 (Neon WEB) | ACCEPTED_WITH_BOUNDED_SCOPE. Owner foreground read-only probe reported `{"layer2": "FRESH"}` (USER_SUPPLIED). | a795203a616bfe336546fba8c50f0625a640d41a |
| 2026-12-01 UTC / 2026-12-02 local | Original II-B1 independent review | QA-RECEIPT-SOL-PKG-II-B1-20261202 (Sol WEB) | HOLD_CORRECTIONS_REQUIRED on F01–F06. Historical disposition retained for the original AGY-B revision. | 4ac46a50817611a3d89fe4729771d7580a2de515 |
| 2026-12-01 UTC / 2026-12-02 local | II-C strategy-core offline acceptance | QA-RECEIPT-NEON-PKG-II-C-20261202 (Neon WEB) | ACCEPTED_OFFLINE. 1,072 passes per install mode, 10/10 targeted independently reproduced. Owner deferred macro/sentiment IntelligenceEventV1, intelligence reports and WS Sentinel. | dccb047f3d4ffd5dfe2a22de22bd960fc4d7aa3b |
| 2026-12-01 UTC / 2026-12-02 local | II-FIX B1 integration offline acceptance | QA-RECEIPT-NEON-PKG-II-FIX-20261202 (Neon WEB) | ACCEPTED_OFFLINE. F01–F06 closed offline, default-off E2E wiring in `run_radar.py`, 1,091 passes per install mode, 25/25 targeted independently reproduced. Sol WEB F01–F06 confirmation pending. | 766489c76ac86679d90ca128cbf32aa6248c0ba3 |
| 2026-12-01 17:22:01 UTC / 2026-12-02 01:22:01 UTC+08:00 | Owner authorized parallel P1 | Owner authorization in Neon WEB following II-FIX offline acceptance (supplied task reference) | P1-A canonical documentation and local commit closure. P1-B verifies live read-only account access, a real LLM and interactive Feishu E2E. `TRADE=DISABLED`, `HOLDOUT=LOCKED`, `S9=DEFAULT_OFF`. | PKG-P1-DOCS-SYNC-20261202 and PKG-P1-LIVE-E2E-ACCEPTANCE-20261202 |

## Evidence interpretation rules

- A receipt ID identifies a review artifact; it does not expand the accepted scope.
- A Controller closeout binds the reviewed evidence and exact scope; it is not a new Owner grant.
- A hash identifies bytes; it does not prove runtime behavior or permission.
- Private evidence paths, grant contents, raw logs, local host paths, and private T3 links are intentionally excluded from this public ledger.
- Append a new row for each material Owner decision, independent QA disposition, Controller closeout, or accepted release identity. Do not rewrite prior decisions to make later status appear contemporaneous.

- **2026-12-02 03:15 UTC — G0 Consolidation QA & G1 Live 8-Route Probes:** Neon WEB accepted `feat/v1.2-consolidated` (`69bd108be79dfbf51566efb6211d85f09c5356f1`, `1127/1127` dual-mode, 25/25 targeted reproduced) under `QA-RECEIPT-NEON-PKG-V12-CONSOLIDATED-20261202` (`e26d43f2...`), closing Sol `C01`/`C02`/`C07`/`C08`. Owner-authorized temporary live read-only probes on `69bd108` passed for `/fapi/v1/openOrders`, `/fapi/v1/openAlgoOrders` (`59e2d471...`), `/fapi/v1/userTrades`, `/fapi/v1/income`, and `/fapi/v1/allOrders` (`c849d5d1...`) with temporary approvals removed and production approvals unchanged. G4 read-only scientific design (`PKG-G4-CERTIFIED-OI-PREREG-DESIGN-20261202`) dispatched to Codex Sol (`TRADE=DISABLED`, `HOLDOUT=LOCKED`, `S9=DEFAULT_OFF`).

- **2026-12-02 03:27 UTC — Documentation evidence reconciliation (not a new QA acceptance):** G0 candidate 69bd108be79dfbf51566efb6211d85f09c5356f1 and its two parents verified; frozen seven paths zero diff. G0 manifest e2966d18acdd681fd04c304b1e8edd1ed5dc81e409ec56630c681b35a45438c8 (5/5) and Neon detached receipt verified. P0 accepted receipt now present. G1 Step 1 initial FAIL_BLOCKED/CA_BUNDLE_PIN_MISMATCH retained, R2 PASS for both open-order sources and FRESH account; Step 2 three individual SYNC_COMPLETE results but aggregate PARTIAL_OR_FAIL. This qualifies the prior 03:15 summary: do not label full G1 PASS pending reconciliation. Step 1 and Step 2 manifests verified 2/2 and 1/1. G4 PKG-G4-CERTIFIED-OI-PREREG-DESIGN-20261202 delivered three report payloads, manifest 041ebb1572b7e49cd76e5ccb0db75db862e7e97ce14bf9ea5f95eac9e0074da4 (3/3). Independent design QA and Owner preregistration pending. No trial, deployment, activation, or new authority.

- **2026-12-02 05:06 UTC — Path A closeout.** Neon WEB accepted G4 design under `QA-RECEIPT-NEON-PKG-G4-DESIGN-20261202` (`ACCEPTED_DESIGN_ONLY` with pre-enrollment notes N1–N4). `RECON-NEON-PKG-G1-STEP2-20261202` reconciled the inline probe enum mismatch while preserving the original Step 2 receipt. Static CA pinning and natural nonzero-position protection remain open. Neon WEB accepted G2 offline under `QA-RECEIPT-NEON-PKG-G2-NATIVE-5SYM-20261202`; the Owner-authorized Path A fast-forward advanced `feat/v1.2-consolidated` to `d90b7810df097a39dc425a5d24f03acacb1c028b`. The Owner also authorized disjoint Path B (`PKG-G3-STATIC-CA-5SYM-PREFLIGHT-PLAN-20261202`) for offline planning on AGY-B, with Sol WEB QA. Receipt hashes and operating limits are in [Project State](PROJECT_STATE.md#13-path-a-closeout-and-active-path-b-2026-12-02-utc).
- **2026-12-02 08:20 UTC — G4 OI & G2.5 UX Offline Acceptance, Main Fast-Forward (`a26b1b71`) & Host Installed-Stopped:** Neon WEB accepted G4 Certified OI (`QA-RECEIPT-NEON-PKG-G4-OI-IMPL-20261202`, `2a998532...`, `20b26513`, 145/145 targeted incl. Radar) and G2.5 Daily-Use UX (`QA-RECEIPT-NEON-PKG-G25-DAILY-USE-UX-20261202`, `80cfccf7...`, `a26b1b71`, 1158/1158 dual-mode incl. 99 Radar, 365d standing read-only TTL, `bootstrap_daily_use.py`, `release_manifest.json` `1049e7ff...`). Following Sol WEB `QA-RECEIPT-SOL-PKG-G3-PLAN-20261202` and Owner pragmatic triage, `feat/v1.2-consolidated` was fast-forwarded to `a26b1b71` (7 frozen paths 0 diff) and installed-stopped on host (4 wheels `1.1.0.dev0`, 7 `0600` scripts, RC3 backup preserved, 0 active timers). `TRADE=DISABLED`, `HOLDOUT=LOCKED`, `S9=DEFAULT_OFF`, `M_global=19`.

- **2026-12-02 08:57 UTC:** Joint roadmap QA-RECEIPT-NEON-PROPOSAL-G4R-V2-20261202 CONCUR_WITH_AMENDMENTS; detached seal verified. Owner Wave 1 adoption 09:18:57 UTC per handoffs. Separate L1 engineering/L2 advisory/L3 economic qualification; B2 control/rollback; separate Study 1 and Study 2.
- **2026-12-02 10:02 UTC:** Track 1 QA-RECEIPT-NEON-PKG-V13-W1-ENGINE-CORE-20261202 ACCEPTED_OFFLINE at dc19a9f385d674f5a7148ff330878e4171ce6ed8; 65 targeted reproduced; 4/4 manifest bb58b12c3e9864c9bd71865bdb5feaae3601199a64b336755b45953b6b56e990. Extended hourly weight corrects zero-weight proposal.
- **2026-12-02 10:22:22 UTC:** Owner authorized bounded Track 2 and Track 3 R2 corrections per sealed task contracts responding to Sol HOLD receipts. R2 deliveries a3c5362 (4/4 seal) and f0561a5 (6/6 seal) observed at 10:46 UTC; independent Sol acceptance not observed.
- **2026-12-02 10:38:48 UTC / 10:45:22 UTC:** SCI-01 report-only authorization and Neon XHigh routing per sealed task prompt, AGY-B / Sol QA; ARCH-01 deferred. No trial authorization.
- **2026-12-02 10:46 UTC:** Direct metadata/status inspection confirms v1.2 a26b1b71 clean, installed distributions 1.1.0.dev0, Hermes active, named Radar/Guardian timers and ingress service not found. No new operational qualification. Documentation-only reconciliation.
- **2026-12-02 12:40 UTC — QUANT v1.3.0 Wave 2 Acceptance, Main Fast-Forward (`e447fa74`), SCI-01 Design Acceptance & Host Installed-Stopped:** Neon WEB accepted Wave 2 (`QA-RECEIPT-NEON-PKG-V13-W2-RELEASE-20261202`, `63bbf41d...`, `e447fa74`, 1215/1215 dual-mode incl. 99 Radar, 65/65 Neon reproduced, all 4 packages `1.3.0`, `release_manifest.json` `a2909aa4...`, `T2-F01-R2`/`T2-F03-R2` closed, 7 frozen paths 0 diff). Sol WEB accepted SCI-01 design (`QA-RECEIPT-SOL-PKG-V13-SCI01-20261202`, `ACCEPTED_DESIGN_ONLY`, `SHA256SUMS` mode `0600`). Fast-forwarded `feat/v1.2-consolidated` to `e447fa74` and installed `1.3.0` on host (`INSTALLED_STOPPED`, 8 `0600` scripts, RC3 & v1.2 backups preserved, `verify_runtime_release` PASS, 0 active timers). `TRADE=DISABLED`, `HOLDOUT=LOCKED`, `S9=DEFAULT_OFF`, `M_global=19`.

- **2026-12-02 11:00:18 UTC:** Owner authorized Wave 2 per sealed task referencing Sol W1 combined R2 review. Track 2 residual fixes included in e447fa74, Track 3 bar replay scoped.
- **2026-12-02 Wave 2:** Neon QA-RECEIPT-NEON-PKG-V13-W2-UNIFIED-TAKEOVER-AND-RELEASE-20261202 ACCEPTED_OFFLINE; 65 targeted reproduced, 1215/1215 per mode Worker-reported; seal 0017120526bdc24f6da7de566466c8892f73245c1330a8cf75b5c84e0472b701 (6/6). SCI-01 accepted design only per committed record and EXP-0 task; standalone receipt unavailable.
- **2026-12-02 14:06:57 UTC:** Owner authorized EXP-0 (Codex Sol High) and ARCH-01 (Codex Astra XHigh) read-only reports, Neon QA. Deliveries sealed 3/3 each; independent acceptance pending. No implementation or trials.
- **2026-12-02 14:33 UTC:** Direct inspection confirms clean e447fa74, 1.3.0 installed, Hermes running, Radar/Guardian timers enabled/active. Early operational evidence inherited from Worker reports; G3 not qualified. Docs-only sync, no new grant.

- **2026-12-02/03:** ARCH d0d8110 and EXP0 7c0496f isolated implementations delivered; limited acceptance supplied in authorized consolidation contract. afbf62d9 two-parent isolated candidate sealed 17/17; editable 1078 passed/211 failed, wheel and manifest pending. No main update. T1 first preflight HOLD on conflicting SHA assertion, no tests; original 4/4 seal verified.
- **2026-12-03:** GUARDIAN-DIAG-RO sealed 5/5; Worker reports 9/35 and 5/34 capture failures and 14/14 critical NOT_SENT. Guardian P0 authorized bounded remediation delivered (3/3 seal); 136 passed/3 failed and temporary commit 2dc7373 reported, linked branch still at base. No deployment.
- **2026-12-03:** CLIENT-01 606621d5 (10/10 seal), EXP0A afb55ac1 (5/5), v1.4 onboarding cb47a0e4 (5/5) delivered, independent QA pending. No empirical run, promotion or registry mutation.
- **2026-12-03 01:56 UTC:** Direct metadata inspection: clean e447fa74 main, installed 1.3.0, Hermes running, Radar/Guardian enabled active timers. Documentation reconciliation only; no new operational qualification or authority.

- **2026-12-03 morning:** T1 WSL Run 2 afbf62d9 final editable/wheel 1289/1289, manifest f1c634092e8278ea8af27e0ee5bc80f857f4e2bce330d53b589696d50afb2970; 4/4 updated seal a54c4c5fa1d0a12da17f6512b7f55f2ab3118038d5ee6db5e26a8e4aa560ced8; historical Run 1 preserved. Later SCI-02A task references accepted A; standalone reviewer receipt unavailable.
- **2026-12-03 morning:** Guardian P0 durable branch 2dc7373, updated 3/3 seal e074f1110d4c3bbb894abb1a9e2d6ea1474f8bc88a3eef4a2b9bafa59161d48e; 136/3 unchanged, Controller acceptance pending in inspected handoff.
- **2026-12-03:** CLIENT-01 C task quotes Sol ACCEPTED_OFFLINE_SCOPED for 606621d5. C a59cf916 delivered 11/11 seal 0699600a63e813a6c7f4dd274babde011badf6c4f98a12137c234b45fec9caf9; 373/2, 12 deselected, Sol QA pending.
- **2026-12-03 05:01-05:02 UTC prompt timestamps:** SCI-02A/B/C task contracts cite CONVERGENCE-SOL-NEON-V14-SCIENCE-FIRST-20261203 Owner authorization. Prompt seals verified, no delivery observed at 05:12 UTC; no empirical authorization. A base 016582e merges accepted-by-reference EXP0A into A, C and B reference afbf62d9.
- **2026-12-03 05:12 UTC:** main e447fa74 clean and installed 1.3.0 unchanged; active Hermes/Radar/Guardian, Guardian oneshot still activating at sample. Documentation-only update.

- **2026-12-03 08:14 UTC — Three-wave strategy-line planning synchronization (documentation-only):** Owner requested synchronization of the Neon/GPT Wave 1/2/3 plan. The seven-day cutoff is 2026-12-10 UTC. Source inspection found W1-A base merge `a46c82cc` (parents `66173ab` and `9632553`), W1-B base `afbf62d9`, Guardian candidate `2dc7373`, and CLIENT-01 candidate `a59cf916`. The plan and current statuses were recorded in the canonical roadmap, queue, project state, research policy, architecture, governance and bootstrap documents. This entry does not assert new execution authorization, QA acceptance, trial enrollment, merge or release. Current `M_global=19`, DSR increment `0`, F2-B closed and Holdout locked remain unchanged.

- **2026-12-03 — Owner R4.3 permanent routing revision:** replace the earlier GPT/Gemini 60/40 engineering preference with approximately equal substantive T3 workload across Codex, AGY-A and AGY-B. Spread independent parallel lanes across distinct suitable accounts, justify deviations and retain coequal Controllers and cross-family QA. Quota/effort adjustments are conversation-local unless the Owner explicitly changes permanent policy. Existing task contracts, evidence, scientific gates and R5 admission remain unchanged. Documentation only; no task reassigned or dispatched.

- **2026-12-03 12:14 UTC checkpoint:** W1-A 43e77cc and W1-B 0dfd693 corrected and merged c147e39; downstream sealed task references acceptance. Projector 0afbf60 251 reported passes; W2 task references its QA. Original SCI-02B 5/5 and R2 addendum verified; four branches resolved and V2 reserve/access count distinction recorded.
- **2026-12-03:** initial W2-A single-use blind grant used at Stage 0, HOLD_DATA_SCHEMA_MISMATCH on +1..16 ms funding offsets; 6/6 seal verified, R1/R2 not run. W1.5B 2772cbe 261 PASS Worker-reported, 4/4 seal verified; fresh authorization after independent QA required. Guardian 6a0259c 139 PASS reported, 4/4 reconciliation seal verified; no deployment. Main e447fa74 and installed 1.3.0 unchanged at observation. No new trial, no dispatch by documentation sync.
- **2026-12-03 12:15 UTC — Three-lane independent QA closure & Wave 2 R2 authorization:** Neon WEB issued `QA-RECEIPT-NEON-PKG-V14-W15B-FUNDING-JITTER-20261203` (`ACCEPTED_OFFLINE_SYNTHETIC`, `2772cbe04972249c84b2a6d677607cb8023da81c`, `261/261` reproduced, seal `12957625...`) and `QA-RECEIPT-NEON-PKG-V13-GUARDIAN-P0-R2-20261203` (`ACCEPTED_OFFLINE_SCOPED`, `6a0259c184adc6c2bd7ec907cd5c05c10c88e0a5`, `130/130` reproduced / `139/139` Worker, seal `9a8a0f8a...`, `G-F03` rollback note retained). Sol WEB issued `QA-RECEIPT-SOL-PKG-V13-CLIENT01-RUNTIME-INTEGRATION-20261203` (`SOURCE_AND_CONTRACT_PASS / INDEPENDENT_REGRESSION_PENDING_RESOURCE_LOCK`, `a59cf916851ea77edea172eef0b5923081cfc2e2`, seal `0699600a...`, integration items `C-INT-01/02/03`). Owner signed `OWNER-AUTH-W2-R2-GATE-R1R2-BLINDED-DEV-20261203` (pinned `2772cbe0`, contract SHA-256 `7b55ea36...`, zero outcomes, zero Holdout, `M_global=19`); Wave 2 R2 is `RUNNING` on T3 Codex (`4/7` partitions admitted cleanly at `12:54 UTC`).
- **2026-12-03 12:56 UTC — Sol stage quality audit, Guardian P0 escalation, pragmatic governance & `TRADE-01` product extension:** Adopted `PLAN-QA-SOL-NEON-V14-TRADE01-20261203` and froze compact shared interface contract `ARCH-TRADE01-OWNER-CONFIRMED-EXECUTION-V1` (`docs/architecture/TRADE_EXECUTION_CONTRACT.md`). Sol's 2-hour live systemd check observed Guardian `31/120` failures (`25.83% > 10%`), escalating `P0-A` emergency `A+B` release evaluation ahead of `EXP-1` and `TRADE-01`. Adopted prospective Pragmatic Quality Governance (package-level authorization, incremental diff review, bounded within-package offline retry, no cosmetic/jitter blocks) and pre-release offline-qualified `TRADE-01` (`TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`, `LIVE_TRADING=FALSE`, `AUTONOMOUS_TRADING=FALSE`). No live trading, credential access, deployment, or new Worker dispatch occurred by this documentation update.

- **2026-12-03 — Owner permanent proportional-governance revision:** formalize PRAGMATIC_PROPORTIONAL_GOVERNANCE in ROLE_AND_DELIVERABLE_CONTRACT section 3.1 for audit, planning, QA, task-prompt authoring and execution. Avoid unnecessary defensive language, institutional ceremony, invented restrictions, repeated approvals and duplicate reviews. Use materiality-based blocking/non-blocking/advisory findings, delta review and authorized package-level offline work. Preserve actual hard gates, evidence integrity, independent QA, R4.3/R5 and sealed historical contracts. Documentation only; no new execution authority.

- **2026-12-03 21:25 UTC+08:00 supplied Neon plan, synchronized after 22:00 metadata inspection:** refine four-lane sequencing: P0-A A+B emergency release separate; P0-B R2 5/7 admission progress supplied, final seal absent; P1-A one unchanged CLIENT-01 regression then one package-level grant for three balanced TRADE-01 offline lanes; P1-B TRADE-01-INT and FINAL-INTEGRATION-ABC-SCI-TRADE. Day-7 incomplete science defaults NO_STRATEGY_CHANGE. R3 reserved capacity versus counted access kept distinct. Main e447fa74 and installed 1.3.0 unchanged at inspection. No tests, new QA, dispatch, merge, credential or service changes by this documentation sync.

- **2026-12-03 16:10 UTC documentation synchronization:** record supplied PLAN-NEON-SOL-V14-MASTER-FINAL-20261203 and SCI-03 Phase A/B contract; PROP-NEON-SOL-V14-PRAGMATIC-EXEC-20261203 remains an inactive authorization proposal. W2 R2 sealed report directly verified 8/8, INCONCLUSIVE, digest 825ef7c4236fc1bb087ede1ebb3e4163f6229422259ce289e6918c97c87054d2; no independent result acceptance. TRADE B/C task prompt seals verified; exact grant/execution not independently verified. Master sequence supersedes previous four-lane plan; no execution, source or deployment changes.

- **2026-12-05 UTC+08:00 — v1.4 deployment and v1.5 Wave 1 synchronization:** direct main/manifest e0ed3b05, 167/167 payloads match, recurrence pin matches, latest Radar/Guardian exit success; Hermes loopback listener and daily-use files present (registration not verified). R2 and Phase A accepted dispositions retained from section 24. Track A d7c84dc seal 133d374b 5/5 (208 broader pass, one historical pin deselected), Track B 26ad71b seal f4ad4858 4/4 (34 pass), CLIENT-02 cb5da34 seal c2d65af8 5/5 (290 pass). Independent QA pending. Track C delivery not observed. Prior historical opportunity replay and exact original observation windows consolidated in roadmap section 14; SCI-EXIT-01/03 foundation delivered, SCI-EXIT-02 proposed. No source, service, trial, authorization or task dispatch changes.

## 2026-12-05 continuation

| Date (UTC) | Decision / event | Receipt or authority | Accepted scope / result | Evidence digest |
|---|---|---|---|---|
| 2026-12-05 | CLIENT-02 R2 production baseline | Installed manifest, protected main | 787e07e; distribution 1.3.0; V4 enabled, native provider absent at latest inspection | e396596d12a72386ef41aa1fc7b8074f1868c69679c5bbe6fa22e000ac9916e3 |
| 2026-12-05 | v1.5 component acceptance / simplified CLIENT03C plan | RECEIPT-NEON-SOL-V15-CLIENT03C-NATIVE-AI-ADVISORY-20261205 | A d7c84dc, B 8cc3ffa, C fb46771, Lane 2 02d2a4b, Lane 3 204e7ac, V5 54452d7 accepted offline; one integration, one bounded release decision | 503bae04f3c261ca26932294d9aecb4833ce8daf2fccc2e48124a0b49e6c5a7d |
| 2026-12-05 | H1 L1 R2 | QA-RECEIPT-NEON-PKG-V15-H1-L1-BLINDED-FEASIBILITY-R2-20261205 | S01 L1 PASS 313 fills; S02 L1 INCONCLUSIVE 1 matched pair vs 60, no enrollment | 548c8122411051330f61b26046f8c2513091a6e9ce5563c0057b9ccdb805d2e8 |
| 2026-12-05 | H1 S01 Stage 2A | QA-RECEIPT-NEON-PKG-V15-H1-S01-GATE-R3-STAGE2A-20261205 | ACCEPTED_EMPIRICAL_STAGE2A / L2_FAIL / BRANCH_1_NO_STRATEGY_CHANGE; M_global=20, DSR_INCREMENT=+1; Holdout locked | e9ded225b056d330643e218463f520ff3b5df992e14588034c3eb5974665c80f |
| 2026-12-05 | CLIENT-03B strict Option B final QA | QA-RECEIPT-SOL-PKG-V15-CLIENT03B-OPTIONB-F01-FIX-20261205 | 13f67338 ACCEPTED_OFFLINE / OPTIONB-F01 CLOSED; 167/167 + 9/9 independent; no native call | bd966ff2ab2ea05ca3f4158097ecbe03f5ff2844db3d83a6ebe994b3ff75d3d4 |
| 2026-12-05 | Stage 2 consolidated integration | PKG-V15-STAGE2-CONSOLIDATED-INTEGRATION-20261205 | T3 RUNNING on AGY-B; five accepted tips on 787e07e, Sol QA pending delivery; new trial increment zero | No final evidence or candidate yet |
| 2026-12-05 | Stage 2 consolidated Worker delivery | PKG-V15-STAGE2-CONSOLIDATED-INTEGRATION-20261205 | d054f95b03c60369fdcbb0753c7a7cf57381b327; all five ancestors, 3/3 seal, Worker 1227 editable / 281 targeted wheel PASS; Sol QA pending, not deployed | fe85da42e1f81c20d10e8f47d253ccc375b293e3ba6684d336acf1da745dab78 |

## 2026-12-06 continuation

| Date (UTC) | Decision / event | Evidence / scope | Digest |
|---|---|---|---|
| 2026-12-05 | Stage 2 accepted | QA-RECEIPT-SOL-PKG-V15-STAGE2-CONSOLIDATED-INTEGRATION-20261205; d054f95, 122 independent wheel tests, 160 source files match; conversation receipt | Worker seal fe85da42e1f81c20d10e8f47d253ccc375b293e3ba6684d336acf1da745dab78 |
| 2026-12-05 | v1.5 release Worker delivery | PKG-V15-BOUNDED-RELEASE-AND-CANARY-20261206; d054f95 installed, exclusive native daily-use, deterministic V5 ACK, canary open; new OPS observation 17:32:06 UTC | b7a671cb376134113298834973a51cded7a1dcbec910b6666d81ce8dcaeda3dd |
| 2026-12-06 | Runtime diagnosis | PKG-V15-RUNTIME-AI-DATA-H3-QUALIFICATION-20261206; polling timeout and projection defect, H3 wiring gap, RSS observation open | 6750ce8bbbdb2ef8dd299bd7699a4c75fd982cf41653f37aab92b054aa3c8c01 |
| 2026-12-06 | Workspace cleanup and docs sync | PKG-CLEANUP-02-03-REORG-AND-GITHUB-SYNC-20261206; 65f2a80, docs c3051e0, canonical quant root, public main default | f39b44729400806aa408ee4ce6aa55e2c9bda4769af20b4bcffaef113cf641b5 |
| 2026-12-06 | v1.5.1 installed | PKG-V151-BOUNDED-HOTFIX-RELEASE-AND-LIVE-CANARY-20261206; fae80a2, provider completed, verifier rejected token budget, deterministic V5.1 SENT, final QA pending | 016fb3e9d79adbae09773ab152befd792d2d98795d5d31a5b4bf4d25034e5190 |
| 2026-12-06 | Wave B blind delivery | PKG-V15-WAVEB-FIX-AND-BLIND-FEASIBILITY-20261206; 295eb29, 273 Worker PASS, common faithful exit cohort zero, zero trial increment; Sol QA pending | 937a7abf4a229fb0fa71ecc615888d25d0cdef0a9e6c0c5bf7f3cdaeeb81413d |
| 2026-12-06 | CLIENT-05 Sol design delivery | PKG-V15-CLIENT05-V52-SOL-DESIGN-20261206; bac0a6c, offline comparison, Neon QA pending | 5b1269b1720e1f492480515e996aa19a1222d33b29cee70352429a5d12d61eac |
| 2026-12-06 | CLIENT-05 Neon design delivery | PKG-V15-CLIENT05-V52-NEON-DESIGN-20261206; 5a28908, offline comparison, Sol QA pending | 69fd9dab6da1014504af5d02e98cbc5c703025daf70179b49e4d0376b80ad4e9 |

Documentation sync: current local source/manifest/config/service metadata directly inspected and twelve Worker seals verified. No new QA acceptance, trial, deployment or source publication. Actual release preceded the previously planned v1.4 soak endpoint; superseding authorization was not verified here; retain actual timestamps and unresolved closeout rather than infer a PASS.

## Owner-directed conversation routing — 2026-12-06 11:30 UTC

Owner-directed routing (2026-12-06 11:30 UTC): existing Sol WEB leads CLIENT-05 product/UI, Neon QA; joint OPS-01 audit; Neon leads science, new Sol WEB performs independent QA; Owner controls deferred H4 and TRADE-01 activation. This is task-level coordination, not permanent hierarchy. Do not duplicate the active UI task. CLIENT-05 Codex RUNNING observed; Wave B candidate and seal rechecked. New Sol starts Wave B delta QA, then joint H2-A and SCI-EXIT-02 planning. No new QA verdict, deployment, outcome access or dispatch.

## 2026-12-07 — Current progress and priority reset

Documentation reconciliation against T3, local Git, sealed evidence and host runtime. Production main remains fae80a266c15dbded0f439388b8273a397c98755 (v1.5.1). V6 integrated product candidate f514f074 is delivered with Worker-reported 522 tests and 256 browser layouts; 101/101 evidence entries verified, independent Sol/Codex QA pending. CLIENT-07 parent remains an unaccepted dependency.

OPS-01 24h window elapsed. The window crossed the d054f95 -> fae80a2 release at 2026-12-06 09:09:11 UTC+08; version-split Radar/Guardian failures, Guardian SENT/NOT_SENT counts and Hermes memory are recorded in PROJECT_STATE Section 29. Native Gemini call completed but failed advisory token verification; the one deterministic card SENT had zero model calls. OPS qualification remains open.

Scientific closeouts: H2-A, N2, N3, SCI-EXIT-02 V2.1 and SCI-EXIT-04 are L2_FAIL / NO_STRATEGY_CHANGE; N2-HEDGED hard-killed at zero trials. FLOW_VOL_TREND_V1 is L1_PASS at zero trials and becomes the next candidate for Sol independent QA and Neon-led prospective Stage 2A design. Wave B source blockers were later reported fixed, but independent blind-feasibility counter/provenance certification remains open.

Latest sealed N3 handoff reports M_global=29 and DSR_INCREMENT=+10 from 19; ledger reconciliation remains required before another reservation. HOLDOUT locked, B2 frozen, S9 off, F2-B closed and TRADE_MODE disabled. No new trial, release, deployment or registry promotion was authorized by this documentation update.

## 2026-12-07 — Evidence reconciliation after the priority reset

| Event | Authority or evidence | Scope |
|---|---|---|
| V6 runtime closure `57ff2ef` | `QA-SOL-V6-RUNTIME-CLOSURE-20261207`; seal `6c68c736...` | ACCEPTED_OFFLINE for delta only; 540/540 independent tests. No runtime or parent acceptance. |
| Scoped V6 visual/interaction check | Owner authorization and existing Sol product conversation, 2026-12-07 | At most six simulated successful sends under the test grant; controller reported six sends. No final callback or release acceptance found. |
| FLOW readiness `dd19c1b` | `PKG-V15-FLOW-STAGE2A-READINESS-20261207`; seal `800082aa...` | V2 protocol and reconciled M=29 snapshot; zero new empirical trials in prep. |
| FLOW Trial #30 `92080ea` | `PKG-V15-FLOW-STAGE2A-TRIAL30-EMPIRICAL-20261207`; seal `641ac249...` | Completed T3 Worker delivery, L2_FAIL / NO_STRATEGY_CHANGE reported; separate working ledger M=30, independent review pending. |
| Crowding prep `64bfe11` | `PKG-V15-CROWDING-EXHAUSTION-PREP-20261207`; seal `9476a754...` | Offline preparation, zero trials; independent QA pending. |

## 2026-12-07 — Evening receipt index

| Event | Evidence reference | Disposition |
|---|---|---|
| FLOW Trial #30 `92080eaf` | `QA-RECEIPT-SOL-WEB-TRIAL30-20261207` | ACCEPTED_OFFLINE; L2_FAIL / NO_STRATEGY_CHANGE; ledger M=30. |
| Crowding Trial #31 `f758480b` | `QA-RECEIPT-SOL-WEB-TRIAL31`; seal `9a85b05b...` | ACCEPTED_OFFLINE / L2_PASS; ledger M=31, Stage 2B candidate only. |
| V6 Visual remediation `5d9ad7c8` | `QA-RECEIPT-NEON-WEB-V15-V6-VISUAL-REMEDIATION-20261207`; seal `1e13b90d...` | ACCEPTED_OFFLINE; no native or release acceptance. |
| V6 Native candidate `dfca8afd` | `QA-RECEIPT-SOL-WEB-V15-V6-NATIVE-ACCEPTANCE-20261207`; seal `58770ca9...` | Author-side PARTIAL; live acceptance blocked; prior temporary setup restored. |
| S1 Shadow Platform `f0478e06` | `QA-RECEIPT-SOL-WEB-V15-S1-S2-20261208`; seal `a958ddd4...` (`5/5`, `50/50` PASS) | PARTIAL_ACCEPTANCE: 4 stdlib contracts & `portfolio_risk_engine` ACCEPTED_OFFLINE; Stage 2B activation HOLD pending `S1-F01..F04`. `M_global=31` unchanged. |
| S2 Alpha Pipeline & Wave B `29dd9bba` | `QA-RECEIPT-SOL-WEB-V15-S1-S2-20261208`; seal `6b18fab2...` (`7/7`, `65/65` PASS) | PARTIAL_ACCEPTANCE: Wave B `CLOSED_WITH_HISTORICAL_LIMITATIONS`; DSR conditional computability verified (`k=2` native / `k=3` sensitivity); Trial #32 runner remediation `S2-F01..F03` + `S02-V2-ATR-FLOOR` prep required. `M_global=31` unchanged. |

## 2026-12-08 (UTC+08) — Morning receipt index

| Event | Evidence reference | Disposition |
|---|---|---|
| V6 R4 color polish and live send `1155d667` | `PKG-V15-V6-AZRAEL-LIVE-VISUAL-R4-20261208`, `PKG-V15-V6-FINAL-TONE-POLISH-20261208` | 6/6 Feishu ACKs; 36/36 sealed files; Owner R4 phone visual pending; callback and PATCH not run. |
| CLIENT06C Neon re-QA `ac501e4c` | `PKG-V15-CLIENT06C-NEON-REQA-20261207` | Independent ACCEPTED_OFFLINE; four P1 issues and three local refinements closed. |
| S1-R2 `01d2cd2b` | `PKG-V15-RESEARCH-SHADOW-PLATFORM-S1-R2-20261208` | Codex Sol Worker reports 71 tests; 4/4 sealed files; independent Neon review pending. |
| S2-R2 `d4b4dfaf` | `PKG-V15-ALPHA-PIPELINE-WAVE2-S2-R2-20261208` | AGY-B Worker reports 69 tests; 5/5 sealed files; Sol WEB route subject to executed-family verification; no new trial. |


## 2026-12-08 — Post-QA research status reconciliation

| Event | Authority / evidence | Disposition |
|---|---|---|
| S1-R2 capture remediation 01d2cd2b | Owner-provided independent QA status; task PKG-V15-RESEARCH-SHADOW-PLATFORM-S1-R2-20261208 | ACCEPTED_OFFLINE; two P2 limitations (F02 timestamp provenance and HANDOFF.md absent from SHA256SUMS) deferred to Stage 2B wiring; no standalone microtask. |
| S2-R2 runner remediation d4b4dfaf | Owner-provided independent QA status; task PKG-V15-ALPHA-PIPELINE-WAVE2-S2-R2-20261208 | PARTIAL_ACCEPTANCE; 69/69 Worker tests and ruff pass; S2-F01 closed; S2-F02/F03 remain P1 at this exact revision. Downstream fixes on 3d7d605d await independent Sol QA. |
| Trial #32 Option B | OWNER-AUTH-V15-S02-V2-ATR-FLOOR-TRIAL32-20261208; PKG-V15-S02-V2-ATR-FLOOR-TRIAL32-EMPIRICAL-20261208 | Worker COMPLETE; L2_FAIL / NO_STRATEGY_CHANGE; M_global 31 -> 32; DSR_INCREMENT +12 -> +13; primary DSR 0.2081; no retry or strategy change. Independent Sol QA pending. |
| Documentation V2 | QA-DOCS-V2-NEON-20261208; Owner authorization in current project conversation | ACCEPTED by independent Neon WEB; documentation-only V2 integrated into docs/engineering and pushed to origin under Owner authorization; no runtime or research state change. |

## 2026-12-08 — 15:00 (UTC+08) incremental receipt reconciliation

| Event | Evidence reference | Disposition |
|---|---|---|
| V6 R4 1155d667 visual signoff | Owner R4 feedback; sealed provider receipt | Visuals accepted by Owner; 6/6 send ACKs. No callback, same-card PATCH, or release inferred. |
| V6 native acceptance path | PKG-V15-V6-INTERACTION-RELEASE-QA-20261208; PKG-V15-V6-LIVE-INTERACTION-ATTEMPT-20261208; PKG-V6-DUAL-ENV-RELAY-20261208 | Offline 84489bdd accepted by source report; live attempt blocked; 0aa75ae1 dual-environment foundation accepted offline by source report. Owner selected one-to-one acceptance and separate test/production environments. |
| U1 unified ingress 3182577f | PKG-V6-UNIFIED-FEISHU-INGRESS-20261208; 99/99 manifest entries; Sol Controller review | Owner authorized offline U1. Worker delivered; Controller HOLD on one P1, independent Neon QA pending. No U2 or release attested. |
| Trial #32 scientific and runner QA 3d7d605d | QA-RECEIPT-SOL-V15-TRIAL32-20261208 | Negative result independently supported; full PARTIAL_ACCEPTANCE. F02 still P1; F03 closed within scope. Executed model family and original pre-outcome approval chain unverified. M_global=32. |
| Orthogonal Alpha L1 | PKG-V15-ORTHOGONAL-ALPHA-L1-SCREENING-20261208 local summary | Two reported L1 passes and zero counted trials; exact-head delivery and independent QA not verified. No eligibility change. |

## 2026-12-08 — 20:34 (UTC+08) product and Hybrid ML transition

| Decision / evidence | Source | Disposition |
|---|---|---|
| Personal-use release before full Hybrid ML research | Owner conversation; Neon independent cross-audit supplied by Owner, ACCEPT_WITH_MODIFICATIONS | Product closure and data preparation in parallel. Multi-mechanism research, not trend-only or meta-label-only; B2 compulsory comparator, not exclusive opportunity pool. |
| U1 and V6.1 | a6c843a ancestor of 89eef907; U2 138/138 seal, V6.1 25/25 + later 3/3 seals | Sandbox delivery confirmed in receipts, latest send 20:21; device and exact-head QA pending; no production release, PATCH or AI acceptance inferred. |
| Research remediation / L1 | ab0a35e2 4/4; 549d8353 6/6; prior Sol technical reviews | Scoped F02 bypass fix accepted; caller gap; L1 PARTIAL_ACCEPTANCE/HOLD, VOL_COMP drop. No new trial. |
| DATA-01 / DATA-02 | Owner-authorized parallel dispatch, T3 responses at 20:30 | AGY-B Hydrogen Medium / Neon High; auto-accept-edits; Sol QA; both STARTING and workspace ready; no actual model execution verified. DATA-02 requested ab0a35e2, observed fae80a2 initial worktree; reconcile in existing thread. |
| Research priorities | Owner explicitly directs no disproportionate defensive engineering | Core market-data inventory, recovery, PIT and feature engineering; practical targeted QA, no new defensive framework. Full L2/bulk AggTrades/paid archives deferred. |
| T3 Connect recovery | Host logs, status and TCP tests; Owner hotspot/node test; actual MCP calls and dispatch | 7844 connectivity failure, HTTP/2 recovered without TUN. Exact upstream failure locus unverified; no further network intervention needed. |

Documentation sync only; does not grant new tasks, empirical trials, production deployment, or promotion.

## 2026-12-08 — 21:00 (UTC+08) product and data reconciliation

| Event | Evidence reference | Disposition |
|---|---|---|
| V6.2 phone feedback and Sandbox 6455e62 | Owner feedback; PKG-V6.1-MOBILE-DECISION-TERMINAL-20261208 addendum, 4/4 seal | 4H/1H/15m requested, first-send icon mismatch reported. Sandbox send acknowledged; matching initial icon verified in preview. Phone and exact-head independent QA pending; no release, native original-card PATCH or AI qualification. |
| DATA-01 / DATA-02 startup | Earlier T3 run readback; later Owner running report; local branch readback | Original launches failed. Exact identity of subsequently reported running tasks and executed models remain unverified by this check. DATA-02 original base discrepancy remains open. |

## 2026-12-09 — 01:26 (UTC+08) V6.11 production and ML foundation reconciliation

| Decision / evidence | Source | Disposition |
|---|---|---|
| V6.11 freeze and production route | Owner direction; e7df491 / 6dbb830 / c84ca11; freeze and launch seals | UI frozen, production route installed and GitHub main matches. Base offline QA cited by release receipt; hotfix independent QA pending. |
| Production canary | OWNER_UI_CANARY_20261209.json | SENT, provider ACK, five valid facts; supersedes initial no-live-delivery observation for canary only. Scheduled delivery, callback, native PATCH and AI qualification remain separate. |
| AI V3 | 8aad908 | Separate design kickoff, not installed; UI remains frozen. |
| DATA01 / DATA02 R2 | Completed replacement threads; final inventory and 8daa587, 4/4 seal | Delivered; original failed launches and incorrect original base superseded by actual replacement work. |
| DATA03 R2 / ML01 / DATA04 R2 | bff3d95, 258c860d design pin, fc1db68; 5/5, 4/4, 15/15 seals | Wave 1 gap repair + design, Wave 2 full feature materialization; reported DATA03 acceptance; DATA04 and ML01 independent QA pending. Source and feature manifests matched directly. |
| Research next step | ML01 proposed pilot draft | Review data/design; separate Owner decisions for ML02A and ML02B. No Trial #33, no promotion. |
| Network | Dec 8 transport diagnostics, Owner node/reload observations; current T3 list success | Prior intermittent 7844 and ACP failures; exact routing causality not established. No new network changes in this sync. |

Documentation only; no service, strategy, model or execution mutation.

## 2026-12-09 — 09:00 (UTC+08) receipt reconciliation

| Event | Evidence reference | Disposition |
|---|---|---|
| V6.11 UI production acceptance | Owner live card feedback; PKG-V611-HERMES-UI-LAUNCH-20261209 | OWNER_ACCEPTED_LIVE for deterministic UI; retain e7df491 freeze and c84ca11 production baseline. No AI or app-initiated PATCH acceptance. |
| Radar and AI parallel work | Owner decision; PKG-V611-RADAR-PERF-01-20261209; AI worker handoff | Radar 07fdf0f staged, not activated; AI b90bf92 partial offline. Independent QA pending. |
| DATA-04 R2 and ML-01 | Sol exact-head QA reports; DATA-04 R2 15/15 evidence seal | DATA-04 R2 fc1db68 ACCEPTED_OFFLINE; ML-01 architecture accepted, preregistration draft partial. |
| ML-02A and ML-03A | Owner-authorized AGY-B staggered dispatch; T3 readback; PKG-V15-ML02A-BLIND-FEASIBILITY-20261209 | ML-02A delivered at a995ca38 for exact-head QA; ML-03A running at check. Both outcome-blind. ML-02B and Trial #33 not authorized. |


## 2026-12-09 — 09:46 (UTC+08) RADAR-PERF-01 production rollout

| Decision / evidence | Authority / source | Disposition |
|---|---|---|
| RADAR-PERF-01 exact candidate | QA-RECEIPT-NEON-V611-RADAR-PERF-01-20261209; candidate 07fdf0fb0b334762e757d3accc0504db624da1de; manifest SHA256 e909f8a4bbda390037ef9a76a7b80887df21aa4498738e440411c43ded6cf4de | Independent ACCEPTED_OFFLINE; no offline blockers. |
| Production rollout | Explicit Owner approval in current project conversation; live evidence PKG-V611-RADAR-PERF-01-LIVE-ROLLOUT-20261209 | Four exact wheels and pinned runner installed; only release_manifest_sha256 migrated in the recurrence approval. Dedicated verifier credential loaded by Radar service; decision.sqlite normalized to 0600; canonical checkpoint seeded. Preflight and systemd unit verification PASS. |
| First live full plan | 2026-12-09 09:45:15 CST; Radar service journal and post-scan verification | PUBLISHED five symbols; MULTI_HORIZON_COMPLETE; 48 attempts, 63 requests / 93 weight, zero retries; EXACT_CHECKPOINT_HIT; journal_prepare_ms=955; 59.566s CPU, 1.4 GiB peak RSS; service success. No eligible opportunity, no AI V3 call, no delivery. |
| Post-write checkpoint | Separate systemd process with service-scoped credential | EXACT_CHECKPOINT_HIT in 558ms; five latest symbols verified; checkpoint SHA matches the full database bytes. |
| Runtime and rollback | systemd state and sealed rollout evidence | Radar timer active/waiting; oneshot inactive/success; Hermes gateway and unified ingress active. Backup retained. Source main c84ca11 untouched. B2 frozen, HOLDOUT locked, S9 default-off, F2-B closed, TRADE_MODE disabled, M_global=32 unchanged. |

The controlled offline benchmark (34.9619s baseline vs 0.8119s warm) measures the journal-reader hot path, not end-to-end Radar speed. Live full-plan evidence is recorded separately. AI Advisory V3 remains an independent workstream; no AI activation or OPS-01 closure is inferred.


## 2026-12-09 — Three parallel lanes reconciled

| Decision / evidence | Authority / source | Disposition |
|---|---|---|
| V6.11 Radar + AI Advisory integration | Neon final Stage 1/2 QA; local refs 3590c1e, 07fdf0f and eea88d8 | Stage 1/2 accepted offline; joint delta in progress, B03 and B02 open. Keep production deterministic UI and installed Radar unchanged. |
| Hybrid ML Gate 2 | Sol independent feasibility and R1.1 QA; Owner protocol-only grant and T3 readback | ML-02A sensitivity accepted offline, ML-03A R1.1 partial; Gate 2/R1.2 in progress at readback. No new trial or training. |
| Runtime Path & Data Contract Refactoring | Owner portability direction; Neon V1.0 audit; Controller V1.1 | Design revised, not frozen. Inventory and Legacy-compatible slice first; no current-host migration or release approval. |


## 2026-12-09 — 13:00 (UTC+08) integration and foundation checkpoint

| Decision / evidence | Authority / source | Disposition |
|---|---|---|
| Radar + AI V3 | Neon exact-head QA; Owner merge grant; local Git readback | 658b6de ACCEPTED_OFFLINE (213/213), B03 closed offline, merged as 678199d. B02 and OPS-01 remain open. |
| Hermes QUANT deployment | Owner deployment request; sealed deployment receipt, gateway readback | New QUANT plugin and skill deployed from 678199d under existing Hermes v0.23.4, Feishu reconnected. AI V3 inactive; v1.0.0 cutover not performed. |
| Runtime Foundation Phase 0/1 | Neon V1.1 design acceptance; Owner-directed Sol WEB remote implementation; sealed receipt | 1f7a457 implementation with 64cf28d handoff; 18/18 seal. Independent implementation QA pending; no Phase 2 or production migration. |
| ML-03A Gate 2 | Sol R1.2 blocker, Owner repair grant, T3 and R1.2.1 seal | Worker delivered validator repair only. Independent Sol QA pending. No trial, training or eligibility change. |


## 2026-12-09 — 17:00 (UTC+08) Olympus and Hybrid ML checkpoint

| Decision / evidence | Authority / source | Disposition |
|---|---|---|
| Hermes Olympus G-H3/G-H4 | Neon exact-version compatibility QA; separate Owner cutover grant; logs and service/version readback | Offline probe accepted. Cutover underway, no finished cutover or live ACK verified. AI V3 remains inactive. |
| Runtime Foundation V1.2 | Neon architecture audit, Controller closeout | Accepted for design including Hermes compatibility; Phase 0/1 implementation QA open. |
| Hybrid ML repairs | Sol initial independent QA, Owner R3 repair direction, local Git/seals and T3 | Original packages partial; R3 79cea34 and 45ede88 awaiting independent QA. Zero new trials and no outcome access. |
| Remote execution routing | Owner direction and documentation commit aece0be | Existing entry policy now distinguishes Windows host from WSL/Linux work; no new document. |


## 2026-12-09 — 17:54 (UTC+08) on-demand acceptance checkpoint

| Decision / evidence | Authority / source | Disposition |
|---|---|---|
| Hermes Olympus cutover and Feishu G-H4 | Neon QA-RECEIPT-NEON-HERMES-OLYMPUS-CUTOVER-GH4-20261209 and service/version readback | Cutover, rollback readiness, ordinary message and live callback pass within scope. Post-start evidence closeout pending. G-H5 not verified; AI V3 inactive. |
| ML-03B R3 45ede88 | Sol independent regression and local seal/T3 readback | ACCEPTED_OFFLINE; 104/104, empirical mode closed, no ML-03C authorization. |
| ML-02B R4 70c6f04 | Owner scoped repair grant, Sol independent QA and local seal/T3 readback | PARTIAL_ACCEPTANCE / HOLD_BEFORE_OUTCOME; one P1 isolation issue remains. No new trial. |

## 2026-12-09 — 21:00 (UTC+08) scheduled reconciliation

| Decision / evidence | Authority / source | Disposition |
|---|---|---|
| Olympus G-H3/G-H4 evidence closeout | Operator closeout and direct verification of 47 sealed files | Post-start manifest ACTIVE_POST_CUTOVER; existing scoped QA unchanged. G-H5 and original-card AI writeback not verified. |
| Runtime Foundation Phase 0/1 and Runs pin | Batch A handoff and direct Git lineage | Merged into local engineering main 8430c6b; not a live migration. |
| Runtime Foundation + Hermes Closure | Sol independent R2 receipt and Neon R3 sealed delivery | R2 f4b9a56 held; R3 656402d awaiting independent exact-head QA; no merge or release. |
| ML-02B R5 and R6 | Sol independent R5 review and direct local Git/seals | R5 28ab09b9 partial; R6 75a6cbb awaiting independent QA. Preserve HOLD_BEFORE_OUTCOME and zero new trials. |
| Windows Agent fallback | Owner routing update and published docs commit 629c65d | Existing entry policy describes Windows-to-WSL fallback; maintenance automation access scope unchanged. |

## 2026-12-10 — 09:00 (UTC+08) scheduled reconciliation

| Decision / evidence | Authority / source | Disposition |
|---|---|---|
| Runtime/Hermes R3 | Sol exact-head QA, Owner's integration update and Git readback | 656402d ACCEPTED_OFFLINE; merged as 7762b169 with matching tree; closed for offline repair. |
| Runtime Phase 2 wiring | Local and remote Git, Owner production report and read-only runtime checks | 9a7a53bd merged as 81d09536. Runtime configuration present; exact QA, caller adoption and live G-H5 are not inferred. |
| ML-02B R6 | QA-V15-ML02B-SOL-20261209-R6 and 7/7 sealed delivery | ACCEPTED_OFFLINE; prior P1 closed within offline scope. |
| M2 pre-empirical preparation | Sealed M2 handoff at 892ed3c and follow-up Git delta a60c408 | Preparatory delivery predating the separately authorized trials. |
| G-H5 production QA | Sol QA-V15-GH5-AI-ADVISORY-V3-SOL-20261210 on a72cd7c | PARTIAL_ACCEPTANCE / BLOCKED. Auto triggering active; verified output and original-card ACK absent. |
| Trials #33 and #34 | Sol QA-V15-ML-DUAL-EMPIRICAL-SOL-20261210 | Counted at M=34; both FAIL_NO_STRATEGY_CHANGE. Append #34 provenance clarification without rewriting or rerunning. |

## 2026-12-10 — G-H5 QUANT-only R1 authorization

The Owner authorized direct WEB implementation and offline replay of the four G-H5 findings in one isolated R1 worktree on a72cd7c, without T3, push, merge, live model calls or production mutations. Work in progress was directly observed. Candidate delivery and independent QA remain pending; no production acceptance is implied.

## 2026-12-10 — G-H5 R1 independent QA and R1.1 checkpoint

Neon receipt QA-NEON-GH5-R1-20261210 blocked 5b111b4 on two defects and missing independent exact-head full regression; the 66-file R1 seal matched. R1.1 415b87c is a local follow-up with targeted regression logs. Full-suite baseline reconciliation, final evidence sealing and Neon re-review remain open. No merge, deployment or live G-H5 acceptance is implied.

## 2026-12-10 — G-H5 R1.1 acceptance and Sandbox grant

Neon exact-head QA-NEON-GH5-R1_1-20261210 accepted 415b87c offline; 57/57 evidence files verified. NB-02 live read-only ingress access was verified separately from R1.2 application deployment. The Owner granted a bounded Sandbox canary for real analysis, same-card PATCH, provider acknowledgment and revision reconciliation, and requested Codex Sol via T3. The Sandbox run is underway; this neither changes production authority nor establishes live G-H5 acceptance.

## 2026-12-10 — NB-03 Sandbox Owner acceptance and closeout scope

The Owner accepted the live Sandbox UI and functional test on d150377. The checked evidence records verified AI, one same-card PATCH acknowledgment and revision reconciliation, and restoration of temporary routing. The final verification was direct WEB, not a completed T3 delivery. The Owner requested independent Neon QA before environment closeout, with stable runtime paths and data-preserving reinstall. No production activation, native publication verification, or refactor kickoff is implied.

## 2026-12-10 — Runtime live acceptance and Git-only integration

Neon accepted Runtime Finalization on c53acbf with no blockers; data-preserving reinstall, natural Scan 1045, lineage and scoped Layer 2 rebinding passed. The Owner authorized only the subsequent Git integration; local and remote main fast-forwarded to c53acbf without redeploying. NB-03 scoped Sandbox acceptance does not establish native production Manifest or automatic original-card PATCH. R2.2 workflow remains proposed, not dispatched.

## 2026-12-10 — Global Refactoring R3 Core Edition planning

Owner scope direction retained the TRADE-01 offline scaffold and prioritized legacy retirement and deep architectural simplification without a fixed line-count quota. AGY Neon planning on c53acbf produced a sealed blueprint and two sequential execution prompts. The worktree remains at baseline; no implementation, QA acceptance, deployment or strategy change is implied.

## 2026-12-11 — R3 Stage A delivery and Stage B progress

Codex Sol delivered W2 78a567d; Sol technical review recommended proceeding without claiming final independent QA. Stage B committed W3 aebac6a, with Worker-reported gate and golden parity. W4/W5 and cross-family acceptance remain open; no production or strategy change.

## 2026-12-11 — R3 Core exact-head delivery with open gate

W4 and W5 were committed before the T3 run stopped. Owner-directed Sol WEB closeout supplied the missing tests and sealed the candidate a7c6e66. The 61-file seal verified; the full-command Track C timing gate and Neon exact-head QA remain open. No code promotion, deployment or research change.

## 2026-12-11 — R4 plan and interrupted attempt

A sealed R4 staged plan was verified against the R3 candidate. A separate T3 attempt stopped at a quota error, with the run request differing from the planned executor and no verified implementation. No R3 gate waiver, research split, or deployment is implied.

## 2026-12-11 — R4 offline delivery and scoped Neon QA

T3 confirms Codex Sol completed R4. Core be3d120 and Research 15b4414 were verified locally with 24/24 seals. Owner supplied Neon receipt QA-NEON-R4-20261211-01 accepting Codex scope offline and requesting a distinct Sol review of surviving R3 AGY W1/W2 work. Joint Track C reconciliation and sign-off are not established; engineering main remains c53acbf. No merge or deployment grant is inferred.

## 2026-12-11 — R3/R4 joint cross-family closeout, Track C Owner ruling, and local main integration

Sol WEB independently accepted surviving AGY-authored R3 Stage A W1/W2 scope offline (`147` tests passed, `0` blockers; `1` non-blocking stale-doc finding and `1` advisory `_arm_probe` note) while objecting to controller-level waiver of the historical R3 full-command `<= 10.0s` Track C threshold. The Owner explicitly ruled that Track C's performance gate is governed by the unchanged internal `elapsed <= 10.0s` workload assertion (waiving/closing the historical R3 literal full-command `<= 10.0s` threshold without modifying the protected test) and authorized local integration. Local `main` fast-forwarded cleanly from `c53acbf` to `be3d120` (pure four-package core base; `quant_research` separated onto dedicated branch `research/foundation` at `15b4414`). Remote `origin/main` remains `c53acbf` (no push); installed production runtime and existing worktrees were not modified; no deployment, live G-H5 acceptance, new trial, or research eligibility change is authorized.

## 2026-12-11 — GitHub push (`be3d120`), 77-worktree cleanup, and `v1.3.0-runtime-be3d120` production cutover

Under explicit Owner authorization, `main` (`be3d120`) and `docs/engineering` (`4905ba0`) were pushed to `origin` after a clean secret/path scan, while `research/foundation` (`15b4414`) remained local. Seventy-seven clean historical worktrees (`1,458.0 MiB`) and ignored `packages/quant_research` build caches on `main` were removed with zero local branch deletions. A single-HEAD four-wheel release bundle (`v1.3.0-runtime-be3d120`, manifest SHA-256 `9574ea0f9e33d506c2a9124533848ae6a524910a460df9cbb20c2135c3f2080e`) was built and verified offline. After an initial gateway startup block (`ADVISORY_V3_SKILL_VERSION`: installed `3.0.0` vs required `3.0.1`) automatically rolled back to `v1.3.0-runtime-c53acbf`, the Owner authorized backing up the `3.0.0` skill and syncing `3.0.1` from `be3d120`. `quantctl upgrade v1.3.0-runtime-be3d120` and `quantctl doctor` then passed with Hermes uninterrupted, all AI cost-containment switches preserved, and `c53acbf` rollback artifacts retained. Post-upgrade natural Radar scan and Feishu delivery ACK remain pending observation; live G-H5 and automatic original-card writeback remain disabled/unverified.

- **2026-12-11 UTC+08 — Sol direct post-R4 inspection and Research 2.0 design review:** Clean Core Base and separate research branch, doctor PASS, natural five-symbol publication observed; recurring TLS/wire failures remain open. QA-SOL-RESEARCH-2-0-CHARTER-20261211 rejects historical ledger reset and conditionally accepts revised design. Runtime data consolidation inventory and two isolated Outbox/readiness rehearsals verified; production cutover not performed. No dispatch, new trial, Holdout access or registry promotion.

## 2026-12-11 — R5/9-Domain Consolidation (`f0e8e9e`), Finalized Research 2.0 Charter, Option B Slimming Delivery (`ceb4b9d`) & Docs Pruning

- **Production Core (`main` & `origin/main` at `f0e8e9e`):** R5 core minimization (`24bd072`), P0 fixes (`6e0cfaf`), and 23-to-9 runtime SQLite domain consolidation (`f0e8e9e`) landed on `main` and `origin/main`; installed runtime switched to `v1.3.0-runtime-f0e8e9e` with all 9 domain SQLite files active and 16 retired stores archived (`archive/data-consolidation-20261211T111406Z/`). Production four-package Python source is directly counted at `114` files / `52,255` lines (`-15,172` vs R4 `be3d120`).
- **Strategy Research 2.0 Charter Finalized (`CHARTER-QUANT-RESEARCH-2.0-FINAL`):** Owner finalized the Research 2.0 Charter after reconciling `QA-SOL-RESEARCH-2-0-CHARTER-20261211`. Research 1.0 history (`M_global=34`) and legacy code (`archive/research-1.0-v1.5-final` at `2c370ae`) are preserved read-only; Research 2.0 starts with a lightweight JSONL ledger (`M_2.0 = 0`), honest L1 exposure disclosure, 4-pool boundaries (`HOLDOUT=LOCKED >= 2026-05-01 UTC`), and 65-feature production Feature Parity pre-audit (`47` Tier A / `2` A-Snap-B1 / `10` Tier B1 / `2` Tier B2 / `4` Tier C) plus verified live Binance USD-M tick sizes (`SOLUSDT=0.01`, `LINKUSDT=0.001`).
- **Option B Research Slimming (`PKG-R20-PRE0-SLIM-RESEARCH`):** Owner authorized Codex Sol (`gpt-6.2-sol`, `high`) to execute Option B slimming on isolated branch `refactor/research-v2-slim`. Delivered at **`ceb4b9d`** (merged `main @ f0e8e9e` with 0 production diff, `129 -> 40` Python source files, `91,993 -> 17,558` LOC, `ml_data/` byte-identical, 5/5 frozen hashes intact, `exp0_admission` and `ledger.py` shells decoupled, Worker-reported `82/82` offline tests passed and `ruff` clean, 5/5 evidence `SHA256SUMS` verified). Status: `WORKER_DELIVERED — PENDING_NEON_QA`.
- **Documentation Pruning (`docs/engineering`):** Archived 7 superseded documents (`DOCS_V2_MIGRATION_MAP`, `DOCS_V2_REFACTOR_QA`, `DOCS_V2_REFACTOR_QA_HANDOFF`, `V14_MASTER_FINAL_PLAN_20261203`, `V14_THREE_WAVE_STRATEGY_EXECUTION_PLAN_20261203`, `HYBRID_ML_ROADMAP`, `SCI03_SWARM_EXECUTION_CONTRACT`) into `docs/archive/legacy/` with standard archival headers and rebased relative links, keeping only the minimal active canonical documentation tree. No live trade, Holdout read, or new empirical trial is authorized.

## 2026-12-12 — Option B Research Slimming Independent QA (`ACCEPTED_OFFLINE`), Local `research/foundation` Fast-Forward (`ceb4b9d`) & Worktree Cleanup

- **Independent Opposite-Family QA (`QA-NEON-R20-PRE0-SLIM-RESEARCH-20261212-R2`):** Gemini 4 Neon WEB completed independent offline QA on Codex Sol (`gpt-6.2-sol`, `high`, T3 runtime `executedModel="gpt-6.2-sol"`, external provider telemetry `UNKNOWN`) commit **`ceb4b9d`** (`refactor/research-v2-slim`) and issued **`ACCEPTED_OFFLINE`** (`10/10` checks PASS, `0` blocking / `0` non-blocking findings; superseded `-R1` after completing full `run_offline.sh` readout). Independently reproduced: `scripts/qa/run_offline.sh packages/quant_research/tests` passed `82/82` in `34.04s` (`exit=0`, `0` failures/errors/skips, `0` non-loopback network attempts), host Ruff `0.17.0` passed (`exit=0`), `5/5` frozen B2 SHA-256 hashes intact, `5/5` archived `ExitContract.contract_hash` + `common_stop_wrapper_hash(86_400_000)` byte-identical to `2c370ae`, `ml_data/` byte-identical to `2c370ae`, strict `>= 2026-05-01T00:00:00Z` Holdout clamp and `SOLUSDT=0.01` / `LINKUSDT=0.001` tick sizes verified, `LOC_SUMMARY.json` exact recount matched (`129 -> 40` Python source files, `91,993 -> 17,558` LOC), `0` AST hits across 89 deleted module paths and `cryptography`, `40/40` module imports verified strictly from worktree, and `5/5` Worker evidence `SHA256SUMS` verified. Advisory notes retained: `QA-A01` (conservative `>= HOLDOUT_CUTOFF_MS` vs exclusive-end `2026-04-30 23:55Z` 5m bar) and `QA-A02` (Ruff `0.16.9` vs `0.17.0`).
- **Local `research/foundation` Fast-Forward (`2c370ae -> ceb4b9d`):** Under explicit Owner authorization, local `research/foundation` was fast-forwarded (`--ff-only`) to **`ceb4b9d`** (`POST_FF_VERIFIED`). Post-FF checks confirmed `main` & `origin/main` unchanged at `f0e8e9e`, `archive/research-1.0-v1.5-final` (`7851a687...` -> `2c370ae`) & `archive/research-1.0` (`2c370ae`) unchanged, `0` diff on protected paths vs `f0e8e9e`, `0` diff on `ml_data/` vs `2c370ae`, and `5/5` frozen B2 SHA-256 verified. No `git push` of `research/foundation`, no `main` mutation, and no production runtime mutation occurred.
- **Worktree Hygiene (`C-02`):** Under explicit Owner authorization, removed 5 merged/obsolete worktrees (`refactor-research-v2-slim`, `fix-v15-p0-radar-card-ingress`, `docs-v2-refactor`, `research-foundation-r5`, and standalone `refactor-v15-r5-core-min`) with zero branch or archive-tag deletions, leaving only `main` (`f0e8e9e`) and `research/foundation` (`ceb4b9d`) registered alongside `docs/engineering`. No live trade, Holdout read, or new empirical trial is authorized.

## 2026-12-12 — Research 2.0 Master Blueprint V1.2 Locked (`BLUEPRINT-QUANT-R20-V1.2-LOCKED`) & Lean Phase 0 Dispatch

- **Independent Opposite-Family Review & Joint Lock (`A-00`):** Gemini 4 Neon WEB issued `QA-NEON-R20-A00-BLUEPRINT-20261212-R2` (`ACCEPTED_FOR_OWNER_LOCK`, `0` blocking findings, phase-local items `NB-01..NB-06` and `ADV-01`) on Astra's revised `BLUEPRINT-QUANT-R20-A00-ASTRA63-V1.1` (`codex` planning thread `ordinal:2`, requested `gpt-6.3-astra @ xhigh`, provider `executedModel` telemetry `UNKNOWN`, zero writes/data reads; `ordinal:1` reported `gpt-6.3-astra`). Sol WEB issued joint peer concurrence (`RECOMMENDED_FOR_OWNER_LOCK_WITH_PHASE_LOCAL_ACTIONS`, 8-point convergence). Under Owner approval and the downstream planning premise of automated order execution + rapid human response, the reconciled V1.2 baseline (`BLUEPRINT-QUANT-R20-V1.2-LOCKED`) is archived in `docs/project/STRATEGY_RESEARCH_2_0_BLUEPRINT.md` (covering D1–D6 core specification, phase-local `NB-01..NB-06` / `ADV-01`, preserved native ML Alpha discovery under `X3`, and reconciled strategic expansion priority `X1 -> X2 -> X5 -> X3 -> X4` without duplicate engines or heavy defense shells).
- **Phase 0 Offline Implementation Dispatch (`PKG-R20-PHASE0-V2-ADAPTER`):** Under explicit Owner authorization, Neon WEB drafted the lean Phase 0 Worker Task Prompt (incorporating `NB-01`, `NB-02`, `NB-05`, 5 `v2/` modules + `exits/`, 4 `replay.py` accounting fixes `P0-B01..B04`, 4-symbol `records.py` validation, and 12 synthetic acceptance test groups `T01–T12`) and dispatched an isolated T3 Codex run (`requested gpt-6.3-astra @ high`, `runtimeMode=auto`, branch `feat/r20-phase0-v2-adapter` from `research/foundation @ ceb4b9d`). Execution is running; independent Neon WEB offline reproduction QA remains pending. `M_2.0 = 0`, `M_global = 34` archived read-only, `HOLDOUT=LOCKED`, `B2=FROZEN`, `S9=DEFAULT_OFF`, `F2-B=CLOSED`, and `TRADE_MODE=DISABLED` remain unchanged. No push, merge, real market-data read, trial, or live trading authority is granted.

## 2026-12-12 — INFRA-2.0 Phase I-1 execution and Workspace scope amendment

The Owner authorized direct remote execution of `PKG-INFRA20-P1-API-PUSH` without T3 and approved a bounded seventh SQLite projection for incidents and watchlist linkage. It is read-only; a missing human acknowledgment remains `UNKNOWN`. This modifies the named task's data-source contract only. See [INFRA20_CONTRACTS](../architecture/INFRA20_CONTRACTS.md#phase-i-1-workspace-compatibility-amendment). No production mutation, release, or live notification approval follows.

## 2026-12-12 — Research 2.0 Phase 0 (`T0`) Integration, Wave 2 Dispatch, and Blueprint Specification-Drift Reconciliation (`QA-SOL-R20-BLUEPRINT-SPEC-DRIFT-20261212`)

- **Phase 0 (`PKG-R20-PHASE0-V2-ADAPTER`) Acceptance & Local Fast-Forward:** Independent opposite-family Neon WEB receipt `QA-NEON-R20-PHASE0-V2-ADAPTER-20261212-R1` accepted Codex Astra commit `edd5f1ca6eea9e7bff9feecbfafa8ba9ad63a384` (`10/10` checks PASS, `35/35` synthetic v2 tests, `113/113` filtered research tests, `0.0 R` MTM conservation error, `3/3` evidence `SHA256SUMS`, `5/5` frozen B2 and archived `ExitContract` hashes intact). Under Owner authorization, local `research/foundation` fast-forwarded (`--ff-only`) from `ceb4b9d` to `edd5f1c` (`main` unchanged at `5488078`; `archive/research-1.0-v1.5-final` unchanged at `2c370ae`; no push).
- **Wave 2 Staggered Dispatch & Status (`T1` / `T2`):** Under Owner authorization, Neon WEB launched `PKG-R20-W2-T1-F1-F6-L1` (`feat/r20-w2-t1-f1-f6-l1`) and `PKG-R20-W2-T2-X1-CONTINUOUS-L1` (`feat/r20-w2-t2-x1-continuous-l1`) on T3 Codex (`gpt-6.3-astra @ high`, `auto`, disjoint write sets). `T1` hit a Codex usage limit during `C3` before executing the `F1–F6` `study` stage (zero `F1–F6` outcomes exposed; only `phase1a_blind_audit.json` written, uncommitted worktree). `T2` completed and delivered commit `1e69284ee5b863ed9d5714d0b617e5712e241d84` (pending independent opposite-family Neon WEB QA).
- **Cross-Family Specification-Drift Audit & Lossless Archival:** Sol WEB report `QA-SOL-R20-BLUEPRINT-SPEC-DRIFT-20261212` (`SPEC_DRIFT_CONFIRMED / TARGETED_RECONCILIATION_REQUIRED`) identified two-layer specification drift from compressing Astra V1.1 (`93,070` chars) into V1.2 (`189` lines, prior SHA-256 `54dfb9fe2f0b3dae4f0e2807df68def541bf1d26348d4ca209d7feb33b5d3c53`) and generating downstream prompts without checking V1.1 verbatim. Independent Neon WEB source verification confirmed:
  1. **Lossless Archival (`PKG-R20-A00-ASTRA-BLUEPRINT-ARCHIVE`, `2/2` raw `SHA256SUMS` OK):** Exported raw Astra V1.0 (`SHA-256 f5dfeb0e...`) and V1.1 (`SHA-256 1ba276bf...`) to private evidence and archived path-sanitized verbatim copies as `docs/project/STRATEGY_RESEARCH_2_0_BLUEPRINT_V1_1_FULL.md` (active technical baseline) and `docs/archive/legacy/project/STRATEGY_RESEARCH_2_0_BLUEPRINT_V1_0_FULL.md` (historical archive only).
  2. **Authoritative Hierarchy Restored:** Updated `docs/project/STRATEGY_RESEARCH_2_0_BLUEPRINT.md` and `docs/INDEX.md` to establish `V1.1 Full Specification + Explicitly Approved V1.2 Amendments` as controlling authority, restoring `DRIFT-01..48` definitions while preserving all approved V1.0->V1.1 simplifications, `NB-01..NB-06` / `ADV-01`, native ML Alpha preservation under `X3`, and `X1 -> X2 -> X5 -> X3 -> X4` priority.
  3. **Confirmed Code-Level Dispositions (`DIRECTLY_INSPECTED`):**
     - **`T1` pre-outcome fixes required before `study`:** `DRIFT-03` (`F5` cadence-normalized `funding_event_carry_bps_day`), `DRIFT-04` (`F6` `Q_168(|btc_context_ret_6|) <= 0.50`), `DRIFT-06` (freeze single Track A primary before Track B eligibility), and newly confirmed `DRIFT-13` (`prior_rank()` weak-CDF `<=` bug vs V1.1 mid-rank `< + 0.5 * ==`), plus `DRIFT-11/12` reporting hygiene.
     - **Phase 0 `DRIFT-07` open ruling:** Directly inspected `v2/metrics.py` (`edd5f1c`) resamples daily marked MTM `x_d` at one-sided `q_0.20`, whereas V1.1 §2.4 specifies 48H cluster-ratio `(sum_r/sum_n)` resampling at `q_0.10`; recorded for explicit Owner ruling without prematurely rewriting Phase 0. Confirmed `DRIFT-08/09/14..17/30/31` and Funding Mark Price consistency (`DATA03_R2_MARK_KLINES` primary across `replay.py`, `C3`, and `T2`) already compliant in code.
     - **`T2` (`X1-T2-12V`) preserved untouched:** Completed commit `1e69284` retains its independent exploratory identity (`DRIFT-40..43`), with risk-unit comparability boundary (`1R = 1%` target daily vol vs discrete initial-stop `1R`) documented explicitly; zero overwriting of completed results.
- **Boundaries Unchanged:** `M_2.0 = 0`, `M_global = 34` archived read-only, `HOLDOUT=LOCKED`, `B2=FROZEN`, `S9=DEFAULT_OFF`, `F2-B=CLOSED`, `TRADE_MODE=DISABLED`; local `docs/engineering` commit only (no push, no new trial, no Holdout read, no dispatch).

## 2026-12-12 — `T2` Independent QA (`ACCEPTED_OFFLINE`), V1.1 Verbatim Defect Closure, and Owner-Authorized Targeted Patches (`Phase 0`, `T1`, `T2`)

- **Independent Opposite-Family QA for `T2` (`QA-NEON-R20-W2-T2-X1-CONTINUOUS-20261212-R1`):** Gemini 4 Neon WEB accepted Codex Astra commit `1e69284ee5b863ed9d5714d0b617e5712e241d84` (`feat/r20-w2-t2-x1-continuous-l1`, exploratory identity `X1-T2-12V`) offline (`10/10` checks PASS: `42/42` v2 & `120/120` filtered research tests via `run_offline.sh`, Ruff `0.17.0` clean, `5/5` frozen B2 and `5/5` evidence `SHA256SUMS` OK, `14/14` Ledger 2.0 rows valid with `M_2.0 = 0`, independent recomputation of 42 scenario paths & 72 OLS/HAC fits within `7.11e-15 R`; `0` blockers, `3` non-blocking disclosures `QA-T2-NB-01..03`). Sol WEB follow-up review (`ACCEPTED_DOCUMENT_ARCHITECTURE / TARGETED_ACTIONS_REMAIN`) concurred with `ACCEPTED_OFFLINE`, preservation of `1e69284`, and `QA-T2-NB-01` 62-day selection-bias disclosure.
- **V1.1 Verbatim Archive Fix & Docs Sync:** Fixed the two bracket conversion defects in `STRATEGY_RESEARCH_2_0_BLUEPRINT_V1_1_FULL.md` (`L1578` `[C,A)` and `L1591` `feature-store writer`), verified `12/12` line diffs against raw private archive `1ba276bf...` are strictly path sanitizations, and synced `STRATEGY_RESEARCH_2_0_BLUEPRINT.md`, `CURRENT_CONTEXT.md`, `ACTIVE_QUEUE.md`, and `PROJECT_STATE.md` to record Phase 0 and `T2` independent QA receipts (`validate_docs.py` PASS; local `docs/engineering` commit only, no push).
- **Direct `DRIFT-09` Verification & Owner Patch Authorizations:** Neon directly confirmed `DRIFT-09` in `v2/metrics.py` (`edd5f1c`: `_drawdown(x)` splices across excluded gaps and lacks an open-position valuation-gap fail-closed guard). Under explicit Owner authorization, three scoped, non-overlapping patch workstreams were resumed:
  1. **`PKG-R20-PHASE0-DRIFT07-09-PATCH` (Phase 0 thread):** Surgical update to `v2/metrics.py` and `test_v2_metrics.py` restoring `V1.1 §2.4` Track A 48H cluster-ratio bootstrap + `q_0.10` primary lower bound (keeping `DailyPanel` for `PANEL`) and `DRIFT-09` segmented non-gap-bridging drawdown + open-position gap guard.
  2. **`PKG-R20-W2-T2-MULTICALENDAR-ADDENDUM` (`T2` thread):** Non-destructive read-only addendum (`v2/x1/addendum.py`) publishing Native (`1,580d`), Pairwise Common, and Global Common (`1,518d`) calendars and realized-risk normalization while keeping `1e69284`'s 5 sealed evidence files byte-identical.
  3. **`PKG-R20-W2-T1-F1-F6-L1` Stage 1 (`T1` thread):** Pre-outcome code reconciliation (`DRIFT-03/04/06/13` + `DRIFT-11/12`, keeping valid `F1–F6` code & `SOL 2H->8H` cadence fix), refreshed blind audit, synthetic tests, and `C3` comparator — strictly holding `F1–F6` `study` until `DRIFT-07/09` passes QA and fast-forwards `research/foundation`.
- **Invariants Unchanged:** `M_2.0 = 0`, `HOLDOUT=LOCKED`, `B2=FROZEN`, `S9=DEFAULT_OFF`, `F2-B=CLOSED`, `TRADE_MODE=DISABLED`; zero `LINKUSDT` / `L3` reads, zero push, zero deployment.

## 2026-12-12 — Single Controlling Master Blueprint V1.3 FULL Locked (`BLUEPRINT-QUANT-R20-V1.3-FULL`) & Published to `origin/docs/engineering`

- **Consolidation & Opposite-Family Final Review (`QA-NEON-R20-BLUEPRINT-V1-3-FULL-20261212-R1`):** Sol WEB consolidated verified Astra V1.1 (`5938a484...`) with 57 targeted edits (roundtrip exact, `3/3` sealed `SHA256SUMS` in `PKG-R20-BLUEPRINT-V1-3-FULL`, candidate SHA-256 `4df0ccee0d1d8610c6dc7b79a5c682e23a77cc2c821ca4a9be5e025fc53936d2`) into `BLUEPRINT-QUANT-R20-V1.3-FULL`. Gemini 4 Neon WEB independently reproduced `V1_1_TO_V1_3.diff` byte-for-byte, verified preservation of all unmodified V1.1 math/feature/ML/Part-II specifications, full inheritance of `NB-01..06`, `ADV-01`, `DRIFT-01..48`, and `T0–T8` self-sufficiency, and issued **`ACCEPTED_FOR_OWNER_LOCK`** (`0` blockers, 2 non-blocking promotion cleanups `QA-V13-NB-01` §12.2 list continuity and `QA-V13-NB-02` lock-header/transient-SHA cleanup).
- **Owner Lock, Archival & Remote Sync:** Under explicit Owner confirmation, `BLUEPRINT-QUANT-R20-V1.3-FULL` (applying `QA-V13-NB-01` and `QA-V13-NB-02`, SHA-256 `274d8614d128b2719de67ba04cae5a37d8589b5838ac8d80c0afa0619f866b3c`) replaced `docs/project/STRATEGY_RESEARCH_2_0_BLUEPRINT.md` as the sole controlling Research 2.0 blueprint. Superseded V1.1 Full (`5938a484...`) and V1.2 (`891ffa0d...`) were archived with standard banners and rebased links under `docs/archive/legacy/project/` alongside V1.0. `docs/INDEX.md`, `NEON_WEB_RESEARCH.md`, `SOL_WEB_RESEARCH.md`, `CURRENT_CONTEXT.md`, `ACTIVE_QUEUE.md`, and `PROJECT_STATE.md` were streamlined to point to the single V1.3 FULL blueprint. Verified via `scripts/validate_docs.py` PASS and pushed to `origin/docs/engineering` with zero changes to code branches or in-flight task contracts. `M_2.0 = 0`, `HOLDOUT=LOCKED`, `B2=FROZEN`, `TRADE_MODE=DISABLED`.

## 2026-12-12 — Research 2.0 Phase 0 Integration (`5d04732`), Wave 2 Closure (`T1` `aab02df` / `T2` `f469445`), and Wave 3 Stage 1 Acceptance (`T3` `9300f5f` / `T4` `94e8217`)

- **Phase 0 `DRIFT-07/09` (`64f907d`) & Tick-Geometry Fix (`5d04732`) Accepted & Fast-Forwarded:** Gemini 4 Neon WEB independently accepted `64f907d` (`QA-NEON-R20-PHASE0-DRIFT07-09-PATCH-20261212-R1`, `40/118` tests reproduced; Sol `REVIEW-SOL-R20-W2-CROSS-AUDIT-20261212` concurred) and later accepted Sol WEB's 2-file historical entry tick-geometry fix `5d04732` (`QA-NEON-R20-PHASE0-TICK-GEOMETRY-FIX-20261212-R1`, `53/131` reproduced, `4/4` seals, `5/5` B2 hashes) after T1 Stage 2 R1 (`76cf9a4`) stopped cleanly on historical finer tick grids (`BTC 0.01` / `SOL 0.001`). Under Owner authorization, local `research/foundation` fast-forwarded (`--ff-only`) `edd5f1c -> 64f907d -> 5d04732` (`main` unchanged at `5488078`; no push).
- **Wave 2 Closed Offline (`T2` `f469445` & `T1` `aab02df`):**
  - `T2` multi-calendar addendum `f469445` (`QA-NEON-R20-W2-T2-MULTICALENDAR-ADDENDUM-20261212-R1`, Sol concurred, `46/124` reproduced, `5/5`+`4/4` seals) is `ACCEPTED_OFFLINE` and archived on its original `1e69284` exploratory `X1-T2-12V` lineage (`M_2.0 = 0`).
  - `T1` Stage 2 R2 `aab02df` (`QA-NEON-R20-W2-T1-STAGE2-R2-20261212-R1`, Codex Astra `executedModel="gpt-6.3-astra"`, `136/214` reproduced, `10/10` seals, `37` ledger rows, `K_explore=36`, `M_2.0=0`, `C3_runs` preserved verbatim) is `ACCEPTED_OFFLINE`. Four `F5` variants passed Track A; **`F5_B_96H`** is the sole prospective L2 nominee (`+0.1131R/trade`, `DSR=0.4438`, `5/5` positive years, `97.4%` net price-driven); `0/32` passed formal Track B.
- **Wave 3 Stage 1 Prep Accepted Offline (`T3` `9300f5f` & `T4` `94e8217`):** Under Owner-authorized parallel Codex Astra launches (`executedModel="gpt-6.3-astra"` on both), Neon independently accepted `PKG-R20-W3-T3-F5-L2-PREP` (`9300f5f`, `QA-NEON-R20-W3-T3-F5-L2-PREP-20261212-R1`, `149/227` reproduced, `4/4` seals, `0` LINK outcomes, `539` blind signals / `306` 48H clusters, 5 intraday `mark_klines` gaps on `2023-11-10` verified non-blocking) and `PKG-R20-W3-T4-DATA05-X2-PREP` (`94e8217`, `QA-NEON-R20-W3-T4-DATA05-X2-PREP-20261212-R1`, `64/142` reproduced, `4/4` seals, `0` live network, 50-slot `DATA-05` offline spec).
- **Boundaries Unchanged:** `M_2.0 = 0`, `M_global = 34` archived read-only, `configs/research_registry.json` remains `v0.3.12` (`OPPORTUNITY_ONLY`), `HOLDOUT=LOCKED`, `B2=FROZEN`, `S9=DEFAULT_OFF`, `F2-B=CLOSED`, `TRADE_MODE=DISABLED`. Single-use L2 `verify` (`M_2.0: 0 -> 1`) and `DATA-05` Layer 1 Step 2A roster discovery await separate Owner grants.

## 2026-12-13 — Research 2.1 Owner ratification

Owner ratified PKG-R21-FINAL-CONVERGENCE source SHA-256 `e63e376e7203694aa177d6c8a7e9dc3bf5d9d451595ddbce1b50982ece05a7fd` and accepted initial ETH/BTC nine policies, deferring SOL and standalone F4. Sol reviewed the revised blueprint; Neon original architecture review concurred with non-blocking notes (revised Delta QA not independently authenticated). Preserve historical docs at `f5f79dfd984e88fb3035360c9da31e4480639e02`, all ledgers and consumed M_2.0=1. No new trials, qualification or runtime change. Owner authorized docs sync and WP1 synthetic implementation after verified sync; later packages require separate grants.

## 2026-12-13 — R21 execution route and review timing

Following the initial WP1 provider admission failure, the Owner requested a single Astra continuation for WP1 synthetic accounting and WP2 scoped feasibility. WP2 may follow a sealed and self-tested WP1 without interim independent acceptance. Keep distinct evidence and commits for both packages and perform Neon joint independent QA before integration or WP3. Resource admission and all protected-data, trial and release gates remain unchanged.

- **2026-12-13 — Research 2.1 prospective executor allocation:** Owner selected a staged model/package plan for remaining research work, recorded in ACTIVE_QUEUE. WP3 is divided into Track A and combined Track B plus integration; scientific and operational WP5 deliverables are distinguished. No new task dispatch, scientific specification change or execution permission.

## 2026-12-13 — Research 2.1 WP3 and WP4 offline closeout

Sol accepted WP3-B+C R2 `4a9de232` offline (`QA-SOL-R21-WP3-BC-R2-20261213`; 195 reproduced tests, five fixes). This was the frozen WP4 L1 engineering baseline. Neon independently accepted the scoped WP4 execution and evidence (`QA-NEON-R21-WP4-DEV-20261213`), with no nominee and deferred WP5 confirmation. ETH remained inconclusive after funding-time collisions; the BTC studies did not meet their criteria. No additional counted exposure, Holdout opening, registry change, integration or production authorization.

## 2026-12-13 — Research 2.1 full WP1–WP4 receipt binding and local `research/foundation` fast-forward (`4a9de232`)

- **Bound Closeout & Independent Opposite-Family QA Lineage (`CTRL-CLOSEOUT-NEON-R21-WP3-20261213` & `QA-NEON-R21-WP4-DEV-20261213`):** Reconciled exact independent receipts across the full R2.1 chain: WP1 (`ea8326d`) + WP2 (`a76e2ff`) accepted offline by Neon (`QA-NEON-R21-WP1-WP2-JOINT-20261213`, Codex `gpt-6.3-astra`), WP3-A (`f479bc3`) accepted offline by Neon (`QA-NEON-R21-WP3-A-20261213`, Codex `gpt-6.3-astra`), WP3-B+C R1 (`8e8d5b6`) -> R2 (`4a9de232`) accepted offline by Sol (`QA-SOL-R21-WP3-BC-20261213` -> `QA-SOL-R21-WP3-BC-R2-20261213`, AGY-A `gemini-4-neon-xhigh`, 195/195 reproduced tests), and WP4 L1 DEV empirical execution (`PKG-R21-WP4-DEV-STUDIES`, Codex `gpt-6.3-astra`, 477 planned L1 partitions, 0 Holdout reads, peak RSS 932.46 MiB, `oom_kill=0`) accepted offline by Neon (`QA-NEON-R21-WP4-DEV-20261213`).
- **WP4 Scientific Disposition & Immutable Accounting:** Both tracks closed at **`NO_NOMINATION / STOP`** (`K=0`); WP5 confirmation and shadow parity deferred. Frozen protocol `R21-WP4-FROZEN-PROTOCOL-V1` (`SHA-256 76757aaa94dd2160962a98b84cba61ce4c4ab022e441c315ad24336f991def91`), evidence seal `SHA256SUMS` (`decb8a20...`, 46 files), continuation ledger shard `ledger_v2_r21_wp4_dev.jsonl` (`seq 2–313`: 109 `EXPLORATION` + 203 `PARAM_COMPARE`, all `data_pool=L1`, `m_delta=0`, `m_after=1`, chain digest `21707ffe...`), and manifest `manifest_r21_wp4_dev.json` (`8cac79a0...`) independently verified. Preserved `M_global=34`, `M_2.0=1`, archived `36+12` explored counts, sealed `L3 >= 2026-05-01 UTC`, Frozen B2, registry `v0.3.12 OPPORTUNITY_ONLY`, and `TRADE_MODE=DISABLED`.
- **Owner-Authorized Local Branch Alignment:** Under explicit Owner authorization, local `research/foundation` fast-forwarded (`--ff-only`) from `5d0473242d5a9b69a210406912e7d73dcab319d4` to `4a9de232dae5cd54006c13b6595a677117b6719f` (tree `c7b95407727dad6c3168376804733b73af605be7`, 12 additive files strictly inside `packages/quant_research/`). Engineering `main` (`5488078`) and all five frozen B2 files remain byte-identical and untouched; no remote push, no strategy promotion, and no R2.2 execution authorized.

## 2026-12-14 — Research 2.2 V1.1 Owner ratification

- Owner approved the V1.1 amendment as the active research baseline and requested a compact faithful blueprint, removal of obsolete/redundant active context, and local/GitHub documentation synchronization. See [Research 2.2 blueprint](STRATEGY_RESEARCH_2_2_BLUEPRINT.md) for controlling intent and both sealed source hashes. V1.0 is detailed private evidence; R2.1 is archived without changing its historical result. Prior review IDs and reported dispositions remain in PROJECT_STATE; this documentation sync is not a fresh independent scientific QA. S1-A/B remain proposed; no task dispatch, empirical access, acquisition, registry change or trading authorized by this approval.

## 2026-12-14 — Outcome-driven Task Prompt standard

- Owner requested a unified six-part task prompt standard for Sol and Neon with explicit anti-overdefensive guidance. See ROLE_AND_DELIVERABLE_CONTRACT §4; all Controller bootstraps and Worker/task entry points reference the standard. This changes prompt quality discipline, not authorization, model-family governance, research baseline or execution status.

## 2026-12-14 — Research 2.2 Stage 1 offline acceptance and scoped follow-on

- Neon accepted the synthetic lifecycle candidate `cb0451e`; Sol accepted the bounded non-outcome DEV data qualification candidate `fc1b4f1`. Controller closeout `CTRL-SOL-R22-S1-CLOSEOUT-20261214` records integration into local `research/foundation @ 254da442` and 94 integrated checks. The Controller records Owner direction to proceed with bounded Stage 2 engineering/study preparation. That scope does not authorize outcome-bearing evaluation, new acquisition, Holdout access, promotion or live operations.

## 2026-12-14 — Scoped Research 2.2 Stage 2 follow-up

- Owner approved A/B R2 remediation in their original threads and at most two additional research packages in that round (D/E). For that batch, use Astra instead of a proposed Sol Worker, with lower effort where appropriate, and keep Neon runs on one account with aligned effort where practical. This is batch routing, not permanent governance. The recorded scope was offline engineering, synthetic tests and bounded non-outcome checks; no outcome-bearing DEV grant, Holdout access, new acquisition, integration or trading permission was issued by that approval.

## 2026-12-14 — Stage 2 integration and one parallel research lane

- Owner authorized two tasks only: isolated A–E integration and DEV preparation, plus one separate BTC aggressive transaction-flow study (S2-F). This does not issue an empirical DEV grant, authorize a protected-branch merge or change registry, Holdout or production status.

## 2026-12-14 — Scoped DEV scheduler direction and offline QA

- The Owner directed within-group parallel execution for pending DEV comparisons, with the already-running A-ETH kept on its original path. The Controller proposed one heavy group, at most four workers, one numerical thread per worker, equivalent ordered outputs and refreshed grants for unused runs. This direction does not make the original serial grants valid for parallel execution. No new parallel run or expanded grant scope is established here.
- Neon independently accepted the S2-INT cleanup at `c49baa3` offline; Sol independently accepted S2-F R2 at `93c54be` offline only. The original S1-A receipt was located and verified; that alone does not clear B's remaining checks.

## 2026-12-14 — Fixed thread identity and quota-first AGY routing

- Owner directed fixed model and reasoning effort for each thread, Codex GPT-6.3 Astra only, and one AGY account at a time: AGY-A first, AGY-B only after AGY-A quota exhaustion. This supersedes the 1:1:1 workload target and A/B rotation. It does not change running threads, WEB Controller roles, independent QA, resource admission or task authorization.

## 2026-12-14 — Per-opportunity research and Daybreak direction

- Owner clarified the goal of adaptive pre-entry plans per opportunity and requested an independent Astra planning review. V1.1 remains approved; the review does not authorize a new empirical task or version change.
- Owner requested warm parchment/ivory Daybreak in UI Lab. Color references guide design rather than fix exact tokens; production acceptance remains separate.

## 2026-12-14 — Research 2.2 V1.2 planning revision

- The Owner requested formal revision and task planning only. The [V1.2 blueprint](STRATEGY_RESEARCH_2_2_BLUEPRINT.md) retains the V1.1 scientific foundation and replaces peer-lane sequencing with a primary Hybrid-ML decision study supported by mechanism and economic label work. The pre-revision documentation is preserved at `13daf4365b5f9ce77e70ecd36abeb940e3996d0e`.
- The proposed first comparison tests whether different pre-entry plans improve net ETH account outcomes beyond cash, fixed peers and a take/skip filter. A-ETH relative improvement alongside negative net returns and E's negative gross result motivate the question. Existing S2 work closes selectively. No Research 2.3 launch, execution, dispatch, trial, access, promotion or release follows.


## 2026-12-15 — V1.2 planning review reconciliation and next task sequence

- Neon WEB supplied a favorable planning review on docs `bec7301`. Sol WEB concurs with proceeding to H1/H2 contract preparation. Preserve the five-plan ETH pilot, clarify already-confirmed spot entry, share the row and partial-fill fixture, purge on maximum possible plan maturity and retain continuous account state with lean replay. Use H5-A for light G-T/G-V feature adaptation in parallel where useful; H5-B covers subsequent economic ablations. H4 responds to economic diagnostics even when H3 is negative.
- The [S2 work plan](S2_HYBRID_ML_PLAN.md) and [active queue](ACTIVE_QUEUE.md) carry the operational details. No new architecture, version, research execution or independent implementation acceptance is implied. Existing A-G results, paused tasks and production boundaries are preserved.

## 2026-12-15 — First V1.2 offline dispatch

- Owner authorized one combined H1/H2 task for Astra and one separate H5-A feature task for Neon. Both delivered offline. Independent exact-head QA and separate H3 authority remain necessary; no historical experiment or production change follows.

## 2026-12-15 — Research 2.2 S2 Master Roadmap V1.3 and Phase 2 delegation

- Owner directed consolidation of the S2 Hybrid-ML roadmap into the existing `S2_HYBRID_ML_PLAN.md` as V1.3. The Research 2.2 scientific blueprint remains V1.2; this is a work-plan revision, not a new scientific charter or Registry version. No duplicate Master Plan was created.
- Phase 1 offline repair status is reconciled at exact heads: H12 `ef7d79f9fc54dadd8a590b4a937430d41e825bc8` has Neon opposite-family receipt `QA-NEON-R22-S2-H12-REPAIR-20261215` (`ACCEPTED_OFFLINE`, 91/91 affected checks reported); H5-A `837cba6277e7783f8d3915351d3e6d0b85c238f2` has Sol opposite-family `ACCEPTED_OFFLINE` (98/98 checks, 34/34 synthetic parity) and Neon same-family corroboration `AUDIT-NEON-R22-S2-H5A-REPAIR-20261215`. H12 F-H12-01/02 and H5-A F-H5A-04/05 are closed; H12/H5-A interop and DATA-03 timing semantics remain H5-B items.
- H3 is consolidated as one logical package with Stage A PREP/PERF workstreams and Stage B DEV under a separate exact Owner grant. Owner directed Neon WEB to draft and dispatch Stage A contracts: Astra High for H3-PREP, Neon High (AGY-A first) for H3-PERF, with opposite-family QA. This documentation update did not itself dispatch either task; actual T3 dispatch must be verified from its execution record.
- H3-PERF adds a deterministic, outcome-free approximately 4.4-year ETH 5m synthetic scale benchmark; algorithm-first profiling, chronological streaming, immutable projection/window reuse, per-scenario label generation reused across fold-specific purges/fits, bounded parallelism, and measured CPU/RSS/throughput. Continuous account state remains sequential and uninterrupted. Existing R5 heavy-lock and resource admission remain controlling; no host memory/swap changes or arbitrary hard RSS cap.
- H3-PREP adds a 16-path execution design, four expanding folds, fixed/cash/filter/joint controls, a complete-case hindsight best-of-five opportunity-level net diagnostic, and thin Plan Catalog / Feature Injection seams. Oracle is descriptive, not an executable policy or account return; its trial-accounting treatment must be explicit under the Registry. H5-A features remain disabled in primary H3 unless separately predeclared.
- H4-A/B are consolidated into one joint bracket/target/horizon/sizing package with matched-risk and exposure attribution separated. H5-B combines H5 feature ablations, H12/H5 bridge, single-pass streaming, H5-A synthetic parity, and DATA-03 bar-span verification. H6 Native ML is separate (`generator_kind="LEARNED"`) and may be prioritized if H3 shows the hand-built population is the bottleneck; a profitable hand-built rule is not a prerequisite.
- H3 DEV, H4/H5-B empirical work, H6 trials, Holdout access, Registry mutation, deployment, and trading remain separately authorized. No H3 outcome-bearing DEV execution, empirical result reveal, Holdout access, Registry change, deployment, or trading is authorized by this planning decision.

## 2026-12-15 — Research 2.2 H3 Stage A opposite-family QA closeout

- Sol WEB independently accepted H3-PREP `d877dc7799e1bae074b780b2dc9be98b783afa69` and H3-PERF `4dc80d28c5aadc072166771a0f55ce60a57f6f8e` offline; both exact candidates descend directly from accepted H12 repair `ef7d79f9fc54dadd8a590b4a937430d41e825bc8`. T3 execution records identify GPT-6.3 Astra for PREP and Gemini 4 Neon High for PERF.
- A disposable combined checkout passed 112/112 affected offline regression tests under an actually held R5 exclusive lock; Ruff, format, and Git whitespace checks passed; OOM delta was zero. A 16-scenario outcome-free H3 fixture run using grouped `labels_for_scenarios` and indexed `account_fast` matched the reference serialized output exactly. No authoritative branch merge or push occurred. QA receipt and evidence: `evidence/PKG-R22-S2-H3-QA-20261215/`.
- PERF benchmark evidence is synthetic only. The 112.42s optimized all-path result is measured; the 6,215.45s baseline and 55.29x ratio use an extrapolated baseline. The 19.6-minute end-to-end H3-DEV estimate is not accepted as a runtime forecast: current PREP runner makes 10 account evaluations per path (160 total), while the estimate assumes 112 and four-way independent-account parallelism not implemented in the runner. Stage A3 must wire the optimized adapters, bounded account executor and recovery controls, reconcile the count, and rerun the full synthetic pipeline.
- Non-blocking carry items: Python 3.12 fork warnings (26 in regression), unused `labels_for_scenarios.chunk_size`, and PREP worker R5 evidence-script defect (the worker script released its lock before pytest; Sol's independently locked combined run supersedes that evidence). DATA-03 partition bytes and the exact filtered projection remain unverified.
- H3-PREP and H3-PERF are `ACCEPTED_OFFLINE`; Stage A3 remains open. H3-DEV remains `NOT_AUTHORIZED / NOT_RUN`. No historical outcome, model fit, account result, Holdout access, Registry mutation, deployment or trading was authorized or performed.

## 2026-12-15 — Governance slimming (four hard boundaries) and H3 Stage A3 integration

- **Governance slimming (`98bd6a1`):** At the Owner's direction to eliminate defensive bureaucracy for a personal local project, `AGENTS.md`, `docs/governance/{AUTHORITY_AND_BOUNDARIES,ROLE_AND_DELIVERABLE_CONTRACT,MODEL_AND_RESOURCE_ROUTING}.md`, and all five role bootstraps were slimmed to **four hard boundaries** requiring explicit Owner confirmation — (1) sealed Holdout `>= 2026-05-01 UTC` & strategy/registry promotion, (2) live trading, live providers & production runtime/service changes, (3) private credentials & Layer 2 reads, and (4) external `git push` / publication — while **defaulting to allowing local offline R&D** (code edits, branch integration, local commits, tests, benchmarks, and exposed DEV `< 2026-05-01 UTC` backtests) directly under Owner direction without formal grant JSONs or multi-stage approval forms. Formal opposite-family QA is reserved for major scientific claims, core engines, strategy nominations, or production cutovers.
- **Neon H3-PREP QA (`QA-NEON-R22-S2-H3-PREP-20261215`):** Independently accepted `H3-PREP` (`d877dc7799e1bae074b780b2dc9be98b783afa69`, parent `ef7d79f9`, GPT-6.3 Astra) offline with 101/101 reproduced tests under exclusive R5 lock, 6 adversarial probes, and verified metadata-only audit (6 files, 0 Parquet).
- **Stage A3 direct integration (`653894cf65cf37224ef430defbcc3d56edddc1e1`):** Neon WEB merged `H3-PREP` (`d877dc7`) and `H3-PERF` (`4dc80d2`) cleanly at `a7f14f5` on isolated branch `feat/r22-s2-h3-stage-a3` and wired grouped `labels_for_scenarios` + shared `TapeIndex`, `account_fast`, and bounded `<=4` independent-account workers (`MAX_ACCOUNT_WORKERS=4`, strictly sequential per account; `A_SPOT`/`A_PERP` kept sequential for 8 GB host headroom) into `s2_h3_study.py`. Passed 113/113 affected offline regression tests under exclusive R5 `flock` lock and exact 16-scenario × 160-account serialized byte-match (`report_sha256: 833f92d828c103c0318e2deab7908a3c848374d6c2bec3f3a14e192e09b45ea2`, OOM delta 0). Reconciled 160-account full-scale DEV runtime estimate: `~47–56 min` (`~24–28 min` H12 core + `~23–28 min` 32 original-A runs).
- **H3-DEV readiness:** Stage A is complete offline. H3-DEV (`READY_TO_RUN`, not yet executed) may run directly from `653894c` on exposed local `DATA-03` ETHUSDT (`< 2026-05-01 UTC`) under the shared `flock` lock. Legacy accounting (`M_global=34`, `M_2.0=1`, R2.1 ledger), sealed Holdout, and disabled live trading remain intact.

## 2026-12-15 — H3-DEV completed and no nomination

- Sol WEB's read-only review recorded a valid negative DEV result at `653894c`, with 16 scenarios completed, partial reproducibility, and no Joint Selector nomination. Output hashes matched; exact runner and retry provenance and final ledger disposition remain open. The review did not authorize strategy promotion, Holdout access, Registry changes, deployment or trading.

## 2026-12-16 — S2 V1.4 discovery priorities

- On Owner direction, reconcile Neon WEB's proposed V1.4 and Sol WEB's H3 review into the [S2 plan](S2_HYBRID_ML_PLAN.md). Retain the V1.2 scientific charter and align its operating language with the four-boundary policy. H6 native discovery and bounded H3 attribution can start independently. Mechanism screens share inputs and H4 follows identifiable value.
- The [independent evidence audit](PROJECT_STATE.md#h3-dev-evidence-and-v14-audit) confirms the negative result. Correct the account denominator and path-equivalence claim. Treat Q10 collapse, overfitting and exact retry equivalence as unproven. Preserve the earlier attempt and prior accounting. Exploratory DEV uses lightweight logs. Full candidate stress, independent scientific QA and S3 remain distinct from screening.
- Documentation only. No study, fit, backtest, dispatch, promotion, registry change, Holdout access, runtime change or publication took place.

## 2026-12-16 — S2 V1.4 Round 1 QA closure and V1.5 roadmap adjudication

- **V1.4 Round 1 QA closure:** Neon WEB completed opposite-family exact-head review of H6 `08a894b` (`ACCEPTED_OFFLINE_WITH_FINDINGS`, 21/21 reproduced offline tests, Ruff clean, 48/48 fold purges verified; identified `P1-H6-01` penalized-intercept bias and 48H variance concentration) and same-family corroboration of H3-DIAG `90645c4` (6/6 tests, exact Decimal parity vs published H3-DEV) and MECH-SCREENS `788bde7` (11/11 tests, 504/504 shared-48H parity), pairing with Sol WEB's earlier review (`4a9fa16`). Zero nominations, zero Registry mutations, and zero Holdout touches.
- **V1.5 adjudication (`PKG-R22-V15-ADJUDICATION`):** Following Owner, Sol WEB and Neon WEB convergence on separating entry edge from rigid mechanical exits, Codex GPT-6.3 Astra xHigh issued `PROCEED WITH REVISIONS` (`ADJUDICATION_V15.md`), independently confirming `P1-H6-01` (`< 3e-15 R`), completing the H3 unstopped drift check (`ETH_RECOVERY_V1` retired from active tuning while retaining the exploratory 48H tail observation), specifying `X0-X4` over `lifecycle.py` partial reductions without stop amendment, defining calibrated incremental 12H/24H utility (`S12`/`S24` with 7-day block-jackknife SE), and adopting shared-backbone two-population estimation (`core + H5-A + M1/M2/M3 + 3 interactions`, Ridge vs single constrained depth-2 GBDT) plus mandatory `V15-JOINT` closeout.
- **Step 0 alignment & GitHub sync:** Assembled clean local repo base `feat/r22-s2-v15-base` (`68cdbcc91415fcbf5b288de2a92a6aa51e193d10`, merging `08a894b` + `788bde7` over `904ca89`; `90645c4` preserved as evidence-only), upgraded `S2_HYBRID_ML_PLAN.md` and `ACTIVE_QUEUE.md` to V1.5 (with shared `X0` cache contract decoupling `V15-EXIT` and `V15-H6R2`, per-fold `rho` logging, and `X2` runner VWAP slippage disclosure), and synchronized `docs/engineering` to GitHub (`origin/docs/engineering`) per explicit Owner instruction. `CASH` remains incumbent; all four hard boundaries remain intact.

## 2026-12-17 — S2 V1.5 P0 closure, local integration (`7e4ca6d`), and layered Asset-specific Hybrid-ML roadmap

- **P0 opposite-family QA closure:** All three V1.5 P0 tracks completed offline QA: `PATH bcb5be1` (20/20) and `EXIT 9c864ac` (21/21, canonical shared `X0` cache READY) passed Sol opposite-family QA and Neon corroboration; `H6R2 43ad406` (Codex Astra High; after merging `9c864ac` at `0f75fba` to resolve Neon-intercepted `P1-H6R2-01` via unified `EXIT` L3 replay) passed Neon opposite-family QA (`ACCEPTED_OFFLINE`, 20/20 offline tests, 384/384 exact X0 parity `max_abs_err=0.0 R`, 1,272 weekly-NAV reconciliations, `0` learned policies clearing the full screen).
- **Local P0 integration (`7e4ca6d`):** Neon WEB cleanly merged `PATH bcb5be1`, `EXIT 9c864ac`, and `H6R2 43ad406` into local branch `feat/r22-v15-p0-integrated` (`7e4ca6d511ba308dce86cf5c65b80769bf3bd797`, 22 files, `+13,317` lines), passing 61/61 combined offline tests under the exclusive R5 `flock` lock (`418,212 KiB` peak RSS, `OOM=0`).
- **Layered Asset-specific Hybrid-ML Policy direction (Owner-approved, Sol + Neon reconciled):** Unify infrastructure, execution, and evaluation while allowing `BTCUSDT`, `ETHUSDT`, and `SOLUSDT` to select distinct optimal policies across three bounded phases:
  1. `PKG-R22-V15-CONT` (`STAGED_IDLE` on `7e4ca6d`, Codex Astra xHigh): primary all-clock `X4` (+ M1-conditioned diagnostic) on `ETHUSDT` & `BTCUSDT`, plus explicitly conditional M1-only `X4` on `SOLUSDT` (`M1_PEER_UNCOND_BO` `4,691` rows cleared > 1 SE under both costs while SOL all-clock failed `max t=+0.61`).
  2. `PKG-R22-V15-JOINT`: asset-specific recombination across three explicit entry architectures (**Rule-based**, **Native ML**, and **Hybrid Meta-Policy** where ML filters/decides on rule-discovered setups), including `M2_CONT_REJ`, end-to-end managed-outcome refit, and one locked uniform OOS cutoff clock.
  3. `V1.6` & `Portfolio`: `V1.6` covers 3-architecture model comparison (independent vs pooled vs shared-backbone + asset-specific heads) and full-lifecycle adaptive parameters (thresholds, conditional stop distance, dynamic TP/scale-out, dynamic horizon, 1H/15m entry timing, D3 sizing); `Portfolio Optimization` remains a separate post-`V1.6` stage for cross-asset ranking, dynamic capital allocation, and correlation risk caps.
- `CASH` remains incumbent; Holdout `>= 2026-05-01 UTC` stays sealed; Registry unchanged; `TRADE_MODE=DISABLED`; local commit only, zero `git push`.

## 2026-12-17 — Role topology consolidation (`Astra Local`), docs slimming V2.1, and Feishu card retirement

- **Role & routing consolidation:** Following the Chat/Codex merger, `Sol WEB` (`SOL_WEB.md`, `SOL_WEB_RESEARCH.md`) is retired and archived. Active roles are now strictly `Neon WEB Infra`, `Neon WEB Research`, **`Astra Local`** (`docs/prompts/bootstrap/ASTRA_LOCAL.md`, local Codex `gpt-6.3-astra` Architect for periodic audits, planning, design, and opposite-family AGY review with strict minimal input and first-principles, zero-overdefensiveness output), and local T3 execution workers (**`AGY Neon` primary**; **`Astra`** reserved for extreme-difficulty tasks or explicit Owner request).
- **Documentation slimming V2.1 (27 -> 18 active Markdown files):** Consolidated `AUTHORITY_AND_BOUNDARIES.md`, `ROLE_AND_DELIVERABLE_CONTRACT.md`, and `MODEL_AND_RESOURCE_ROUTING.md` into a single `docs/governance/OPERATING_CONTRACT.md`; folded `MODULE_CATALOG.md`, `RUNTIME_DATA_CONSOLIDATION.md`, and `STRATEGY_RUNTIME_AND_RESEARCH.md` into a slimmed `docs/architecture/SYSTEM_OVERVIEW.md`; archived superseded `HERMES_INTEGRATION.md`, `TRADE_EXECUTION_CONTRACT.md`, `SOL_WEB*.md`, and `docs/prompts/tasks/active/README.md` under `docs/archive/legacy/` with rebased links; compressed `CURRENT_CONTEXT.md`, `ACTIVE_QUEUE.md`, `PROJECT_STATE.md`, `PRODUCT_ROADMAP.md`, and `S2_HYBRID_ML_PLAN.md` to eliminate dual-write drift and dated historical overlays.
- **Feishu card retirement:** Removed all follow-on Feishu card, V6.11 UI, and Feishu/Hermes advisory workstreams from active queues and roadmaps; legacy `quant_agent_bridge` (`v1.3.0-runtime-f0e8e9e`) stays frozen untouched until Owner-approved INFRA-2.0 Android cutover and archival.
- **V1.5 checkpoint sync:** Recorded `PKG-R22-V15-RISK-REVALIDATION` (`e7880e6`, `2.5% NAV / 5.0x` approved), `PKG-R22-V15-CONT` (`77617c1`, Neon opposite-family `ACCEPTED_OFFLINE`, `X4` dropped across ETH/BTC/SOL), and `PKG-R22-V15-JOINT` (`066ba5b`, `WORKER_DELIVERED`, pending Neon opposite-family QA). Four hard boundaries and immutable trial accounting remain intact; local commit only, zero `git push`.

## 2026-12-17 — `PKG-R22-V15-JOINT` (`066ba5b`) Neon opposite-family QA closure & `docs/engineering` push

- **Neon opposite-family QA (`ACCEPTED_OFFLINE`, `0 BLOCKING` / `2 ADVISORY`):** Independently verified Codex `gpt-6.3-astra` xHigh delivery `066ba5b401f6547394dc1847a85a61084542d80d` (parent `77617c1`, 6 disjoint files, `+1,741` lines): `ruff check` & `ruff format --check` clean, `scripts/qa/run_offline.sh` **35/35 passed**, `manifest.json` (`43a995ef...`) **12/12 outputs + 17/17 inputs SHA-256 verified**, strict `< 2026-05-01 UTC` bounds across all 6 `.npz` archives, `q40_oos_changes=0`, causal/purge/sign-orientation code audit passed, and **10/10 independent L3 recomputations** from saved `.npz` tapes matched with `0.000e+00` diff.
- **Verified V1.5 closeout disposition (`2.5% NAV / 5.0x`, `ADVERSE_PROXY`):** Rule champions cleared the V1.5 economic bar on all three assets (`ETH Q40:X0@12H +36.2%` parsimony pick / `Q40:X3 +69.3%`, `BTC Q40:X3 +33.5%`, `SOL Q40:X3 +22.7%`; `0` SOL mark-gap exposures); neither Native ML nor Hybrid superseded simple rules. Advisories carried to `Astra Local` S3/V1.6 planning: (`P2-JOINT-01`) resolve ETH `Q40:X3` dominance (`+33.1 pp` return, `+43.9 pp` LBWO) vs `X0@12H` parsimony; (`P2-JOINT-02`) address `108/120` concurrent 2026-stub drawdown days and DEV multiplicity in S3 stress.
- **Authorized publication:** Synchronized `docs/engineering` (including V2.1 slimming and `V15-JOINT` QA closure) to `origin/docs/engineering` per explicit Owner instruction; `validate_docs.py` passed with zero secrets/private paths/private URLs. Holdout, Registry, and production runtime remain untouched.

## 2026-12-17 — R5 host-protection refinement: bounded intra-task multiprocessing (`3–6` workers)

- **Owner-directed R5 update:** Updated `docs/governance/OPERATING_CONTRACT.md` (which superseded `MODEL_AND_RESOURCE_ROUTING.md` in V2.1), `AGENTS.md`, `ACTIVE_QUEUE.md`, `S2_HYBRID_ML_PLAN.md`, and worker/research bootstraps to retain the outer cross-thread exclusive `flock` lock (`flock -x -w 180`) while formally enabling **bounded intra-task multiprocessing (`3–6` workers)** for independent asset/stream/scenario shards inside a single locked heavy job.
- **Memory safety rule:** Workers are dynamically capped by `max_workers = min(6, max(1, (MemAvailable_MiB - 1536) // 700))` (`1.5 GiB` host headroom, `700 MiB/worker`), with per-worker math threads kept at `1` (`OPENBLAS/OMP/MKL/NUMEXPR/ARROW_NUM_THREADS=1`, `VECLIB_MAXIMUM_THREADS=1`). Exploratory sweeps may use vectorized/`float64` screening paired with sampled or finalist exact `Decimal` `lifecycle.py` parity verification. Documentation-only local commit; zero `git push`, zero runtime/Holdout/Registry mutations.

## 2026-12-17 — `PKG-R22-V15-SHORT-EXT-72H` (`3787ea5`) Astra Local QA, V2.0 code base (`25e8a76`), and R2.2 V2.0 adoption

- **Astra Local opposite-family QA (`ACCEPT_WITH_ADVISORIES`, 0 `BLOCKING` / 3 `ADVISORY`):** Independently verified AGY-A `gemini-4-neon-xhigh` delivery `3787ea5941c18bf5ac8330e6a2ff6fc91b3074b6` (parent `066ba5b`): Ruff clean, `37/37` offline tests, `19/19` input + `6/6` output SHA-256 hashes, `560` account summaries / `410` nulls / `210` screen verdicts (`<= 3.64e-12 USDT` Decimal conservation), causal `X3_PROT@72H` jump-gap counterexample, and SOL Nov 2023 mark-gap fail-closed handling. Overrode Worker's blanket 3-asset upgrade to lock Sleeve A as **`ETH Q40:X3@24H`**, **`BTC Q40:X3_PROT@72H`**, **`SOL Q40:X3@24H`** (`SOL X3_PROT@72H` kept as single shared-account substitution test; ETH `M2_FADE_REJ` and SOL bare `X3@72H` retired).
- **Local V2.0 code baseline (`feat/r22-v20-base @ 25e8a76f75dbdf21691e9f4365911e0d7044ca36`):** Neon WEB created a clean worktree from `3787ea5` and fixed `P2-72H-01` (`PURGE_72H_MS = 74h10m = 267,000,000 ms`, updating `s2_v15_short72_{contracts,report}.py` and `test_r22_s2_v15_short72.py`), passing Ruff and `95/95` combined V1.5+72H offline tests via `scripts/qa/run_offline.sh`.
- **R2.2 V2.0 execution plan adopted (reconciled across Astra Local, Neon WEB, and Owner):** Retained Research 2.2 charter and upgraded S2 plan to V2.0 covering: (1) shared `10,000 USDT` single-account margin with Owner-locked risk caps (`2.5%` single / `<= 7.5%` Sleeve A primary vs `5.0%` control / `<= 10.0%` Sleeve A+B combined / `<= 5.0x` gross leverage) + P1 1D slow-regime check (`V20-PORT-BASE`); (2) orthogonal `3D-14D` Sleeve B (`B1` cross-sectional RS with spread vs leg stop & pair-composition audit, `B2` spot-led active flow, `B3` crowding with long/short split + carry control, `B4` trend-efficiency control; `V20-B-PATH`); (3) Feature Engineering 2.0 (`F1-F3`, 7 net-new features reusing local `DATA-03`/`DATA-04`, One-Block-At-A-Time kill gate); (4) Sleeve A Hybrid Meta-ML (3-asset pooled L2 Logistic learnability pre-gate -> `mean(w)=1.0` continuous sizing); (5) Holdout conservation (optional Sleeve A `L4 Forward Shadow`; one-shot Holdout reveal for converged system); (6) low-priority future structural stop-loss study only after core V2.0 milestones (zero ATR-multiplier grid sweeps).
- **Authorized publication:** Merged `origin/docs/engineering` (`9a681bf`), validated `validate_docs.py` PASS, and pushed updated `docs/engineering` to GitHub per explicit Owner instruction; `feat/r22-v20-base` stays local (`main` unchanged at `5488078`).

## 2026-12-17 — Added `Neon Local` (`AGY gemini-4-neon xhigh`) primary local Controller role

- Added `docs/prompts/bootstrap/NEON_LOCAL.md` with the same first-principles, zero-defensiveness, minimal-input / high-signal-output contract as `ASTRA_LOCAL.md`, positioning local T3 `AGY` (`gemini-4-neon`, `xhigh`) as Primary Local Controller (Infra & Research orchestration, direct local execution/doc sync, and Codex/Astra opposite-family QA), while retaining `Neon WEB` as an optional Web/mobile companion.
- Updated `AGENTS.md`, `docs/INDEX.md`, `docs/governance/OPERATING_CONTRACT.md`, `docs/prompts/bootstrap/ASTRA_LOCAL.md`, `docs/project/CURRENT_CONTEXT.md`, and `scripts/validate_docs.py`; validated `validate_docs.py` PASS and committed locally without `git push`.

## 2026-12-17 UTC — Research 2.2 Wave 1 independent B-PATH QA

- `ARCH-QA-R22-V21-ASTRA`: `HOLD` on B-PATH engine `123934f` for `P0-BPATH-01`; `SKIP_V20_B_L3` independently upheld; F1–F3 cache separately `ACCEPT_WITH_ADVISORIES`. See [PROJECT_STATE](PROJECT_STATE.md). Recommendations did not ratify V2.1 or authorize dispatch.
