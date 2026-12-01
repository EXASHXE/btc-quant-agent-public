> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

# QUANT v1.0 — Active Checkpoint and Closeout Roadmap

Date: 2026-12-01 UTC
Status: M2_M3_F2B_CONTROLLER_CLOSEOUTS_COMPLETE / M3_OPTION_A_BOUNDED_ACCEPTED / IN_PROCESS_RUNTIME_UNVERIFIED / PERSONAL_MVP_PLANNING_ACCEPTED / GATE_B_C_LOCKED / G03_OPEN

This is the current project-status authority. It supersedes the 2026-11-30 checkpoint for current status only; historical receipts and immutable evidence remain unchanged. This document is not an execution grant.

Use the [WEB Controller Handoff](V100_WEB_CONTROLLER_HANDOFF_20261201.md) for accountability and the immediate queue, the [Project Module Catalog and Goal Audit](V100_PROJECT_MODULE_CATALOG_AND_GOAL_AUDIT_20261201.md) for implementation coverage, and the [Unexpected Gateway Startup Drift record](V100_UNEXPECTED_GATEWAY_STARTUP_DRIFT_20261201.md) for the historical observation and closure addendum.

## 1. Product and permission baseline

- Product objective: personal, local, noncommercial quantitative decision support, not autonomous trading.
- Current client target: Feishu bot, deterministic cards and human-origin interactions. PWA/native app work remains deferred.
- PUBLIC_MARKET: bounded approved public-market scope.
- PRIVATE_USER_DATA: locked / not enabled. Account overlay contracts and synthetic fixtures do not constitute a live private API integration.
- TRADE: disabled. No trade key, order route, order client or automated execution authority.
- S9 multi-strategy activation: default-off.
- Proactive AI / Card B automation: disabled pending F01–F06 closure and separate authorization.
- HOLDOUT: locked.
- Research baseline: M_global=19; DSR increment=0; no strategy promotion or profitability claim.
- Symbols: BTCUSDT, ETHUSDT, SOLUSDT.
- Intended timeframe stack: 1D background, 4H regime, 1H setup, 15m trigger, 5m/quote actionability.
- Frozen B2 remains unchanged and is the only preserved baseline decision engine.

## 2. Current accepted state

| Lane | Evidence / source | Current disposition | Explicit limitation |
|---|---|---|---|
| G1-C / G3 / RC3 | RC3 commit c6d0ea8b79ba14b13a182a03164a2505e0239e27; manifest 2ea3f781d09448cfa72875ce087fbd569055491ca8ca2aa823d6ce33416db638; 909 unique retained passes; four wheels | Offline release accepted; now installed by M2 | Does not prove production service runtime |
| A2-R-LITE P1B-R4 / Phase 2 | Phase 2 seal de1827aba48b982ae9ac134bf1066369af5a1c8516c315dd25a8b39195e8ccf9 (5/5) | Neon QA and Sol Controller closeout accepted as isolated plugin-load/register smoke test only | Not production service startup, runtime proof, Feishu delivery or external-provider proof |
| F2-B single-use blind audit | Execution report c2bc9c4e7b29d31296ce97b8ddad92614f525da70d6a759fc1e489790a9ec9e6; Sol QA plus CTRL-CLOSEOUT-NEON-F2B-20261201 | CLOSED: one DEV-only blind-count evidence event; Controller accepted archived negative/underpowered result | BLIND_INSUFFICIENT_POWER / INCONCLUSIVE; no rerun, Holdout access, DSR increment or promotion |
| A03-P1R | wave-h/20261130/a03-p1r-dependency-closure | Accepted safe blocked static closure only | No real service start or runtime proof |
| A04-R1 | wave-h/20261130/a04-r1-p2g-gv-synthetic | Accepted offline synthetic validation | Not actual Hermes or production proof |
| B02-R1 | wave-h/20261130/b02-r1-protocol-materialization | Offline protocol materialization accepted | Not external execution authority or DEV/Holdout permission |
| B03-ISSUE | wave-h/20261130/b03-issue | External approval artifact issuance/binding accepted within its own scope | Its receipt explicitly says F2-B real DEV count was not authorized by B03-ISSUE itself |
| C01-R1 | wave-h/20261130/c01-r1-gatebc-spec-correction | Historical offline specification accepted (10 Gate B and 12 Gate C scenarios) | All 22 remain unexecuted. Lean Gate B is the current planning baseline. |
| Personal MVP cut | ARCH-DECISION-NEON-PERSONAL-MVP-CUT-20261201 and QA-RECEIPT-SOL-PERSONAL-MVP-CUT-20261201 | Owner-approved planning, independently accepted with bounded specification corrections | Wave 1 specification QA and a separate Owner execution grant are pending |
| DOC-06 / DOC-06-R1 / DOC-07 | Wave H documentation receipts | Accepted in their bounded documentation scopes | No product/runtime acceptance; older status text is historical where superseded by later evidence |
| M2 A2-I TXN-LITE | wave-h/20261130/a2i-txn-lite-execution; CTRL-CLOSEOUT-NEON-M2-20261201-REAFFIRMED | CLOSED: RC3 installed-stopped; Sol QA and Neon Controller closeout complete | Does not prove M3 runtime or authorize Gate B/C |
| M3 Option A startup | wave-h/20261201/m3-prod-start-execution; Sol QA receipt and CTRL-CLOSEOUT-NEON-M3-20261201 | CLOSED: CONTROLLER_ACCEPTED_M3_RC3_STARTED_OPTION_A_READY_FOR_GATE_B_PREP | In-process RC3 runtime remains RUNTIME_UNVERIFIED; Gate B/C and live calls not authorized |

