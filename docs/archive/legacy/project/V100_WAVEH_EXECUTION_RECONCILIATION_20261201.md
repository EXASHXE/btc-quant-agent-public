> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

# QUANT v1.0 — Wave H Execution Reconciliation

Date: 2026-12-01 UTC
Purpose: Reconcile actual Wave H execution evidence against earlier preparation-only checkpoint statements.
Mode: READ_ONLY_EVIDENCE_RECONCILIATION

This document does not modify immutable evidence, create new execution authority or authorize follow-on work.

## 1. A2-R-LITE Phase 2 — isolated Hermes smoke test

Owner authorization reference: OWNER-AUTH-A2R-LITE-PHASE2-20261130T114923Z.
Executor in accepted handoff: Codex / GPT-6.2 Sol High.
Resource: R5 Ordinary, one invocation, existing exclusive heavy lock.

Evidence:
 <PRIVATE_LOCAL_PATH>

SHA256SUMS digest:
 de1827aba48b982ae9ac134bf1066369af5a1c8516c315dd25a8b39195e8ccf9

Seal: 5/5 OK.

Receipts:
- Neon: QA-RECEIPT-NEON-A2R-LITE-PHASE2-20261130.
- Sol Controller closeout: CTRL-CLOSEOUT-SOL-A2R-LITE-20261130.
- Final scoped disposition: CONTROLLER_ACCEPTED_A2R_LITE_ISOLATED_SMOKE_TEST_ONLY.

Directly inspected evidence:
- One F03_POST_PUBLICATION record.
- quant-s5 version 1.0.0rc3 enabled.
- Five tools: quant_query, quant_feedback, quant_market_context, quant_account_overlay, quant_manual_journal.
- Two hooks: pre_gateway_dispatch, pre_tool_call.
- Supplemental enabled-plugin verification checked 62 pinned manifests, no missing expected entries, no unexpected enabled entries and no adapter activation.
- No messaging platform was enabled.
- systemd-run manager result: timeout; runner exit 1 after RuntimeMaxSec=60s; teardown verified.
- Unit, cgroup and temporary runtime paths absent after teardown.

Disposition: accepted as isolated plugin load/register smoke test only. The bounded timeout was the intended termination condition. This is not production Hermes service startup, production runtime proof, live Feishu delivery, provider-call proof, cache proof or Gate B acceptance.

## 2. F2-B — single-use DEV blind-count event

Execution evidence:
 <PRIVATE_LOCAL_PATH>

Bundle seal (`<PRIVATE_LOCAL_PATH>`):
 `2abebfbfd8e172191fc0580c32e13fa6214151ba8312390bca1d545d1d0eff6d` (5/5 OK).

Execution receipt SHA-256:
 49d82b5c83e281ca18c9e757278b88a58c44d803e5a1ead5fc1e60a02dcfeeb0

Blind audit report SHA-256:
 c2bc9c4e7b29d31296ce97b8ddad92614f525da70d6a759fc1e489790a9ec9e6

Execution facts:
- One CLI invocation; zero retries; exit code 0.
- Start 2026-11-30T09:47:20Z; finish 2026-11-30T09:48:19Z.
- Store mode DEV_ONLY.
- Ledger claim state `COMPLETED` with `report_hash=4932bdcedf12fd739d6751ed1bfeeb7652529bc9d1a0c0d960e5e93bf57bf905`.
- The report records zero forward outcome prices read, zero forward outcomes materialized and counts_toward_dsr=0.
- No Holdout access is recorded.

Sol independent QA:
- Receipt ID: QA-RECEIPT-SOL-F2B-SINGLE-USE-BLIND-AUDIT-20261130.
- Embedded in CONSOLIDATED-RECEIPT-SOL-WAVEH-DOC07-A2R-P1-F2B-20261130.md.
- Review completion: 2026-11-30T10:05:18Z.
- Disposition: ACCEPTED_SINGLE_USE_DEV_BLIND_COUNT_EVIDENCE_ONLY.
- Scientific interpretation: BLIND_INSUFFICIENT_POWER / INCONCLUSIVE.
- Not accepted: strategy efficacy, profitability, empirical power, Holdout, extra trials, strategy promotion or S9 activation.

Authority reconciliation:
- EXECUTION_RECEIPT.json contains owner_authorization_reference OWNER-AUTH-F2B-SINGLE-USE-20261130T093922Z.
- Neon issued `CTRL-CLOSEOUT-NEON-F2B-20261201` at `2026-12-01T03:30:00Z`. It records the Owner's explicit confirmation of the separate grant at `2026-12-01T03:29:55Z`.
- B03-ISSUE remains binding-only and did not itself authorize the F2-B count.
- Sol accepted the sealed evidence only; Neon Controller closeout is now complete.
- Do not infer broader research authority or reuse the authorization reference.

Research state remains M_global=19, DSR increment=0, no new outcome-based trial accepted, no strategy promotion, Holdout locked. Additional F2-B invocation is prohibited.

