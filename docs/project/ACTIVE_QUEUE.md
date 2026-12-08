# QUANT v1.0 — Active Queue

**Last runtime snapshot:** 2026-12-06 10:04-10:07 UTC
**Planning/source-worktree overlay:** 2026-12-08 morning sync; see Section 19.
**Queue status:** Section 19 supersedes corresponding rows in Section 18. Other routing is unchanged. See PROJECT_STATE Section 33.

This is the only live task queue. Project status remains in [PROJECT_STATE.md](PROJECT_STATE.md).

## 1. Active work / next valid gates

| Priority | Task | Accountable Controller | Independent reviewer | State | Next valid action |
|---|---|---|---|---|---|
| P0 | Guardian P0 pin reconciliation | Neon WEB | Neon WEB for Codex correction | WORKER_DELIVERED / QA_PENDING | 6a0259c 139/139; review TLS/pins and v2-to-v1 rollback, no deployment |
| P0 | G3 / Guardian reliability | Owner / accountable Controller | Opposite family | NOT_QUALIFIED | Actual protection and delivery remain unverified |
| P1 | CLIENT-01 runtime C | Sol WEB | Sol WEB | WORKER_DELIVERED / QA_NOT_REVERIFIED | a59cf916 373/2/12; independent runtime QA and A/C semantics |
| P1 | W1.5B funding jitter admission | Neon WEB | Neon WEB | WORKER_DELIVERED / QA_PENDING | 2772cbe 261 PASS; inspect four-file scope and signed raw timestamp preservation |
| P1 | W2-A blind DEV recovery | Owner decision first | Opposite family | STAGE0_HOLD / FRESH_AUTH_REQUIRED | First grant used; after W1.5B QA obtain new single-use grant; no automatic retry |
| P1 | W2-B ABC operations pre-integration | Owner decision first | Opposite family | PLANNED / BLOCKED | Guardian and CLIENT-01 acceptance, rollback and separate integration authorization |
| P1 | W3-A Gate R3 / W3-B final integration | Owner decision first | Opposite family | NOT_AUTHORIZED | W2 feasibility or Day-7 no-change decision; separate trial and release gates |
| P0 | G1 closeout — Static CA Pin & Nonzero Live Protection | Owner decision first | Opposite family | STEP_2_RECONCILED / CLOSEOUT_OPEN | Static CA pinning and natural nonzero-position protection remain open. Live verification requires separate grants and natural positions. |
| P1 | Sol WEB F04–F06 residual branch recheck & II-A provenance | Neon WEB | Sol WEB | OPEN_REVIEW | Reconcile remaining F04–F06 branches against 69bd108 without claiming cross-family QA of Codex implementation; II-A dedicated receipt remains unverified |
| P2 | G5 — Wave III/IV (Macro/Sentiment, WS Sentinel, 2nd Market) | Owner decision first | To be assigned | DEFERRED_BY_OWNER | Revisit only after stable daily use (G3); no speculative abstraction |
| P2 | Remaining G-03 warnings and Gate C | Owner decision first | Opposite family | SEPARATE_GATES | No implied activation |

Canonical delivery and acceptance criteria: [PRODUCT_ROADMAP](PRODUCT_ROADMAP.md).

### Completed development deliveries

| Package | Worker status / revision | Python 3.12 tests per install mode | Scope |
|---|---|---|---|
| I-1..I-3 & Wave I consolidation | COMPLETED, ff20718 | 1019 | Owner closed progression |
| II-A | COMPLETED, a780bbe | 1039 | Worker-reported; independent closure not verified |
| L2 fix | COMPLETED, a795203 | 74 focused | Neon ACCEPTED_WITH_BOUNDED_SCOPE; Owner RO FRESH USER_SUPPLIED |
| II-B1 | COMPLETED, 4ac46a5 | 1052 | Sol HOLD_CORRECTIONS_REQUIRED (`F01–F06`) retained as historical receipt |
| II-B2 | COMPLETED, 272ee55 | 1061 | Neon ACCEPTED_OFFLINE (`QA-RECEIPT-NEON-PKG-II-B2-20261201`) |
| II-C strategy core | COMPLETED, dccb047 | 1072 | Neon ACCEPTED_OFFLINE (`QA-RECEIPT-NEON-PKG-II-C-20261202`); macro/sentiment & WS deferred |
| II-FIX B1 integration | COMPLETED, 766489c | 1091 | Neon ACCEPTED_OFFLINE (`QA-RECEIPT-NEON-PKG-II-FIX-20261202`); Sol confirmed F01/F02/F03 offline path |
| P1-B Live E2E Acceptance | COMPLETED (read-only on `766489c`) | 4 live/drill stages PASS | Component-level live market, RO account, native Hermes LLM, and Feishu acks; not sustained daily-use proof |
| 11-Capability Architecture Audit | COMPLETED (pinned `766489c`) | Read-only audit | Neon ACCEPTED_OFFLINE (`QA-RECEIPT-NEON-PKG-ARCH-AUDIT-20261202`); 35 findings & P0–P2 roadmap |
| Multi-Regime Strategy Suite | COMPLETED, 4d48c8b | 1110 | Neon ACCEPTED_OFFLINE (`QA-RECEIPT-NEON-PKG-STRATEGY-REGIME-SUITE-20261202`); 3 `SHADOW_ONLY` families |
| P0 Daily-Use Hardening | COMPLETED, 66386ff | 1122 | Neon ACCEPTED_OFFLINE (`QA-RECEIPT-NEON-PKG-P0-HARDENING-20261202`) |
| P1 Architectural Simplification | COMPLETED, de0648f | 1115 | Neon ACCEPTED_OFFLINE (`QA-RECEIPT-NEON-PKG-P1-ARCH-20261202`) |
| **G0 Consolidated Candidate** | **COMPLETED, 69bd108** | **1127** | **Neon ACCEPTED_OFFLINE (`QA-RECEIPT-NEON-PKG-V12-CONSOLIDATED-20261202`, 25/25 targeted reproduced); frozen paths 0 diff** |
| G1 Live 5-Route & History Probes | COMPLETED probes on 69bd108 | Bounded route success | Step 1 R2 PASS. Step 2 RECONCILED_PROBE_SCRIPT_ENUM_MISMATCH, original aggregate PARTIAL_OR_FAIL receipt retained. Temporary approvals removed per receipts. Overall qualification open. |
| G4 Scientific Design | WORKER_DELIVERED on 69bd108 | Report-only, 3/3 seal | Neon ACCEPTED_DESIGN_ONLY with four non-blocking pre-enrollment notes. Owner preregistration decision pending. |
| G2 Native Daily-Use Runtime & 5-Symbol Expansion | FAST_FORWARDED to d90b7810 | 1137/1137 per mode, Worker-reported | Neon ACCEPTED_OFFLINE and reproduced 85/85 targeted offline. Frozen paths 0 diff. |
| G4 Certified OI offline implementation | FAST_FORWARDED to 20b26513 | 1056/1056 default testpaths | Neon ACCEPTED_OFFLINE, 145 targeted incl. Radar; venue canary and complete shadow capture remain separate |
| G2.5 Daily-Use UX | FAST_FORWARDED to a26b1b71 | 1158/1158 incl. 99 Radar, Worker-reported | Neon ACCEPTED_OFFLINE; 365-day grant support, installed-stopped; no live readiness |
| v1.3 W1 Track 1 Engine Core | DELIVERED dc19a9f3 | 65 targeted independently reproduced | Neon ACCEPTED_OFFLINE; integrated in Wave 2 |
| v1.3 W1 Track 2/3 R2 | a3c5362 / f0561a5 merged | 30 focused / 123 research Worker-reported | Sol combined review referenced by Wave 2 task; Track 2 residual fixes integrated, Track 3 scoped bar replay |
| v1.3 W2 Unified Takeover | e447fa74 merged and installed | 1215/1215 incl. 99 Radar; 65 Neon targeted | ACCEPTED_OFFLINE; active timers now observed; not G3 acceptance |
| SCI-01 Alpha Mechanism Research | reports delivered 5/5 | report-only | ACCEPTED_DESIGN_ONLY per committed docs and EXP-0 task; standalone Sol receipt unavailable |
| ARCH-01 / EXP-0 design reports | sealed 3/3 each | report-only | subsequent implementation tasks authorized; standalone design QA not independently verified here |
| ARCH-SIMPLIFY / SCI-EXP0-IMPL | d0d8110 / 7c0496f imported into isolated afbf62d9 | 205/4 and 68/2 pass/fail | limited acceptance supplied; initial integration HOLD preserved |
| A / T1 WSL same-SHA qualification Run 2 | afbf62d9 unchanged | 1289/1289 each editable/wheel, manifest PASS | Worker gate PASS, SCI-02A task references accepted A; standalone Neon receipt not inspected; no main FF |
| CLIENT-01 Bridge | 606621d5 | 77 targeted independent per C task | ACCEPTED_OFFLINE_SCOPED reference, runtime C delivered separately |
| EXP0A adapter | afb55ac1 merged into SCI-02A base 016582e | 15 targeted Worker-reported | limited acceptance referenced by sealed SCI-02A task; no real DEV projection |

