> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

# QUANT v1.0 — WEB Controller Handoff

Date: 2026-12-01 UTC
Status: M2_M3_F2B_CLOSEOUTS_COMPLETE / PERSONAL_MVP_PLANNING_ACCEPTED / WAVE_1_SPEC_QA_PENDING / G03_RELIABILITY_FOLLOWUP_OPEN / GATE_B_C_LOCKED / NO_AUTO_DISPATCH

This is the current Controller queue. The [Active Checkpoint](V100_ACTIVE_CHECKPOINT_AND_CLOSEOUT_ROADMAP_20261201.md) remains the single project-status authority. This handoff assigns review ownership; it does not authorize execution.

## 1. Controller model

- ChatGPT GPT-6.2 Sol WEB and Gemini 4 Neon WEB are coequal combined 1-A + Controller 0-C peers.
- One accountable Controller is named per task; the opposite WEB family is the independent reviewer where required.
- Owner controls priorities, task-specific authorization and material permission changes.
- Workers are not Controllers and cannot self-accept, delegate, dispatch follow-on tasks or expand scope.
- Record `WORKER_DELIVERED`, `INDEPENDENT_QA_ACCEPTED`, `CONTROLLER_ACCEPTED` and `OWNER_AUTHORIZED` as separate states for each task and scope.
- Default mode: READ_ONLY_AUDIT_AND_PLANNING / NO_AUTO_DISPATCH.

## 2. Immediate queue

| Priority | Task | Accountable Controller | Independent reviewer | Current state | Next valid action |
|---|---|---|---|---|---|
| P1 | G-03 Gateway operational reliability | Owner authorization required; Controller to be named | Opposite WEB family | Three non-blocking warnings recorded in M3 QA/closeout | Separate bounded review/remediation task only after exact Owner authorization; no systemd/config edits now |
| P1 | Wave 1 Lean Gate B specification | Per Wave 1 task assignment | Per Wave 1 task assignment | Owner approved the planning baseline. Wave 1 specification QA is pending. | Review `LB-01`–`LB-07` against `LB-F01`–`LB-F05` within the assigned Wave 1 scopes |
| P1 | Lean Gate B field acceptance | Owner decision first | Opposite WEB family | `UNAUTHORIZED` / `NOT_RUN`. M3 Option A closed as ready for preparation. | Complete Wave 1 specification QA, then obtain a separate explicit Owner execution grant |
| P2 | Gate C recurrence/stability | Owner decision first | Opposite WEB family | All 12 scenarios deferred to optional Phase 2. `UNAUTHORIZED` / `NOT_RUN`. | Separate Owner decision and execution grant after applicable Gate B acceptance |

M2 A2-I TXN-LITE, M3 Option A startup and F2-B single-use evidence reconciliation are Controller-closed within their exact scopes. This handoff does not authorize follow-on execution.