### RC3 immutable release identity

- RC3 source commit: c6d0ea8b79ba14b13a182a03164a2505e0239e27.
- RC3 release manifest SHA-256: 2ea3f781d09448cfa72875ce087fbd569055491ca8ca2aa823d6ce33416db638.
- RC2 rollback manifest SHA-256: 5a8cf812fb87b2fd1496c0ee7cf1b84f80f43023705ace9cdc9004df942a33f9.
- M2 transaction SHA-256: 10765c67f0b6f48ad67392e48522203f6d8102339dbe612e54e70fdf37df0523.
- Current active RC3 venv inode: device 2096, inode 1046296, mode 0700, root:root.
- Preserved RC2 candidate inode: device 2096, inode 1402437, mode 0755, root:root.

The release bundle at <PRIVATE_LOCAL_PATH> is the RC3 artifact authority. The separate <PRIVATE_LOCAL_PATH> checkout is at 2a404719a9875acba2706b2cd9f292343ff263b0 (v1.0-rc1 lineage) and must not be casually represented as the RC3 source commit.

## 3. M2 actual execution and independent QA

Owner authorization: OWNER-M2-LIVE-DEPLOY-20261130-R3.

Execution window (UTC):
- Preissue: 2026-11-30T23:11:13Z.
- Runner start: 2026-11-30T23:11:43Z.
- Runner finish: 2026-11-30T23:11:54Z.
- Runner exit: 0; runtime 10.91 seconds.

Execution terminal status: RC3_INSTALLED_STOPPED_NOT_RUNTIME_PROVEN / VERIFIED_STOPPED.

Independent Sol QA receipt:
QA-RECEIPT-SOL-M2-A2I-TXN-LITE-EXECUTION-20261201

QA disposition: ACCEPTED_M2_RC3_INSTALLED_STOPPED_NOT_RUNTIME_PROVEN.

Verified bundles:
- Frozen executable: 4/4; SHA256SUMS digest 51f793b0de2f88fcc9c8c7a8dbadfda193f061c2eb922d22aa9c5c9c61c3c6af.
- Helper R2: 2/2; SHA256SUMS digest dda244c381b9750df432d9594ba9e66929d9f7306eab45acfd4f179346da4362.
- Live preissue: 3/3; SHA256SUMS digest 9f024839c4ed3606c15f7fa6532fc746dc699143d3eb2924ca853c0d97d6f55c.
- Execution evidence: 9/9; SHA256SUMS digest a05066761d3dbcf8d4b7e6addb416d9b1ad45e62300d9566ec875835fac8f408.

The Apply changed exactly five managed files. All five installed file hashes match the final verification. RC2 is preserved. Rollback selector was NOT_ATTEMPTED; no rollback occurred.

M2 QA directly observed hermes-gateway.service inactive/dead with MainPID=0 at 2026-12-01T02:22:49Z. The service later started at 02:39:02Z with MainPID=[private runtime identifier] and InvocationID=[private runtime identifier]. Neon’s M3 Controller Closeout records Owner authorization OWNER-AUTH-M3-PROD-START-20261201T023727Z and subsequent Owner ratification; Sol independently accepted the bounded Option A startup evidence at 03:24:18Z–03:24:23Z. The start-origin P0 is therefore reconciled by the supplied Controller closeout. M3 remains bounded: in-process RC3 runtime is RUNTIME_UNVERIFIED, and Gate B/C remain unauthorized. See [Unexpected Gateway Startup Drift](V100_UNEXPECTED_GATEWAY_STARTUP_DRIFT_20261201.md) for the historical incident and closure addendum. RC3 inode remains 1046296; RC2 preserved inode remains 1402437.