No further Worker dispatch is inferred. Exact provenance and limitations: [PROJECT_STATE](PROJECT_STATE.md).

## 2. Closed lanes — no follow-on implied

| Lane | Disposition | Limit |
|---|---|---|
| Wave I progression | OWNER_DECLARED_CLOSED | Offline consolidation complete; not release/deployment acceptance |
| Wave 3 Lean Gate B progression | CLOSED_BY_OWNER_WAIVER | LB-06/LB-07 waived for progression; not independently accepted as PASS |
| M2 A2-I TXN-LITE | Controller-closed | RC3 installed-stopped only |
| M3 Option A | Controller-closed | Startup accepted; in-process runtime unverified |
| F2-B single-use blind audit | Controller-closed | DEV-only evidence; inconclusive; no rerun |
| A2-R-LITE Phase 2 | Accepted | Isolated plugin registration only |
| G1-C / G3 / RC3 | Offline release accepted | Not production runtime proof |
| DOC-06 / DOC-07, Wave H, and P1-A docs lanes | Closed within their documentation scopes | No runtime or operational acceptance |

## 3. Global queue rules

- One accountable Controller per task; name the opposite WEB family as independent reviewer when QA is required.
- No duplicate dispatch, autonomous child-task dispatch, or automatic retry.
- A task proposal or prompt is not a dispatch. T3 launch/send/steer requires exact Owner confirmation for the task, executor, scope, and start mode.
- Use one writer per path. Parallel tasks require disjoint worktrees and write sets.
- Preserve all dirty, staged, untracked, and immutable evidence. Never reset, clean, stash, or overwrite unrelated work.
- Record Worker delivery, independent QA, Controller acceptance, and Owner authorization as separate states.
- A completed queue item does not authorize a follow-on task.

## 4. Current execution authority

Installed e447fa74 remains accepted baseline. A same-SHA final tests/manifest PASS but no main merge; B/C and SCI-02 boundaries remain separate. Three SCI-02 Round 1 contracts authorize only synthetic engineering/report work, not empirical trials, registry changes or live activation. No automatic retry/dispatch, emergency release or full integration without exact Owner decision. TRADE=DISABLED, HOLDOUT=LOCKED, S9=DEFAULT_OFF, F2-B=CLOSED, M_global=19, DSR increment=0.

## 5. Historical three-wave planning snapshot (2026-12-03 08:14 UTC)

Canonical plan: [V14_THREE_WAVE_STRATEGY_EXECUTION_PLAN_20261203](V14_THREE_WAVE_STRATEGY_EXECUTION_PLAN_20261203.md). Historical planning snapshot; Section 6 supersedes its statuses. Do not duplicate-dispatch predecessor tasks.

| Priority | Task | Requested executor / independent QA | Current state | Next valid gate |
|---|---|---|---|---|
| P0 | W1-C Guardian / `PKG-V13-OPS-GUARDIAN-CLIENT-CLEAR` | Neon WEB audit; optional Codex patch only under a separate exact scope | `2dc7373`; 136/3 reported; QA not closed | Read-only audit; verify three legacy assertion/pin findings; bounded correction only if authorized; v2→v1 rollback |
| P0 | W1-C CLIENT-01 / `PKG-V13-OPS-GUARDIAN-CLIENT-CLEAR` | Sol WEB independent QA | `a59cf916`; 373/2/12 reported; QA pending | Review runtime semantics, pins, deselected coverage and production-default-off boundaries |
| P1 | W1-A / `PKG-V14-SCI02-DEV-BRIDGE` | T3 Codex Sol High/Max request / Neon WEB QA | `a46c82cc` base merge assembled; bridge implementation not verified | Resolve write-set discrepancy; implement A1/A2/A3/A5; 156 legacy + negative-boundary tests |
| P1 | W1-B / `PKG-V14-SCI02-REGISTRY-AND-ADDENDUM` | T3 AGY-B Neon High/XHigh request / Sol WEB QA | Isolated branch at `afbf62d9`; no delivery commit observed | Ledger V2 atomic/deduplication; registry policy sync; append-only R2 addendum and seal |
| P1 | W2-A / `PKG-V14-GATE-R1R2-BLINDED-DEV-AUDIT` | To be named in sealed task contract | Blocked on W1 acceptance and Owner authorization | One public-DEV blind authorization; 0 outcome reads, 0 trial consumption, `M_global=19` |
| P1 | W2-B / `PKG-V13-ABC-OPS-INTEGRATION-PREP` | To be named in sealed task contract | Blocked on W1-C QA and Owner authorization | Offline A+B+C pre-integration, unified pins, dual-mode regression, rollback |
| P1 | W3-A / `PKG-V14-GATE-R3-EXP1-STAGE2A` | To be named in sealed task contract | Not authorized; blocked on W2-A | Separate Gate R3 Owner grant; atomic +3 reservation; signed envelopes and preregistered run |
| P1 | W3-B / `FINAL-INTEGRATION-ABC-SCI` | To be named in sealed task contract | Not authorized; blocked on W2-B and W3-A decision/timeout | 1,300+ full WSL dual-mode regression, release manifest, final Owner release grant |

