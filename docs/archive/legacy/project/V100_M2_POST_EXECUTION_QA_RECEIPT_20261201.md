> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

# QUANT v1.0 — Independent M2 Post-Execution QA Receipt

Receipt ID:
QA-RECEIPT-SOL-M2-A2I-TXN-LITE-EXECUTION-20261201

Review ID:
PEER-REVIEW-SOL-M2-A2I-TXN-LITE-EXECUTION-20261130

From: ChatGPT GPT-6.2 Sol WEB — Independent QA
To: Gemini Neon WEB — Accountable Controller, and Owner
Mode: READ_ONLY_POST_EXECUTION_INDEPENDENT_QA
Review host: [private host]
Latest direct host observation: 2026-12-01T02:22:49Z
Exact write set: EMPTY

## 1. Verdict

Disposition:
ACCEPTED_M2_RC3_INSTALLED_STOPPED_NOT_RUNTIME_PROVEN

The M2 transaction completed successfully. RC3 is installed at the active venv path and RC2 remains preserved. At the QA observation timestamp, Hermes Gateway was stopped. A later state change is recorded in Section 9 and does not retroactively invalidate the transaction evidence checks.

This acceptance is limited to the installed-stopped state. It does not prove production runtime, authorize M3 startup, or authorize Gate B/C.

## 2. Evidence identity and seals

### Frozen executable

Directory:
 <PRIVATE_LOCAL_PATH>

SHA256SUMS digest:
 51f793b0de2f88fcc9c8c7a8dbadfda193f061c2eb922d22aa9c5c9c61c3c6af

txn_lite.py SHA-256:
 2040b488b2a78591ddff02be5acf439db6d7f27074303fcf6306c22b14605b16

Result: 4/4 payloads verified.

### Helper R2

Directory:
 <PRIVATE_LOCAL_PATH>

SHA256SUMS digest:
 dda244c381b9750df432d9594ba9e66929d9f7306eab45acfd4f179346da4362

owner_local_issue.py SHA-256:
 ee4f7cd3038b8aa6506070e8d19ddada177e9846fb14aa79fa390655a7ae515f

Result: 2/2 payloads verified.

### Live preissue

Directory:
 <PRIVATE_LOCAL_PATH>

SHA256SUMS digest:
 9f024839c4ed3606c15f7fa6532fc746dc699143d3eb2924ca853c0d97d6f55c

Result: 3/3 payloads verified.

### Live execution

Directory:
 <PRIVATE_LOCAL_PATH>

SHA256SUMS digest:
 a05066761d3dbcf8d4b7e6addb416d9b1ad45e62300d9566ec875835fac8f408

Result: 9/9 payloads verified.

Execution directory: 0700 root:root.
All nine payloads: 0600 root:root.

## 3. E01 — Evidence integrity

PASS.

Directly verified:
- Frozen executable bundle: 4/4.
- Helper R2 bundle: 2/2.
- Live preissue bundle: 3/3.
- Execution bundle: 9/9.

Independently verified all 17 prior seal references:
- 14 bundle directories.
- 3 individually pinned historical files.
- 360 bundle payloads.
- 323 core seal payloads.

All SHA-256 digests and bundle membership checks matched.

The retired grant archive contained exactly three files matching the frozen transaction hashes. Historical partial evidence remains historical and was not promoted to sealed accepted evidence.

## 4. E02 — Transaction execution

PASS.

Owner authorization:
OWNER-M2-LIVE-DEPLOY-20261130-R3.

Execution window:
- Preissue: 2026-11-30T23:11:13Z.
- Runner start: 2026-11-30T23:11:43Z.
- Runner finish: 2026-11-30T23:11:54Z.
- Runtime: 10.91 seconds.
- Exit code: 0.

Apply approval ID:
97468646455518c1acdcdd6ba16409bdc1e448cf16aee75aab08b209183acc7f

Rollback approval ID:
a23412b6683fcab92977049b997b0c1bc51cab951151b0fd3b21be90bd00b084

Both live Grant byte hashes and IDs matched the live issuance receipt. The selected Owner Apply file matched the active Apply Grant byte-for-byte. The Apply Claim content matched the expected action and transaction digest.

Observed sequence:
1. Grant binding.
2. Stop.
3. Exchange.
4. Native Plan.
5. Native Apply.

Native Plan: READ_ONLY_PLAN.
Native Apply: APPLIED.
Exactly five managed files changed.
Rollback selector: NOT_ATTEMPTED.

Transaction SHA-256:
10765c67f0b6f48ad67392e48522203f6d8102339dbe612e54e70fdf37df0523