## 3. M2 A2-I TXN-LITE — RC3 installation

Owner authorization:
OWNER-M2-LIVE-DEPLOY-20261130-R3.

Execution:
- Preissue 2026-11-30T23:11:13Z.
- Runner 2026-11-30T23:11:43Z–23:11:54Z.
- Exit code 0; 10.91 seconds.
- Terminal: RC3_INSTALLED_STOPPED_NOT_RUNTIME_PROVEN / VERIFIED_STOPPED.

Evidence:
 <PRIVATE_LOCAL_PATH>

Execution seal:
 a05066761d3dbcf8d4b7e6addb416d9b1ad45e62300d9566ec875835fac8f408 (9/9).

Preissue seal:
 9f024839c4ed3606c15f7fa6532fc746dc699143d3eb2924ca853c0d97d6f55c (3/3).

Helper R2 seal:
 dda244c381b9750df432d9594ba9e66929d9f7306eab45acfd4f179346da4362 (2/2).

Sol independent QA:
QA-RECEIPT-SOL-M2-A2I-TXN-LITE-EXECUTION-20261201
Disposition: ACCEPTED_M2_RC3_INSTALLED_STOPPED_NOT_RUNTIME_PROVEN.

Verified: active RC3 inode 1046296, preserved RC2 inode 1402437, five managed files changed and hash-matched, rollback not attempted, Gateway inactive/dead with MainPID=0 and NRestarts=0. The 900/600/300-second budget and R5 Critical telemetry passed.

Neon issued `CTRL-CLOSEOUT-NEON-M2-20261201` at `2026-12-01T02:33:57Z` and `CTRL-CLOSEOUT-NEON-M2-20261201-REAFFIRMED` at `2026-12-01T03:18:00Z`. These closeouts are limited to RC3 installed-stopped deployment. The later M3 start has its own authorization and review.

## 4. M3 production startup — Option A bounded closeout

Neon’s Controller closeout records explicit Owner approval as `OWNER-AUTH-M3-PROD-START-20261201T023727Z` in Neon WEB session `c_32b8574333a468b0`, Turn 14, and Owner ratification at `2026-12-01T03:29:55Z`.

Execution evidence:
 <PRIVATE_LOCAL_PATH>

Bundle seal (`<PRIVATE_LOCAL_PATH>`):
 `7a8a89a9235cce1cf74161b01141075d05d40d1821235b32356bacf57d7b49f1` (5/5 OK).

Sol independent QA:
 QA-RECEIPT-SOL-M3-PROD-START-20261201.
 Disposition: ACCEPTED_M3_RC3_STARTED_OPTION_A_READY_FOR_GATE_B_PREP.

Neon Controller closeout:
 `CTRL-CLOSEOUT-NEON-M3-20261201` (`2026-12-01T03:30:00Z`).
 Disposition: CONTROLLER_ACCEPTED_M3_RC3_STARTED_OPTION_A_READY_FOR_GATE_B_PREP.

The closeout resolves `G-01` (start-authorization provenance) and `G-02` (M2 prerequisite chain), tracks `G-03` separately and upholds `G-04` (Gate B/C execution remains unauthorized).

Direct Sol observations at 2026-12-01T03:24:18Z–03:24:23Z:
- Gateway active/running; MainPID=[private runtime identifier]; NRestarts=0; InvocationID=[private runtime identifier].
- `OBS-02` closed with the expired preissue directory at `0700` (`root:root`).
- Unit and proxy drop-in hashes matched PRE_START_SNAPSHOT.json.
- RC3 on-disk package versions and plugin binding checks passed.
- PREFLIGHT_RADAR was READ_ONLY_OFFLINE_PREFLIGHT / STAGE4A_DRY; no 39-GET live scan.
- CHECK_HERMES_RC3 remained RUNTIME_UNVERIFIED; runtime_confirmed=false; verified_in_process=false.
- Four Field Units remained not-found/inactive/dead; S9 and RELEASE_MANIFEST paths remained absent.

Final M3 scope: started and accepted as Option A, ready for Gate B preparation only. In-process runtime, production message delivery and full product acceptance are not established. Gate B/C, live market/Feishu, systemd edits, PRIVATE_USER_DATA, TRADE, S9, Proactive AI and research/Holdout remain unauthorized.

G-03 operational warnings remain open for a separate Owner-authorized task:
1. TimeoutStopSec=90s versus 210s combined drain requirement.
2. session_reset.mode=both no longer applied.
3. No environment-level user allowlist configured.

## 5. Historical status corrections

The following earlier statements are superseded for current status only:
- “RC3 NOT_DEPLOYED” is superseded by the accepted M2 installation result. RC3 is installed but remains not runtime proven.
- “A2-R-LITE not dispatched” is superseded by the accepted isolated Phase 2 smoke test.
- “F2-B execution not run” is superseded by the single-use execution receipt and Sol evidence-only QA receipt.
- The earlier F2-B “not authorized” statements remain historical chronology. Neon closeout CTRL-CLOSEOUT-NEON-F2B-20261201 records Owner confirmation of the distinct single-use authorization reference; B03-ISSUE itself remains binding-only.
- M3 Option A production startup is now authorized and Controller-closed within the bounded scope; Gate B/C remain unauthorized.