### Queue admission and sequencing rules

- W1-A and W1-B have disjoint declared source/test write sets and opposite-family QA. W1-C is a separate operations clearance lane. Use one writer per path and isolated worktrees.
- W1-A's current `a46c82cc` base delta includes an undeclared `simple_baseline.py` change and lacks the planned `test_v14_sci02_dev_bridge.py`; reconcile before implementation acceptance. `exp0_admission.py` is unchanged from base.
- W1-A and W1-B may merge to `v14-sci02-r2-ready` only after each independent QA passes. Record one combined cross-contract closeout; do not create three additional Phase 4 documents.
- W2-A requires W1 acceptance and one Owner public-DEV blind authorization. If swing starvation is proven, permit at most one pre-outcome RH-1 structural switch rerun; otherwise stop `INCONCLUSIVE`.
- W2-B requires W1-C Guardian and CLIENT-01 acceptance plus Owner integration authorization. No host deployment or live operation is implied.
- W3-A requires W2-A feasibility and separate Owner Gate R3 authorization. The `+3` trial reservation is atomic; no partial reservation or auto-retry.
- W3-B requires a final Owner release authorization. Day-7 timeout defaults the strategy decision to `NO_STRATEGY_CHANGE`; incomplete research continues offline and does not waive operational release checks.
- No auto-dispatch, automatic retry, branch merge, release, strategy promotion, Holdout access or trade enablement is created by this queue update.

## Executor routing overlay — R4.3 (2026-12-03)

Permanent allocation is approximately 1:1:1 Codex/AGY-A/AGY-B by substantive T3 workload. For new parallel proposals, distribute eligible lanes across distinct accounts where practical and explain deviations. Earlier requests remain historical or task-specific; do not change already authorized routes or launch duplicate workers. Temporary Owner quota/effort overrides are conversation-local, not persistent defaults. See MODEL_AND_RESOURCE_ROUTING. Task statuses and gates are unchanged by this revision.

## 6. Current three-wave gates (2026-12-03 12:14 UTC)

| Package | Disposition | Next gate |
|---|---|---|
| W1-A 43e77cc / W1-B 0dfd693 | ACCEPTED_BY_SUPPLIED_QA_REFERENCE / MERGED c147e39 | Preserve exact lineage and original receipts |
| W1.5 projector 0afbf60 | 251 PASS / ACCEPTED_BY_SUPPLIED_QA_REFERENCE | Superseded for blind recovery by W1.5B candidate only after QA |
| W2-A initial | HOLD_DATA_SCHEMA_MISMATCH; R1/R2 NOT_RUN | Preserve 6/6 seal; do not consume prior grant again |
| W1.5B 2772cbe | 261 PASS / QA_PENDING | Neon independent QA; then separate fresh Owner W2 grant |
| W1-C Guardian 6a0259c | 139 PASS / QA_PENDING | Review pin/TLS reconciliation and rollback; no deployment |
| W1-C CLIENT-01 a59cf916 | QA_NOT_REVERIFIED | Sol independent runtime review |
| W2-A recovery | NOT_AUTHORIZED | Actual blind admission of DEV/WF1-WF6, then R1/R2; no outcomes or trial burn |
| W2-B | BLOCKED | Both operations candidates accepted, exact integration grant |
| W3-A / W3-B | NOT_AUTHORIZED | Feasibility, R3 access accounting, full release gate or Day-7 NO_STRATEGY_CHANGE |

R2 addendum resolves four-branch naming; reserve vs counted-access trial semantics supersede earlier simplified wording. Current evidence-local counts 19/19. R4.3 permanent balance remains unchanged; no new dispatch or release authority.

## 7. Current four-lane pragmatic queue (2026-12-03 13:25 UTC supplied plan — supersedes Section 6)

Refreshed with `PLAN-QA-SOL-NEON-V14-TRADE01-20261203`, `QA-RECEIPT-NEON-PKG-V14-W15B-FUNDING-JITTER-20261203`, `QA-RECEIPT-NEON-PKG-V13-GUARDIAN-P0-R2-20261203`, and `QA-RECEIPT-SOL-PKG-V13-CLIENT01-RUNTIME-INTEGRATION-20261203`:

| Lane / Priority | Package | Controller / Independent QA | State | Next Valid Action |
|---|---|---|---|---|
| **P0-A** Emergency Ops | Guardian `A+B` emergency release slice (`afbf62d9` + `6a0259c1`) | Neon WEB / Sol WEB | `READY_FOR_OWNER_EVAL` (live Guardian 31/120 = `25.83%` failures > `10%`) | Under package-level Owner authorization: assemble offline `A+B` candidate, verify dual-mode + v2→v1 cache backup/rollback plan, then separate Owner deploy approval; do NOT wait for EXP-1 or TRADE-01. |
| **P0-B** Science | Wave 2 R2 `PKG-V14-GATE-R1R2-BLINDED-DEV-AUDIT-R2-20261203` | Neon WEB / Neon QA + Sol Gate R2 co-audit | `RUNNING` (Codex on `2772cbe0`; 5/7 reported by Owner at 21:25 UTC+08:00, final seal pending) | Wait for completion; verify blind firewall, 15-state conservation, `M_global=19`; jointly decide separate Gate R3 authorization (+3 reservation capacity; count on access), one permitted pre-outcome RH-1 rerun if starvation criteria met, or NO_STRATEGY_CHANGE for release if insufficient/Day-7 cutoff. |
| **P1-A.1** Ops Clearance | CLIENT-01 lock-free regression (`a59cf916`) | Sol WEB / Sol WEB | `SOURCE_AND_CONTRACT_PASS / REGRESSION_PENDING_LOCK` | Run one targeted regression pass once R5 lock is free (no code rewrite); close `C-INT-02` & pins in ABC integration, `C-INT-01` in `TRADE-01C`, `C-INT-03` in combined runtime check. |
| **P1-A.2** Product (`TRADE-01A`) | `PKG-V14-TRADE01A-TRANSPORT-FIXTURE` | Neon WEB / Neon QA (Codex High) | `PROPOSED / AWAITING_PACKAGE_AUTH` | Implement USD-M normal & Algo trade transport, route table, `FixtureExchange`, `DISABLED`/`SIMULATION` modes (zero API key, zero live calls). |
| **P1-A.3** Product (`TRADE-01B`) | `PKG-V14-TRADE01B-PLANNER-COORDINATOR` | Sol WEB / Sol QA (AGY-A High, per R4.3) | `PROPOSED / AWAITING_PACKAGE_AUTH` | Implement deterministic `trade_planner.py`, `TradeIntentV1`/`TradeConfirmationV1`, SQLite durable coordinator, TP/SL orchestration, partial-fill & restart recovery. |
| **P1-A.4** Product (`TRADE-01C`) | `PKG-V14-TRADE01C-FEISHU-HERMES-UX` | Sol WEB / Sol QA (AGY-B High, per R4.3) | `PROPOSED / AFTER_CLIENT01_LOCK_REGRESSION` | Wire V4 Opportunity/Position/Order cards, `C-INT-01` outbound buttons, confirmation cards, Hermes NL `TradeIntentV1` drafting, and journal fill linkage. |
| **P1-B** Final Release | `TRADE-01-INT` + `FINAL-INTEGRATION-ABC-SCI-TRADE` | Joint Sol + Neon | `NOT_AUTHORIZED` | Merge accepted ABC ops + offline-qualified `TRADE-01` + Gate R3 decision (or Day-7 `NO_STRATEGY_CHANGE`), run full WSL dual-mode suite + manifest, request final Owner release authorization (`TRADE_MODE=DISABLED`). |

Package-level Owner authorization applies prospectively to offline engineering packages; real live trading activation, API-key setup, Gate R3 trial enrollment, Holdout access, and host deployment remain separate explicit gates.

The 21:25 plan explicitly sequences one CLIENT-01 regression on unchanged SHA when the R5 lock is free, then one Owner package-level authorization for the three TRADE-01 lanes (A Codex High, B AGY-A High, C AGY-B High). Preserve the existing contract write sets; no new source changes or dispatch inferred. P0-A A+B emergency deployment is a separate decision and never waits for the scientific/product lanes. P1-B reconciles pins once after accepted inputs; final full dual-mode and manifest checks remain required. Day-7 incomplete science defaults to NO_STRATEGY_CHANGE, not an operational waiver. The 5/7 admission status is supplied progress, not a sealed conclusion. See PROJECT_STATE section 22 and the v1.4 plan section 10.

## 8. Current five-lane master queue (supersedes sections 6-7 and stale rows in section 1)

| Lane | Package / route | Current disposition | Next valid action |
|---|---|---|---|
| P0-A | PKG-V13-EMERGENCY-AB-SLICE-PREP-20261203 / Codex High, Neon QA | PROPOSED; separate deployment gate | Verify existing grant, resource lock; offline merge A afbf62d9 + B 6a0259c; dual-mode, cache rollback, manifest, independent QA; separate Owner deployment decision |
| P0-B | PKG-V14-GATE-R1R2-BLINDED-DEV-AUDIT-R2-20261203 / Neon QA + Sol statistical review | WORKER_DELIVERED / INCONCLUSIVE / QA_PENDING | Seal 8/8 verified; review definitions, anti-leakage, conservation and thresholds; no automatic R3 or RH1 rerun |
| P0-C | PKG-V14-SCI03-QUANT-STRATEGY-ML-RESEARCH-SWARM-20261203 / Gemini Swarm, Sol QA | PHASE_A_PROPOSED / AWAITING_VERIFIED_GRANT | R5 Light read-only workshop; 7-9 roles; incorporate accepted SCI-02 results or stopping decision; optional Phase B separately authorized |
| P1-A CLIENT | a59cf916 / Sol independent QA | SOURCE_AND_CONTRACT_PASS / REGRESSION_PENDING_LOCK | One targeted regression under R5 lock, no code rewrite |
| P1-A TRADE A | TRADE-01A / Codex High, Neon QA | PROPOSED | Verify grant and source baseline; fixture transport; no live calls |
| P1-A TRADE B/C | TRADE-01B AGY-A High / TRADE-01C AGY-B High; Sol QA | PROMPTS_PRESENT / DELIVERY_NOT_OBSERVED | Verify existing T3 threads and exact authority; no duplicate dispatch; disjoint light work; shared-lock heavy tests |
| P1-B | TRADE-01-INT and FINAL-INTEGRATION-ABC-SCI-TRADE | NOT_AUTHORIZED | Accepted ABC ops, TRADE offline, SCI-02 decision and accepted SCI-03 Phase A; unified pins, dual-mode, manifest, independent QA and separate release grant |

Authoritative sequence and consolidated **inactive** authorization template: [Master Plan](V14_MASTER_FINAL_PLAN_20261203.md). Phase A scope: [SCI-03 contract](../architecture/SCI03_SWARM_EXECUTION_CONTRACT.md). Exact TRADE interfaces unchanged. R5 lock must be acquired for ordinary/heavy regressions, never bypassed; emergency prep priority once available. No empirical outcomes or new trial enrollment by this sync. Reserve vs counted access remains distinct (R3 +3 capacity, M_global becomes 22 only after all three counted accesses). R4.3 balanced routing and proportional governance apply.

## 9. Post-P1-B release readiness queue (2026-12-04 12:36 UTC — supersedes Section 8)

All offline engineering, science audit, and final integration QA gates for v1.4 are closed. No background workers are active.