All five installed managed files matched FINAL_VERIFICATION.json:
- SOUL.md
- memories/MEMORY.md
- plugins/quant-s5/__init__.py
- plugins/quant-s5/plugin.yaml
- skills/quant/SKILL.md

Additional independent content checks:
- RC2 baseline archive to 2,315-entry preflight inventory: PASS.
- RC2 managed baseline to five native contract old hashes: PASS.
- Native plan old payloads to backup hashes: 5/5 PASS.
- Native plan new payloads to release asset hashes: 5/5 PASS.
- Installed managed files to new hashes: 5/5 PASS.

Final verification:
- status RC3_INSTALLED_STOPPED_NOT_RUNTIME_PROVEN.
- reason VERIFIED_STOPPED.
- unsettled false.
- observation_errors empty.
- discrepancies empty.

## 5. E03 — Host state, venv identities and resource budget

PASS.

Gateway direct observation:
- LoadState=loaded.
- ActiveState=inactive.
- SubState=dead.
- MainPID=0.
- ControlPID=0.
- NRestarts=0.
- NeedDaemonReload=no.

Venv identities:
| Path | Device | Inode | Mode | Owner |
|---|---:|---:|---:|---|
| <PRIVATE_LOCAL_PATH> | 2096 | 1046296 | 0700 | root:root |
| <PRIVATE_LOCAL_PATH> | 2096 | 1402437 | 0755 | root:root |

Budget:
- Grant window: 900 seconds.
- Execution reserve: 600 seconds.
- Reversal coverage: 300 seconds.

The first Stop occurred with approximately 864 seconds remaining in the Grant window. Required reserves were retained.

R5 Critical telemetry: 11 samples.
- Minimum MemAvailable: 2,006,536 KiB.
- Minimum SwapFree: 1,069,752 KiB.
- OOM Kill: 0.
- PSI some avg10 maximum: 0.
- PSI full avg10 maximum: 0.
- Maximum process-group RSS: 226,904 KiB.

## 6. E04 — Helper R2 and historical archives

PASS WITH NON-BLOCKING OBSERVATIONS.

Helper R2 source was hash-verified and inspected for OI-F01..OI-F03 and OBS-01 closure. The 17 prior seals and historical archive identities were independently verified.

Observations:
1. The 23:08 historical Grant pair was preserved in an archive and was still within its time-validity window during the 23:11 execution, but it was not in the active grant paths. The live R3 pair was separately issued, selected and claimed.
2. The 23:08 archive root directory had mode 0755; contained grant files remained 0600 and the expired-grants subdirectory was 0700. This is a permission-hardening observation, not a hash or transaction-integrity failure.
3. The earlier Run5 partial archive remains unsealed historical partial evidence and is not treated as accepted evidence.
4. Helper R2 was inspected, not re-executed during this post-execution QA.

No transaction integrity defect was identified.

## 7. Safety boundaries and limitations

Independent QA was read-only. No service start/restart, native Apply/Rollback, new Grant issuance, test rerun, production runtime validation, Gate B/C operation, private account access, Holdout access, external API call or trade was performed.

At the QA observation timestamp, the Gateway was stopped. The subsequent active-state drift in Section 9 means the current host state is no longer stopped. RC3 production runtime remains NOT_RUNTIME_PROVEN.

## 8. Final disposition

ACCEPTED_M2_RC3_INSTALLED_STOPPED_NOT_RUNTIME_PROVEN

The original RC2 environment remains preserved. The five managed RC3 assets are installed and hash-verified. Execution evidence is sealed and consistent.

Accountable Neon Controller closeout remains a separate required governance step. M3 production startup and Gate B/C remain unauthorized pending that closeout and separate explicit Owner authorization.

## 9. Subsequent host-state addendum — not a retroactive QA change

At 2026-12-01T02:22:49Z, the Gateway was directly observed inactive/dead with MainPID=0. A later read-only observation at 2026-12-01T02:56:12Z found it active/running, MainPID=[private runtime identifier], InvocationID=[private runtime identifier], ExecMainStartTimestamp=2026-12-01T02:39:02Z. No later Owner M3 authorization was found; start origin is UNKNOWN. This later event does not retroactively invalidate the M2 installed-stopped transaction QA, but it supersedes the current host-state description. See V100_UNEXPECTED_GATEWAY_STARTUP_DRIFT_20261201.md. No service operation was performed by the QA reviewer.

End of Independent QA Receipt.

GPT-6.2 Sol WEB
Independent QA
2026-12-01 UTC