Immutable evidence and historical receipts must not be rewritten to make the chronology appear consistent. Record later events in successor checkpoints.


## 6. Subsequent unexpected Gateway state drift

At 2026-12-01T02:39:02Z, hermes-gateway.service entered active/running after the M2 QA observation at 02:22:49Z. At 02:56:12Z, direct read-only systemd inspection reported MainPID=[private runtime identifier], NRestarts=0, InvocationID=[private runtime identifier] and ControlGroup=/system.slice/hermes-gateway.service.

The later M3 startup is reconciled by the Owner authorization reference and ratification recorded in CTRL-CLOSEOUT-NEON-M3-20261201, and by Sol’s independent bounded Option A QA. The historical drift alert is closed as to start-origin provenance; it remains correct as a record of what was known before the authorization receipt was supplied. M3 is not in-process runtime proof and does not authorize Gate B/C. See V100_UNEXPECTED_GATEWAY_STARTUP_DRIFT_20261201.md for the closure addendum.

The M2 Sol QA receipt remains valid for its 02:22:49Z observation timestamp. The earlier start-origin UNKNOWN assessment is superseded for current governance status by the M3 authorization/ratification record and Sol independent QA; see the closure addendum in V100_UNEXPECTED_GATEWAY_STARTUP_DRIFT_20261201.md.


## 7. Controller closeout register — 2026-12-01

| Lane | `OWNER_AUTHORIZED` | `WORKER_DELIVERED` | `INDEPENDENT_QA_ACCEPTED` | `CONTROLLER_ACCEPTED` |
|---|---|---|---|---|
| M2 A2-I TXN-LITE | `OWNER-M2-LIVE-DEPLOY-20261130-R3` | Installed-stopped execution, 9/9 sealed | `QA-RECEIPT-SOL-M2-A2I-TXN-LITE-EXECUTION-20261201` | `CTRL-CLOSEOUT-NEON-M2-20261201-REAFFIRMED`. Closed within installed-stopped scope. |
| M3 Option A | `OWNER-AUTH-M3-PROD-START-20261201T023727Z` | Bounded startup, 5/5 sealed | `QA-RECEIPT-SOL-M3-PROD-START-20261201` | `CTRL-CLOSEOUT-NEON-M3-20261201`. Closed as ready for Gate B preparation. In-process runtime remains `RUNTIME_UNVERIFIED`. |
| F2-B single-use | `OWNER-AUTH-F2B-SINGLE-USE-20261130T093922Z` | Single-use DEV evidence, 5/5 sealed | `QA-RECEIPT-SOL-F2B-SINGLE-USE-BLIND-AUDIT-20261130` | `CTRL-CLOSEOUT-NEON-F2B-20261201`. Closed as single-use evidence with `BLIND_INSUFFICIENT_POWER / INCONCLUSIVE`. |

Full receipts are archived at <PRIVATE_LOCAL_PATH>; see ARCHIVE_INDEX.md and SHA256SUMS.

Research invariants: M_global=19; DSR increment=0; HOLDOUT_LOCKED; NO_CANDIDATE_PROMOTED. No rerun or additional research count is authorized.

Gate B/C remain `UNAUTHORIZED` / `NOT_RUN`. `G-03` Gateway operational reliability warnings remain open and require a separate exact Owner-authorized task.

## 8. Personal MVP planning baseline

The Owner approved planning memo `ARCH-DECISION-NEON-PERSONAL-MVP-CUT-20261201` at `2026-12-01T04:39:42Z`. Sol's `QA-RECEIPT-SOL-PERSONAL-MVP-CUT-20261201` returned `ACCEPTED_WITH_BOUNDED_SPEC_CORRECTIONS` (`LB-F01`–`LB-F05`). The [checkpoint](V100_ACTIVE_CHECKPOINT_AND_CLOSEOUT_ROADMAP_20261201.md#5-personal-mvp-scope-and-lean-gate-b-planning-baseline) records the KEEP, FREEZE and RETIRE decisions. `LB-F01` requires zero RC3 code edits and preservation of every manifest-verified file, including `quant_research` and `run_analysis.py`.

The 22-scenario `C01-R1` suite gives way to seven Lean Gate B scenarios (`LB-01`–`LB-07`) for MVP planning. All 12 Gate C scenarios are deferred to optional Phase 2. Track `WORKER_DELIVERED`, `INDEPENDENT_QA_ACCEPTED`, `CONTROLLER_ACCEPTED` and `OWNER_AUTHORIZED` independently. Wave 1 specification QA and a separate explicit Owner grant are required before Gate B/C execution.