R5 Critical telemetry: 11 samples; minimum MemAvailable 2,006,536 KiB; minimum SwapFree 1,069,752 KiB; OOM kill 0; PSI some/full avg10 0; maximum process-group RSS 226,904 KiB. The 900/600/300-second grant, execution-reserve and reversal-coverage constraints were met.

Neon issued `CTRL-CLOSEOUT-NEON-M2-20261201` at `2026-12-01T02:33:57Z` and reaffirmed it as `CTRL-CLOSEOUT-NEON-M2-20261201-REAFFIRMED` at `2026-12-01T03:18:00Z`. M2 closes only the installed-stopped deployment. M3 has its own Owner grant, QA and Controller closeout. The [Wave H execution reconciliation](V100_WAVEH_EXECUTION_RECONCILIATION_20261201.md) records the full receipt chain and seals.

## 4. Wave H execution reconciliation

### A2-R-LITE Phase 2

Owner authorization reference: OWNER-AUTH-A2R-LITE-PHASE2-20261130T114923Z.
Executor reported in the accepted handoff: Codex / GPT-6.2 Sol High.
Resource class: R5 Ordinary; one invocation under the existing exclusive heavy lock.

Receipts:
- Neon QA: QA-RECEIPT-NEON-A2R-LITE-PHASE2-20261130.
- Sol Controller closeout: CTRL-CLOSEOUT-SOL-A2R-LITE-20261130.
- Disposition: CONTROLLER_ACCEPTED_A2R_LITE_ISOLATED_SMOKE_TEST_ONLY.

The isolated temporary profile reached one F03_POST_PUBLICATION observation. RC3 quant-s5 was enabled with five tools and two hooks. The supplemental enabled-plugin verification confirmed the expected pinned runtime inventory, no missing or unexpected enabled plugins, and no adapter activation. No messaging platform was enabled.

The 60-second RuntimeMaxSec timeout produced systemd-run exit 1 and teardown verified. This was accepted as the intended bounded smoke-test termination, not as a production Gateway success. All temporary unit, cgroup and scratch paths were absent after teardown.

### F2-B single-use blind audit

Recorded invocation: one CLI call, zero retries, exit 0, 2026-11-30T09:47:20Z–09:48:19Z. Store mode DEV_ONLY. The report says zero forward outcome prices read, zero forward outcomes materialized and counts_toward_dsr=0.

Sol QA receipt: QA-RECEIPT-SOL-F2B-SINGLE-USE-BLIND-AUDIT-20261130.
Disposition: ACCEPTED_SINGLE_USE_DEV_BLIND_COUNT_EVIDENCE_ONLY.
Scientific interpretation: BLIND_INSUFFICIENT_POWER / INCONCLUSIVE.

The Owner explicitly confirmed `OWNER-AUTH-F2B-SINGLE-USE-20261130T093922Z` at `2026-12-01T03:29:55Z`. Neon issued `CTRL-CLOSEOUT-NEON-F2B-20261201` at `2026-12-01T03:30:00Z`, closing only the single-use DEV evidence event. `B03-ISSUE` remained binding-only. The scientific result is `BLIND_INSUFFICIENT_POWER / INCONCLUSIVE`, with `M_global=19`, `DSR increment=0`, `HOLDOUT_LOCKED` and `NO_CANDIDATE_PROMOTED`. The single-use grant is exhausted.

## 5. Personal MVP scope and Lean Gate B planning baseline

The Owner approved `ARCH-DECISION-NEON-PERSONAL-MVP-CUT-20261201` for planning at `2026-12-01T04:39:42Z`. Sol issued `QA-RECEIPT-SOL-PERSONAL-MVP-CUT-20261201` with `ACCEPTED_WITH_BOUNDED_SPEC_CORRECTIONS` (`LB-F01`–`LB-F05`).

| Planning disposition | Components |
|---|---|
| KEEP | `quant_transport`, `quant_core` (frozen B2 and Radar V2), `quant_agent_bridge` (Card A, query, feedback, manual journal and split-role passthroughs), native Hermes `quant-s5` plugin (`QUANT_S5_RUNTIME_PROBE` unarmed), manual `s6-radar` CLI |
| FREEZE off the MVP path | `S9`, Layer 2, Proactive AI/Card B, `quant_research`, background `quant-s6-radar` timers |
| RETIRE in the operational plan / RC4+ | `P2-H` custom harness, unbuilt A2-R ctypes correlator, `quant-s5-analysis.*` timer/stub |