| Lane / Item | Candidate / Evidence | Current Disposition | Next Valid Gate |
|---|---|---|---|
| **P0-A / P1-B** Final Release Candidate (`PKG-V14-P1B-FINAL-INTEGRATION-ABC-SCI-TRADE-20261204`) | `e0ed3b053ca0b6a97f651d780c586623edf4219c` (`feat/v1.4-p1b-final-integration`; manifest `64fdb6d0...`; `9/9` OK) | **`ACCEPTED_OFFLINE`** (Neon WEB independent QA `117/117` reproduced; Worker `1,437/1,437` editable + wheel PASS; supersedes standalone P0-A `4e0eb86e` for full host upgrade while preserving `G-F03` 0-byte parity) | Separate explicit **Owner host deployment authorization** (execute `G-F03` v1 cache backup before first Guardian write, install 4 wheels, verify systemd Radar/Guardian/Hermes health with `TRADE_MODE=DISABLED`). |
| **P0-B** Wave 2 R2 Science | Read-only `2772cbe0` (`825ef7c4...`) | **CLOSED — `INCONCLUSIVE / NO_STRATEGY_CHANGE` (Branch 1)** | None for v1.4 release; `M_global=19`, `DSR_INCREMENT=0`, `HOLDOUT=LOCKED`. |
| **P0-C** `SCI-03 Phase A` | Read-only `2772cbe0` (`03678ed1...`) | **CLOSED — `CONCUR_WITH_AMENDMENTS`** (Sol WEB) | Optional post-release `SCI-03 Phase B` / v1.5 preregistration (incorporating Sol's amendments) only under separate Owner authorization. |
| **Post-Release** Live Trading Activation | Layer 3 API key + `TRADE_MODE` opt-in | **`NOT_AUTHORIZED`** (`TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`) | Separate post-release Owner authorization after host deployment soak. |

All hard invariants remain binding: `TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`, `LIVE_TRADING=FALSE`, `AUTONOMOUS_TRADING=FALSE`, `HOLDOUT=LOCKED`, `B2=FROZEN`, `S9=DEFAULT_OFF`, `F2-B=CLOSED`, `M_global=19`, `DSR_INCREMENT=0`, `HERMES=UNIQUE_HARNESS`. No deployment, merge to protected `main` (`e447fa74`), or task dispatch occurred in this documentation update.

## 10. Post-deployment v1.5 science & engineering queue (2026-12-04 16:15 UTC — supersedes Section 9)

Host deployment of `e0ed3b05` (`RELEASE-01`) and `CLIENT-02` bring-up (`owner-recurrence-v2.json` manifest/config pin sync, `UNIFIED_PREMIUM_V4`, loopback Hermes `127.0.0.1:8642` + `LoadCredential`, `quant-s5-daily-use` plugin & `quant-daily-use` skill) completed under explicit Owner authorization.

| Priority | Workstream / Package | Current Disposition | Next Valid Gate |
|---|---|---|---|
| **P0** | `OPS-01` Post-release 24h soak (`e0ed3b05`) | **ACTIVE_OBSERVATION** (Guardian & Radar running green; v2 cache `ok`; `G-F03` v1 backup sealed) | Confirm comparable 2h/24h Guardian failure-rate reduction vs historical `25.83%` baseline. |
| **P1** | **Wave 1 Offline Engineering (`Track A / B / C`)** (`PLAN-SOL-NEON-V15-SCIENCE-FIRST-ROADMAP-20261204`) | **`PROPOSED` (`CONCUR_WITH_AMENDMENTS`)** — 0 empirical trials | Owner decision on `M-02` (`WARMUP_V3=64` fail-closed vs `<=45` live 1D cache) + Wave 1 offline authorization (`Track A` Codex High / `Track B` AGY-A High / `Track C` AGY-B High). |
| **P1** | **`SCI-EXIT-01 / 02 / 03`** (`REPORT-V15-SCI-EXIT-ATTRIBUTION-20261204`) | **`PROPOSED_FOR_V15_RESEARCH`** — 0 empirical trials | Fold `SCI-EXIT-01` funnel attribution & `SCI-EXIT-03` standardized scorecard horizons into Track A / v1.5 research prep; preregister `SCI-EXIT-02` 4-arm structure-adaptive exit study (Arms A–D) prior to expanding strategy catalogue. |
| **P1** | **Wave 2 Scientific Hypotheses (`SCI-03 H1–H4`)** | **`PROPOSED`** (`H1` critical path gated only on `Track A1` acceptance) | Separate versioned preregistration + Owner empirical authorization after `Track A1` passes Neon QA. |
| **Post-Release** | `TRADE-01` Simulation soak → Layer 3 live trading | **`NOT_AUTHORIZED`** (`TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`) | Separate Owner authorization for `SIMULATION` UX soak, then independent post-soak Layer 3 activation decision. |

Hard invariants remain unchanged: `TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`, `LIVE_TRADING=FALSE`, `AUTONOMOUS_TRADING=FALSE`, `HOLDOUT=LOCKED`, `B2=FROZEN`, `S9=DEFAULT_OFF`, `F2-B=CLOSED`, `M_global=19`, `DSR_INCREMENT=0`, `HERMES=UNIQUE_HARNESS`. No task dispatch or trial enrollment occurred in this planning update.

## 11. Current v1.4.x / v1.5 execution queue (2026-12-05 UTC+08:00)

| Priority | Workstream | Disposition | Next action |
|---|---|---|---|
| P0 | OPS-01 e0ed3b05 | ACTIVE_OBSERVATION; latest Radar/Guardian exits successful | Compare actual 2h/24h failure and delivery/protection rates with historical baseline; do not infer completion from service metadata. |
| P1 | Track A d7c84dc / Neon | WORKER_DELIVERED / QA_PENDING | Independent A1/A2 scope review; 208 PASS + one deselected historical replay source pin to reconcile, verify MTM/DSR/cost and SCI-EXIT helpers. |
| P1 | Track B 26ad71b / Sol | WORKER_DELIVERED / QA_PENDING | Independent 34-test scope, 64 vs 45 warmup guard, causal state exclusivity, immutable M-03 interface; no production routing change. |
| P1 | CLIENT-02 polish cb5da34 / Sol | WORKER_DELIVERED / QA_PENDING | Independent V4 fallback/dedup, summary causal return, rollback and visual review; verify live plugin registration and model-to-card delivery separately. |
| P1 | Track C OpportunityScoreV2 | PLANNED / DELIVERY_NOT_OBSERVED | Check existing task/thread authority first; use accepted B interface, disjoint scope. AGY-B was used for CLIENT-02; rebalance next lanes per R4.3, not by a permanent provider preference. |
| P1 | H1 reduced two-arm family | PROPOSED | A1 independent acceptance, versioned preregistration and separate empirical authorization; no dependency on unrelated UI or B/C integration. |
| P1 | SCI-EXIT-01/03 | OFFLINE_HELPERS_DELIVERED in A1 | Review existing helpers; plan causal attribution, integration and standardized prospective observation rather than duplicate implementation. |
| P1 | SCI-EXIT-02 | PROPOSED | Matched-entry common-risk exit comparison; preregister and account for outcome access before formal study. |
| P2 | H2/H3/H4 | PROPOSED | A2 data path, V3/ScoreV2 shadow comparison, conditional lightweight ranker respectively; follow accepted roadmap amendments. |
| P1 | Post-QA integration / release | PLANNED | Reuse accepted commits, reconcile pins once for relevant package, run existing release tests, separate deployment decision; UI patch can be qualified without waiting for scientific results. |
| Later | TRADE simulation UX / live activation | NOT_AUTHORIZED by this sync | Separate Owner product decision; installed trade remains DISABLED. |

Three independent QA scopes may be reviewed in parallel, with R5 shared heavy-test admission. Reuse evidence and avoid redundant reviews. No new task launched or trial enrolled. See PROJECT_STATE section 25 and PRODUCT_ROADMAP section 14.

## 12. Current execution queue — 2026-12-05 14:58 UTC

Supersedes all earlier queue sections. Do not re-dispatch historical completed packages.

| Priority | Task | State | Next valid action |
|---|---|---|---|
| P0 | PKG-V15-STAGE2-CONSOLIDATED-INTEGRATION-20261205 | WORKER_DELIVERED d054f95, AGY-B completed | Sol independent QA; five tips present, 3/3 seal, Worker 1227 editable + 281 targeted wheel PASS; no duplicate dispatch |
| P0 | Stage 2 independent QA | READY_FOR_REVIEW / NOT_YET_ACCEPTED | Verify exact ancestry, conflict resolutions, delivery identity, Option B, V5, frozen source, pins, scientific accounting, test scope and seal |
| P0 | v1.5 release / native Hermes canary | NOT_AUTHORIZED by this sync | After accepted integration, one explicit bounded Owner release decision including rollback, native provider configuration, plugin replacement, model call, V5 screenshot and runtime observation |
| P1 | H1 S01 96h | CLOSED / L2_FAIL / NO_STRATEGY_CHANGE | No repeat or tuning of same exposed hypothesis; retain results as negative evidence |
| P1 | H1 S02 48h | L1_INCONCLUSIVE / NOT_ENROLLED | Exact-cut pair shortage; design a scientifically defensible new versioned comparator if warranted, preregister before new outcome access; no automatic retry |
| P1 | SCI-EXIT-02 | OFFLINE_HARNESS_ACCEPTED | Separate bounded empirical protocol/authorization; preserve FAITHFUL_B2 vs FORCED_ENTRY_DIAGNOSTIC cohorts |
| P1 | H2 PURE_RANGE Sweep / Price-only Squeeze | RESEARCH_PROPOSED | Versioned mechanism and L1 feasibility; distinguish V2 LOW <0.70 vs V3 compression <0.65 |
| P1 | H3 V3 / ScoreV2 shadow | COMPONENTS_ACCEPTED_OFFLINE | Stage 2 integration and separate runtime observation; measure coverage and duplicate computation, no strategy promotion |
| P2 | H4 logistic ranker | DEFERRED | S01 L2 condition failed; do not train under original H4 contract |
| P2 | Portfolio / other ML | CONDITIONAL | Require standalone evidence, not combination masking negative expectancy |
| Ongoing | OPS / private account protection | OBSERVATION | Monitor existing scheduled runtime under current permissions; nonzero protection, native AI and mobile rendering not established by metadata |
| Later | Trade simulation/live | NOT_AUTHORIZED | Separate Owner decision; keep TRADE disabled |

Current counted M_global=20; cumulative DSR_INCREMENT=+1 from 19, new increment=0 for integration/documentation. Holdout locked; no registry change. Track A/B/C, Lane 2/3, CLIENT-03A/B and OPTIONB-F01 are closed offline. Current integration contract controls exact write set and test scope; do not expand to new feature work or require all research hypotheses to pass before software release.

## 13. Current execution queue — 2026-12-06 10:07 UTC

Supersedes sections 1-12. Completed T3 delivery is not independent acceptance. No duplicate dispatch.

| Priority | Item | State | Next valid action |
|---|---|---|---|
| P0 | Stage 2 d054f95 | ACCEPTED_OFFLINE / DEPLOYED then superseded | Closed; reuse Sol receipt, no repeat integration |
| P0 | v1.5.1 fae80a2 bounded release | INSTALLED / WORKER_CANARY_PARTIAL | Neon independent release/receipt review; reconcile native verification failure and rollout observations |
| P0 | Native advisory reply token semantics | OPEN | Review both CLIENT-05 designs: separate visible vs reasoning/aggregate counters, retain visible content and total budget, schema and numerical binding; no blind retry |
| P0 | OPS-01 / REL-OBS-02 | OBSERVATION | Nominal v1.5 24h endpoint Dec 6 17:32:06 UTC; reconcile version segments, Radar/Guardian failures and memory/delivery evidence, not elapsed time alone |
| P0 | CLIENT-05 Lane A Sol bac0a6c | WORKER_DELIVERED | Neon independent QA; review historical migration fixture exclusion |
| P0 | CLIENT-05 Lane B Neon 5a28908 | WORKER_DELIVERED | Sol independent QA; review historical fixture failure, skip, token policy and callbacks |
| P0 | CLIENT-05 comparative selection | OWNER_DECISION_PENDING | Compare accepted candidates and actual mobile evidence; choose or explicitly reconcile disjoint changes, no automatic blend |
| P1 | Wave B 295eb29 | WORKER_DELIVERED | Sol delta QA of B1-F01 and B2-F01..F03, sealed blind report and no outcome access |
| P1 | SCI-EXIT-02 | BLIND_FEASIBILITY_DELIVERED / COMMON_COHORT_ZERO | Reassess causal target mechanism before any four-arm outcome trial; do not pool forced-entry diagnostics with faithful B2 |
| P1 | H2-A / H2-B | BLIND_FEASIBILITY_DELIVERED | Review cluster/fold coverage, frequency-aware admission; separate prospective grants if warranted |
| P1 | S02-V2 / Protocol V2 | CORRECTION_DELIVERED | Validate new comparator, window and risk rules; original S02 stays not enrolled |
| P1 | H3 Router/ScoreV2 | INSTALLED_DEFAULT_OFF | Separate bounded passive observation if authorized; no duplicate collection, no authority promotion |
| P1 | Data depth / certified OI | PARTIAL | Distinguish restored point-in-time projection from certified historical OI and vp7/vp14 warmup |
| P2 | H4 ranker / other ML | DEFERRED | Original S01 L2 prerequisite failed; new scientific protocol only if justified |
| Later | Trade activation | NOT_AUTHORIZED | Preserve disabled authority |

Current production fae80a2. Public main at 65f2a80 at inspection, docs sync only. M_global=20; no new trials in engineering or blind feasibility as reported; no automatic outcome grant. Keep R4.3 workload balance and opposite-family QA. Full private evidence by package ID; current source/permission checks required before execution.

## 14. Current four-lane task routing — 2026-12-06 11:30 UTC

Supersedes earlier routing; section 13 retains detailed dependency inventory.

| Lane | Responsibility | State | Next gate |
|---|---|---|---|
| Product | Existing Sol / Neon QA | CLIENT-05 premium native UI RUNNING (Codex) | Neon QA, token verifier, one authorized v1.5.2 release, mobile test |
| OPS-01 | Joint audit | OBSERVATION | After Dec 7 01:32 UTC+8, version-specific failure rate, RSS, genuine AI-to-card |
| Science | Neon leads / new Sol QA | Wave B 295eb29 delivered | Delta QA B1-F01 and B2-F01..F03, preserve B1-F02 grant contract; then H2-A and SCI-EXIT-02 |
| Expansion | Owner | DEFERRED / NOT_AUTHORIZED | Stable daily operation and credible net-positive candidate, then separate decision |

New Sol starts Wave B independent QA, not card implementation. Inspect original finding receipt, five-file remediation, ancestry, source and seal; reproduce targeted synthetic counterexamples, check signed B2 verdicts, causal matching, window/risk/PnL rules and blind feasibility accounting. No protected outcome read or new empirical enrollment. After QA jointly plan prospective H2-A empirical protocol and SCI-EXIT-02 causal target improvement with Neon. H2-B and S02-V2 remain separate secondary hypotheses. No duplicate dispatch.

## 15. Current execution queue — 2026-12-07 03:04 UTC

Supersedes current routing in Section 14. Use Section 29 of PROJECT_STATE for measured evidence and exact version windows. At the snapshot, T3 had no running, waiting, queued, starting or preparing top-level tasks.

| Priority | Lane / owner | State | Next action |
|---|---|---|---|
| P0 | OPS-01 — Sol + Neon joint audit | 24h window elapsed; partial direct audit recorded; qualification open | Reconcile version-segmented Radar/Guardian failures, Guardian SENT/NOT_SENT, Hermes RSS/cgroup peak and the missing verified AI-to-Card path. Close with a concise operational disposition and concrete fixes, not another generic soak report. |
| P0 | V6 product — existing Sol product conversation; Neon/AGY-A authorship | f514f074 delivered, READY_FOR_INDEPENDENT_CODEX_QA | Independently QA V6 and its speculative CLIENT-07 parent 85165913; verify exact diff, 522-case report, native wire budgets, callbacks, risk/incident states, mobile layouts and evidence modes. Then prepare one bounded v1.5.2 release and real Feishu/mobile acceptance. No merge or deployment in this queue entry. |
| P1 | Science QA — new Sol WEB | Wave B source fixes reported complete; blind-feasibility certification unresolved. FLOW_VOL_TREND_V1 L1 package delivered by Neon | First close the Wave B residual evidence/counter-provenance review with targeted checks. Then independently review FLOW commit b382d513, its two-file write set, 10 tests, L1 report and seal 57969995. |
| P1 | Scientific mainline — Neon lead / Sol QA | FLOW_VOL_TREND_V1 is the current L1_PASS candidate; no Stage 2A trial | Neon prepares a prospective Stage 2A preregistration with fixed entry/exit, 21d cap, 504h purge, no-flow matched control, costs/funding, fold/symbol/quarter coverage and dependence-aware MTM evaluation. Submit the protocol for Owner decision; no trial is currently authorized. |
| P1 | Research closeout — Neon lead / Sol cross-review | H2-A, N2, N3, SCI-EXIT-02 V2.1 and SCI-EXIT-04 are L2_FAIL; N2-HEDGED is hard-killed at zero trials | Record NO_STRATEGY_CHANGE, retain the negative evidence and stop these tested variants. Do not retune the same outcomes. Keep the 6h exit baseline and Frozen B2 unchanged. |
| P2 | Secondary / deferred | H2-B and S02-V2 remain separate secondary hypotheses; H4 deferred; TRADE-01 activation not authorized | Revisit only with a distinct mechanism and a decision-changing rationale after current P0/P1 work. |

### Assignment split

- Existing Sol product conversation: V6 integrated terminal QA and bounded release engineering.
- New Sol WEB conversation: Wave B residual certification, FLOW_VOL_TREND_V1 independent L1 QA, and scientific challenge/review with Neon.
- Neon WEB: accountable scientific lead; prepare the FLOW Stage 2A protocol and maintain clean closeout of failed candidates.
- Sol + Neon: OPS-01 version-aware operational audit.
- Owner: separate decision for any new empirical trial, release/deployment or future H4/TRADE activation.

Apply R4.3 balanced executor routing and R5 where heavy work is justified. Reuse accepted evidence and review the relevant delta. No auto-dispatch, duplicated full-suite runs or additional gates without a concrete reason.

## 16. Current incremental queue — 2026-12-07 07:49 UTC

Supersedes Section 15 only for changed rows. [Project state](PROJECT_STATE.md) Section 30 records the evidence.

| Priority | Task | Executor / responsible reviewer | Status and next action |
|---|---|---|---|
| P0 | `PKG-V15-V6-RUNTIME-CLOSURE-20261207` | AGY-A Neon High / existing Sol WEB | Delta `57ff2ef` ACCEPTED_OFFLINE; retain two P2 notes. Independent Neon review of CLIENT-07 parent and separate release authority remain necessary. |
| P0 | V6 scoped Feishu simulation | Existing Sol WEB / Neon product QA | Six simulated sends reported by existing Sol. Real click callback, same-ID PATCH, Android decision screen and temporary-ingress cleanup are not confirmed here. Reuse existing test rather than dispatching another. |
| P0 | OPS-01 | Sol + Neon | Observation elapsed; qualification open. Separate version windows, memory, Guardian capture and delivery; obtain a joined AI-to-Card trace. |
| P1 | `PKG-V15-FLOW-STAGE2A-READINESS-20261207` | Codex Sol High / Neon WEB | `dd19c1b` delivered, 20/20 Worker tests, 6/6 seal verified. Separate independent receipt not located in this pass; reconcile with the Trial #30 review. |
| P1 | `PKG-V15-FLOW-STAGE2A-TRIAL30-EMPIRICAL-20261207` | AGY-B Neon High / new Sol WEB | `92080ea` COMPLETED; Worker L2_FAIL / NO_STRATEGY_CHANGE, 28/28 pre-outcome tests and 6/6 sealed files. Independent disposition and ledger reconciliation pending, no rerun. |
| P1 | `PKG-V15-CROWDING-EXHAUSTION-PREP-20261207` | AGY-A Neon High / new Sol WEB | `64bfe11` COMPLETED offline preparation; independent QA pending. No outcome grant. |

Existing Sol owns product/UI; Neon leads research and new Sol owns independent science QA. Preserve prior Wave B residual certification and deferred H4/TRADE rows. No duplicate dispatch or new authority.

## 17. Current queue delta — 2026-12-07 evening

| Priority | Lane | Disposition and next valid step |
|---|---|---|
| P0 | V6 UI, existing Sol product / Neon independent QA | Visual remediation `5d9ad7c8` ACCEPTED_OFFLINE. Native candidate `dfca8afd` author-side PARTIAL; live acceptance blocked, allowance unused. Review delta and use a supported secure test setup; verify exact-candidate card send, callback, same-card PATCH, and device rendering separately. No production deployment. |
| P0 | OPS-01, joint | Qualification open. Keep version-aware counts and seek a joined native AI-to-card trace; do not treat deterministic delivery as AI success. |
| P1 | FLOW Trial #30, Neon science / new Sol QA | Independently ACCEPTED_OFFLINE / L2_FAIL / NO_STRATEGY_CHANGE. Close this tested variant; no repeat or control promotion. |
| P1 | Crowding Trial #31, Neon science / new Sol QA | Independently ACCEPTED_OFFLINE / L2_PASS. Next science proposal is prospective Stage 2B shadow with the frozen candidate; not production promotion or current execution authority. |
| P1 | Wave B residual certification | Keep open separately until blind-evidence/counter provenance is independently certified. |

## 18. S1/S2 remediation queue — 2026-12-08 (UTC+08)

Supersedes Section 17's open Wave B row and advances the Crowding/Trial #32 research queue per `PROJECT_STATE` Section 32 and `QA-RECEIPT-SOL-WEB-V15-S1-S2-20261208`.

| Priority | Task / Package | Accountable Controller / QA | Current Disposition | Next Valid Action |
|---|---|---|---|---|
| **P0** | **S1-R2** Stage 2B Capture Remediation (`S1-F01..F04` on `f0478e06`) | Neon WEB / Sol WEB (or opposite-family per R4.3) | `HOLD_FOR_REMEDIATION` (contracts + risk engine `ACCEPTED_OFFLINE`; Stage 2B activation `HOLD`) | Consolidate `S1-F01` (foreign SQLite guard), `S1-F02` (causal score vs post-decision telemetry & bid validation), `S1-F03` (full Trial #31 execution lifecycle parity), and `S1-F04` (immutable atomic shadow writes) into one bounded offline delta package, then targeted cross-family QA before any Stage 2B shadow opt-in. |
| **P1** | **S2-R2** Trial #32 Runner Readiness & S02-ATR-Floor Prep (`S2-F01..F03` on `29dd9bba`) | Neon WEB / Sol WEB (or opposite-family per R4.3) | `HOLD_FOR_REMEDIATION` (`PARTIAL_ACCEPTANCE`; Wave B `CLOSED_WITH_HISTORICAL_LIMITATIONS`) | Consolidate `S2-F01` (align `build_daily_mtm_series` close-phase/time-exit/midnight MTM conservation + exact-midnight regressions), `S2-F02` (SQL query-provenance instrumentation), `S2-F03` (native Sharpe seal/Trial ID/ledger binding), plus outcome-blind `S02-V2-ATR-FLOOR` simulator prep as independent alternative to provisional `VOL_COMP_FLOW_RELEASE_V1` (`0` trials, `M_global=31` unchanged). |
| **P1** | **Post-QA Integration & Stage 2B Shadow Soak** (`S3-A`) | Neon WEB + Sol WEB | `BLOCKED_ON_S1R2_QA_AND_OWNER_GRANT` | Merge accepted S1/S2 scopes only after targeted delta QA passes; then request separate Owner authorization for 30–60d `SHADOW_ONLY` prospective observation of frozen `CROWDING_EXHAUSTION_SWING_REV_V1` (`f758480b`). |
| **P1** | **Trial #32 Single-Shot Empirical Stage 2A** (`S3-B`) | Neon WEB / Sol WEB | `NOT_AUTHORIZED / BLOCKED_ON_S2R2` | After S2-R2 QA, select between `VOL_COMP_FLOW_RELEASE_V1` (provisional) and `S02-V2-ATR-FLOOR` (independent alternative; no outcome tuning), then request separate single-use Owner grant (`M_global: 31 -> 32`). |
| **P0** | Product / V6 & OPS-01 | Existing Sol product lane / Joint OPS | `INDEPENDENT_PRODUCT_LANE` | V6 visual `5d9ad7c8` `ACCEPTED_OFFLINE`; native `dfca8afd` `PARTIAL`. Live Feishu/release and OPS-01 AI-to-Card trace remain tracked in the product lane. |
| **P2** | Stage 3 Promotion (`HOLDOUT`, `H4`, Registry, `TRADE-01` activation) | Owner decision | `DEFERRED / LOCKED` | Revisit only after Stage 2B observed-execution qualification with separate explicit Owner authorization. |

Closed: Trial #30 (`FLOW_VOL_TREND_V1`, `L2_FAIL / NO_STRATEGY_CHANGE`), Trial #31 (`CROWDING_EXHAUSTION_SWING_REV_V1`, `L2_PASS`), and Wave B residual audit (`CLOSED_WITH_HISTORICAL_LIMITATIONS`). R4.3 note: S1 (`AGY-A`) and S2 (`AGY-B`) used a conversation-local Owner routing override; prioritize `Codex` for upcoming eligible remediation/engineering lanes where suitable. No automatic dispatch or trial enrollment.

The rank order within science and the product/science role split are preserved. See [Project state](PROJECT_STATE.md) for exact evidence boundaries.

## 19. Morning gate updates — 2026-12-08 (UTC+08)

These rows supersede the corresponding rows in Section 18. Other priorities and Owner gates are unchanged.

| Lane | Current disposition | Next valid action |
|---|---|---|
| P0 V6 R4 / Sol product | `1155d667`: live-send evidence 6/6 ACK; Owner phone visual pending; callback and PATCH not run | Review the current batch on phone; preserve separate evidence for authenticated callback and application-initiated update of the original card before any click. No release inferred. |
| P0 OPS-01 / joint audit | Observation elapsed; operational qualification open | Obtain a joined authorized Hermes run, accepted verifier result and provider ACK for the original message; keep version and Guardian denominators distinct. |
| P0 S1-R2 / Stage 2B | `01d2cd2b` Worker delivered; exact-head independent QA pending | Route the Codex Sol delta to verified opposite-family QA (Neon); Stage 2B remains default-off and needs separate Owner authorization. |
| P1 S2-R2 / Trial #32 readiness | `d4b4dfaf` Worker delivered; exact-head independent QA and executed family unverified | Confirm exact-run provider family, then use a reviewer from the opposite family; handoff names Sol WEB. No empirical Trial #32 without a separate single-use Owner grant. |
| CLIENT06C / CLIENT07 | `ac501e4c` independently accepted offline; `85165913` Worker delivered | Retain CLIENT06C offline closure and review the separate CLIENT07 head; its mock update does not satisfy the native gate. |
