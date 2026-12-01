> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

# QUANT v1.0 — Resource continuity policy (R5)

Date: 2026-11-30 UTC+8  
Status: ACTIVE / OWNER-APPROVED-PROSPECTIVE / TASK-SPECIFIC-GATES-PRESERVED

R5 balances the Owner's preference to complete routine offline work with tolerable swap and slower performance against the need to protect WSL responsiveness. It does not change an active task silently and does not reduce required test coverage.

## 1. Resource classes

| Class | Admission | Runtime / stop policy | Heavy lock |
|---|---|---|---|
| Light: documentation, static review, read-only inspection, small deterministic edits | No blanket MemAvailable threshold | Avoid duplicate heavy subprocesses; stop only for actual host instability or scope drift | Not required |
| Ordinary: bounded offline implementation, tests or one-shot Gateway smoke test | MemAvailable >=640 MiB after lock and before each batch. If below 1200 MiB, require SwapFree >=512 MiB and no sustained severe pressure | Sample process-group RSS; 1400 MiB is advisory, not a hard cap. Tolerate ordinary swap and transient dips. Stop on OOM or sustained severe pressure threatening responsiveness | Required for shared heavy-workload classes; serialize one heavy batch |
| Critical: full release regression, deployment/apply, critical maintenance | MemAvailable >=1200 MiB before execution; sampled process-group RSS target <=1000 MiB unless separately authorized | Preserve bounded rollback and complete verification. No silent fallback to Ordinary | Required |

R5 Critical's 1000 MiB value is a sampled process-group RSS target, not a kernel-enforced memory cap. Record SwapFree, PSI and OOM observations. A task-specific contract may impose stricter limits but cannot relax these defaults without an explicit Owner decision.

## 2. Shared heavy-task lock

The existing shared lock is <HOST_TEMP_PATH>

- Acquire it with the established exclusive flock protocol before any Ordinary or Critical heavy batch that requires serialization.
- Verify current path and file identity at runtime: root-owned, mode 0600, regular file, nlink=1, and matching open-file/path identity.
- Historical inode 712231 is provenance only; do not rely on it as a permanent identity.
- Never recreate, replace, delete, chmod broadly or bypass the lock.
- Run one heavy worker/group at a time. Do not overlap F2-B, A2-R-LITE runtime, release regression or another heavy workload.
- Ordinary admission may wait/recheck for at most 180 seconds, then HOLD. Split work into short batches only if all required coverage is preserved.
- Do not change host memory/swap settings or kill unrelated processes.

## 3. Current task-specific resource mapping

| Work | Resource class | Clarification |
|---|---|---|
| Current documentation consolidation and independent static review | Light | No heavy lock or blanket memory threshold |
| A2-R-LITE design/preflight | Light | Static contract only; no runtime |
| A2-R-LITE actual one-shot hermes gateway run | Ordinary | Existing shared lock; do not overlap F2-B; bounded single invocation |
| F2-B actual single-use DEV count | HOLD until its prompt resolves the Batch 4 resource ambiguity | The peer review identified an incomplete admission statement. The final execution prompt must explicitly choose the applicable R5 profile and state MemAvailable, SwapFree and RSS criteria. Do not silently infer Ordinary or Critical. |
| A2-I APPLY / critical release maintenance | Critical | Fresh admission and exact Owner authorization; apply/rollback transaction-specific grants remain separate |

## 4. F2-B resource-contract correction

The Batch 4 peer review identified that a 1200 MiB MemAvailable floor was specified without making clear whether this was:

- R5 Ordinary with a task-specific 1200 MiB RAM floor and SwapFree recorded as telemetry; or
- R5 Critical with MemAvailable >=1200 MiB and SwapFree >=1000 MiB.

The final F2-B execution contract must select one explicitly and also state the process-group RSS target. Until the contract is corrected and independently checked, F2-B actual execution remains HARD STOP. This policy does not choose the task-specific profile on the Owner's behalf.

## 5. Stop and recovery rules

- Stop on actual OOM, sustained severe memory pressure, loss of task identity, lock identity drift, unexpected process/service changes or material scope expansion.
- Do not interpret one transient MemAvailable dip or swap activity as automatic failure under R5 Ordinary.
- Do not busy-loop while waiting for resources. Use bounded wait/recheck.
- Preserve failed attempts and evidence. No automatic retry, task reroute, lock recreation or cleanup of unrelated processes.
- A timeout or truncated tool response is not PASS; inspect the original process/call result before considering any recovery.

[Older R5 observations and per-task exceptions remain historical unless the active task contract explicitly reuses them.]