`LB-F01` requires zero RC3 code edits and zero physical removal of manifest-verified files, including `quant_research` and `run_analysis.py`. The [module catalog](V100_PROJECT_MODULE_CATALOG_AND_GOAL_AUDIT_20261201.md) retains the complete RC3 inventory.

The 22-scenario `C01-R1` suite is superseded for MVP planning by seven Lean Gate B scenarios (`LB-01`–`LB-07`). All 12 Gate C scenarios are deferred to optional Phase 2. Gate B/C execution remains `UNAUTHORIZED` pending Wave 1 specification QA and a separate explicit Owner execution grant for the applicable gate.

Record `WORKER_DELIVERED`, `INDEPENDENT_QA_ACCEPTED`, `CONTROLLER_ACCEPTED` and `OWNER_AUTHORIZED` separately for each task and scope. The Owner decision and Sol receipt above cover the planning baseline. The [Controller handoff](V100_WEB_CONTROLLER_HANDOFF_20261201.md) tracks the Wave 1 specification QA and the separate execution decision.

## 6. Current gate register

| Gate | State | Required next decision |
|---|---|---|
| M2 installation | CLOSED: Sol QA + Neon Controller closeout | Installed-stopped only; no runtime claim |
| M3 Option A startup | CLOSED: Sol QA + Neon Controller closeout | Ready for Gate B preparation only; in-process runtime unverified |
| Lean Gate B field acceptance | UNAUTHORIZED / NOT RUN | Wave 1 specification QA for `LB-01`–`LB-07`, then a separate explicit Owner execution grant |
| Gate C recurrence | DEFERRED TO OPTIONAL PHASE 2 / UNAUTHORIZED / NOT RUN | Separate Owner execution grant after applicable Gate B acceptance and an Owner decision to pursue Phase 2 |
| PRIVATE_USER_DATA | LOCKED | Separate future read-only scope and Owner decision |
| TRADE | DISABLED | No current activation plan |
| S9 | DEFAULT_OFF | No activation authorized |
| Proactive AI | DISABLED | F01–F06 closure plus separate authorization |
| Holdout | LOCKED | No access |

Neon issued `CTRL-CLOSEOUT-NEON-M3-20261201` at `2026-12-01T03:30:00Z`, closing `G-01` and `G-02` and upholding `G-04`. M3 Option A deferred `<HOST_CONFIG_PATH>` and the original `B01` proof-tier alignment to Gate B preparation. The 39-GET scan was never run live. `PREFLIGHT_RADAR` remained `READ_ONLY_OFFLINE_PREFLIGHT / STAGE4A_DRY`.

## 7. Current next actions

1. M2, M3 and F2-B Controller closeouts are complete; preserve their receipts and immutable execution evidence.
2. P1 reliability follow-up: G-03 remains open — TimeoutStopSec=90s versus 210s configured drain requirement; session_reset.mode=both no longer applied; no environment-level user allowlist configured. Any remediation requires a separate exact Owner-authorized task. No unit/config edit is authorized here.
3. Submit the Wave 1 Lean Gate B specification for independent QA against `LB-F01`–`LB-F05`. A separate Owner grant is required before executing any scenario, including live Binance or Feishu actions.
4. Keep Gate C in optional Phase 2 and preserve the current PRIVATE_USER_DATA, TRADE, S9, Proactive AI and Holdout boundaries.

No auto-dispatch. No additional service start/stop/restart, scheduler activation, code change, live market/model/Feishu call, private-account access, research rerun, Holdout access, S9 activation, trade, Git commit or GitHub push is authorized by this checkpoint.

## 8. Controller closeout archive and provenance

Archived under <PRIVATE_LOCAL_PATH>
- CTRL-CLOSEOUT-NEON-M2-20261201-REAFFIRMED — closes M2 Controller scope only.
- QA-RECEIPT-SOL-M3-PROD-START-20261201 — Sol independent M3 Option A QA receipt.
- CTRL-CLOSEOUT-NEON-M3-20261201 — closes M3 Option A bounded startup scope.
- CTRL-CLOSEOUT-NEON-F2B-20261201 — closes the single-use DEV-only blind-count evidence scope.

Archive SHA256SUMS: 9fe01b9613437cb74d08bbd5ccab85d786f0ebd1c9381327d3044107583b61ec.

Provenance remains separated: Neon Controller receipts are SUPPLIED_CONTROLLER_RECEIPT; the M3 Sol QA receipt is an issued QA artifact archived without rewriting its issuance-time caveats. Owner authorization confirmations for M3 and F2-B are recorded in Neon’s closeout statements; raw originating WEB messages are not part of the sealed host evidence bundle.