The Owner approved `ARCH-DECISION-NEON-PERSONAL-MVP-CUT-20261201` for planning at `2026-12-01T04:39:42Z`. `QA-RECEIPT-SOL-PERSONAL-MVP-CUT-20261201` accepted it with `ACCEPTED_WITH_BOUNDED_SPEC_CORRECTIONS` (`LB-F01`–`LB-F05`). The [checkpoint](V100_ACTIVE_CHECKPOINT_AND_CLOSEOUT_ROADMAP_20261201.md#5-personal-mvp-scope-and-lean-gate-b-planning-baseline) records the seven-scenario baseline and the module cut. `LB-F01` requires zero RC3 code edits or physical removal, including preservation of `quant_research` and `run_analysis.py`.

## 3. Closed or bounded Wave H lanes

| Lane | Current disposition | Scope boundary |
|---|---|---|
| G1-C / G3 / RC3 | Offline accepted; RC3 release manifest pinned | Release acceptance is not production runtime proof |
| A2-R-LITE P1B-R4 + Phase 2 | Neon QA and Sol Controller closeout accepted: CONTROLLER_ACCEPTED_A2R_LITE_ISOLATED_SMOKE_TEST_ONLY | Isolated temporary-profile plugin registration only |
| A03-P1R | ACCEPTED_SAFE_BLOCKED_STATIC_CLOSURE_ONLY | No real startup |
| A04-R1 | ACCEPTED_OFFLINE_SYNTHETIC_ONLY | No actual Hermes proof |
| B02-R1 | Offline protocol materialization accepted | No external execution grant or Holdout access |
| B03-ISSUE | Issuance/binding accepted within its exact scope | Does not independently authorize F2-B execution |
| C01-R1 | Historical offline specification accepted | All 22 scenarios remain unexecuted. Lean Gate B supersedes this plan for the MVP. |
| DOC-06 / DOC-06-R1 / DOC-07 | Closed within documentation scopes | No runtime or operational acceptance |
| M2 A2-I TXN-LITE | CLOSED: Sol QA + CTRL-CLOSEOUT-NEON-M2-20261201-REAFFIRMED | RC3 installed-stopped only; no M2 runtime inference |
| M3 Option A startup | CLOSED: Sol QA + CTRL-CLOSEOUT-NEON-M3-20261201 | Ready for Gate B preparation only; in-process runtime remains unverified |

## 4. F2-B authority reconciliation

The F2-B execution receipt records one `DEV_ONLY` invocation and a `COMPLETED` ledger claim. Sol accepted the sealed evidence only. Neon’s `CTRL-CLOSEOUT-NEON-F2B-20261201` (`2026-12-01T03:30:00Z`) records the Owner’s explicit confirmation of `OWNER-AUTH-F2B-SINGLE-USE-20261130T093922Z` at `2026-12-01T03:29:55Z`. `B03-ISSUE` remained binding-only.

Final disposition: CLOSED as archived negative/underpowered pre-outcome blind-count evidence. Scientific interpretation remains BLIND_INSUFFICIENT_POWER / INCONCLUSIVE. M_global=19, DSR increment=0, no candidate promoted, Holdout locked. Additional F2-B invocation is prohibited.

## 5. M2 closeout facts

- Owner authorization: OWNER-M2-LIVE-DEPLOY-20261130-R3.
- Execution: 2026-11-30T23:11:43Z–23:11:54Z, exit 0.
- Sol QA: QA-RECEIPT-SOL-M2-A2I-TXN-LITE-EXECUTION-20261201.
- Result: ACCEPTED_M2_RC3_INSTALLED_STOPPED_NOT_RUNTIME_PROVEN.
- Execution seal: `a05066761d3dbcf8d4b7e6addb416d9b1ad45e62300d9566ec875835fac8f408` (9/9 OK).
- RC3 active inode: 1046296; RC2 preserved inode: 1402437.
- Gateway was inactive/dead at the M2 QA timestamp 02:22:49Z. The later 02:39:02Z start is reconciled by Neon’s M3 Controller closeout and recorded Owner authorization/ratification; Sol’s independent Option A QA observed the same MainPID=[private runtime identifier] and InvocationID at 03:24:18Z–03:24:23Z. In-process RC3 runtime remains unverified. See V100_UNEXPECTED_GATEWAY_STARTUP_DRIFT_20261201.md for historical chronology and closure addendum.
- Apply changed five managed files; rollback NOT_ATTEMPTED.
- M2 Controller closeout: `CTRL-CLOSEOUT-NEON-M2-20261201` (`2026-12-01T02:33:57Z`), reaffirmed by `CTRL-CLOSEOUT-NEON-M2-20261201-REAFFIRMED` (`2026-12-01T03:18:00Z`). Scope is installed-stopped deployment only. M3 used a separate Owner grant.

## 6. M3 Option A closeout

- Owner authorization `OWNER-AUTH-M3-PROD-START-20261201T023727Z` was ratified on `2026-12-01T03:29:55Z`.
- Sol issued `QA-RECEIPT-SOL-M3-PROD-START-20261201` with `ACCEPTED_M3_RC3_STARTED_OPTION_A_READY_FOR_GATE_B_PREP`.
- Neon issued `CTRL-CLOSEOUT-NEON-M3-20261201` at `2026-12-01T03:30:00Z`, closing `G-01` and `G-02`. `OBS-02` is closed at mode `0700`.
- Disposition: CONTROLLER_ACCEPTED_M3_RC3_STARTED_OPTION_A_READY_FOR_GATE_B_PREP.
- In-process RC3 runtime remains RUNTIME_UNVERIFIED; no live 39-GET scan was performed.
- `G-04` remains binding. Gate B/C, live market/Feishu, unit edits, private account, TRADE, S9, Proactive AI and research/Holdout remain unauthorized.
- `G-03` remains open for separate Owner-authorized hardening of `TimeoutStopSec=90s` versus the 210s drain requirement, `session_reset.mode=both` and the environment-level allowlist warning. The [Wave H reconciliation](V100_WAVEH_EXECUTION_RECONCILIATION_20261201.md) records the sealed findings.

## 7. Resource and routing

Follow current R4.2 model/executor routing and R5 resource continuity policy:
- Medium for bounded deterministic documentation and reconciliation.
- High when material architecture, security or quantitative methodology warrants it.
- R5 Light for docs/static inspection; R5 Ordinary/Critical only when the task contract and Owner authorization require it.
- Existing exclusive heavy lock must not be recreated or replaced. Do not overlap heavy work.
- No quota or execution-model identity assumptions; distinguish requested from verified executed model/effort.

## 8. Global boundaries

PUBLIC_MARKET bounded; PRIVATE_USER_DATA locked; TRADE disabled; S9 default-off; Proactive AI disabled; HOLDOUT_LOCKED. M3 Option A is accepted within its bounded scope; in-process runtime remains unverified. No additional service start/stop/restart, live market/model/Feishu call, private account read, DEV/Holdout access, research rerun, timer activation, Gate B/C execution, trade, commit or push without exact applicable Owner authorization.

No automatic dispatch. No additional worker is implied by this queue.
