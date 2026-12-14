# QUANT — Model and Resource Routing

**Status:** Current R4.3 executor routing (Owner revision 2026-12-14), R4.2 WEB Worker route, and R5 resource admission. Routing selects an executor; it does not authorize execution.

## 1. Executor routing — R4.3

Choose Codex or AGY by task fit, verified capability, continuity and resource availability. Sol WEB and Neon WEB remain coequal Controllers; this policy does not replace their WEB model or QA roles.

- **Codex:** Use GPT-6.3 Astra only. Choose a supported reasoning effort for the task before the first request; Astra is not reserved for architecture. Do not silently substitute another Codex model.
- **AGY:** Use one account at a time. Start with AGY-A; switch to AGY-B only after AGY-A quota is confirmed exhausted. Do not alternate, split a batch across accounts, or use AGY-B to avoid a temporary concurrency limit, transient outage, or unverified quota state. If neither account can run, report the blocker. This replaces the former three-way workload allocation and AGY account rotation.
- **Thread identity:** Keep the model and reasoning effort fixed for the life of every thread, including follow-ups and retries. If either must change, use a new, separately authorized thread with a compact handoff. Account fallback is for new threads; do not migrate an existing thread or interrupt in-flight work.

### Parallel batch rules

1. **Stagger every parallel launch.** Dispatch one task; once its first model request is observable, dispatch the next. Do not wait for completion. If start telemetry is unavailable, use a short practical gap rather than simultaneous launch. Do not introduce material idle time or delay urgent work for speculative cache savings.
2. Use only the currently eligible AGY account and its available capacity. Do not dispatch AGY-A and AGY-B in parallel. Never assume cross-account cache sharing.
3. Preserve correctness, opposite-family QA, exclusive write sets, and R5 admission. Material rerouting still requires an amended Owner-approved task decision.
4. Provide a compact assignment table: task, executor/account, model, requested effort, independent reviewer, workload class and selection reason. Workload estimates are not measured token consumption.

### Independent QA routing

- Codex/OpenAI-family Worker output -> Neon WEB independent QA.
- AGY/Gemini-family Worker output -> Sol WEB independent QA.
- Verify actual executed family before assigning the reviewer. Requested model identity is not sufficient.
- Mixed-family tasks disclose authorship and the independently reviewed portion.

## 2. R4.2 — WEB Engineering Worker

The Owner may authorize a separate GPT-6.2 WEB Engineering Worker conversation for bounded documentation, evidence inspection, simple scripts, and small deterministic edits through actual Desktop Commander. Medium is default; High when justified. Neon independently reviews Sol WEB Worker output. This route does not guarantee quota savings, equivalent recovery behavior, or long-running continuity. Complex multi-file implementation, iterative autonomous work, long tests, native integration, release, and maintenance normally use T3 routes.

## 3. Task-class mapping

| Task class | Route | Notes |
|---|---|---|
| Product, strategy, architecture planning | Sol and Neon as coequal Controllers | Name one accountable Controller |
| Formal WEB QA | Opposite-family WEB Controller | Direct source/evidence review |
| Bounded docs, static inspection, small scripts | WEB Worker or suitable T3 Light task | Medium default for WEB Worker |
| Complex implementation, multi-file engineering, long tests, native integration | Codex GPT-6.3 Astra or the single eligible AGY account | R4.3 routing and opposite-family QA |
| Critical deployment or maintenance | Exact Owner-authorized executor | R5 Critical and task-specific grant |

Core and Research use separate branches and write sets; do not route an offline Research build into the production release or runtime state. Static documentation, inspection, and design/preflight are normally R5 Light. An isolated one-shot Gateway smoke test is R5 Ordinary. Critical release maintenance is R5 Critical. The exact task contract may classify a task more precisely but cannot silently relax R5 defaults.

## 4. Model identity, context, and quota

- Verify current provider catalog, account availability, and supported effort before dispatch. Never infer current availability from historical sessions or pass an unsupported thought/effort parameter to a provider-managed route.
- Record requested model/effort separately from provider-reported or independently verified executed identity. If telemetry is absent, record UNKNOWN.
- Reuse a thread only when project, provider, model, reasoning effort, account, baseline, worktree, permissions, pending tasks, and write sets remain compatible. Follow ROLE_AND_DELIVERABLE_CONTRACT for thread lifecycle and cache boundaries.
- Owner quota/effort overrides are conversation-local unless explicitly made permanent. A new effort choice applies only to a new thread, never as an in-thread switch. Do not propagate temporary adjustments into standing defaults.
- A temporary quota preference does not authorize dispatch, change an approved executor, or reduce tests, evidence, QA, resource gates, or safety boundaries. Do not invent remaining quota or claim savings without provider evidence.
- Do not claim a prefix-cache hit without provider telemetry. Cache reuse is not a guaranteed property of T3/ACP thread reuse.

## 5. R5 resource classes

| Class | Admission | Runtime / stop policy | Heavy lock |
|---|---|---|---|
| Light | No blanket MemAvailable threshold | Avoid duplicate heavy subprocesses; stop on actual host instability or scope drift | Not required |
| Ordinary | MemAvailable >=640 MiB after lock and before each batch. If below 1200 MiB, require SwapFree >=512 MiB and no sustained severe pressure | Sample process-group RSS; 1400 MiB is advisory, not a hard cap. Stop on OOM or sustained severe pressure | Required for shared heavy-workload classes |
| Critical | MemAvailable >=1200 MiB before execution; sampled process-group RSS target <=1000 MiB unless separately authorized | Bounded rollback and complete verification; no silent fallback to Ordinary | Required |

R5 Critical's 1000 MiB value is a sampled process-group RSS target, not a kernel-enforced cap. Record SwapFree, PSI, and OOM observations. There is no blanket SwapFree >=1000 MiB floor for Critical; a task contract may add a stricter floor but cannot relax R5 defaults without an explicit Owner decision.

## 6. Shared heavy-workload lock

Use the host-configured exclusive flock protocol. At runtime verify the live lock path and identity: root-owned, mode 0600, regular file, nlink=1, and matching open-file/path identity.

- Run one heavy worker/group at a time. Do not overlap Gateway smoke tests, release regression, critical deployment, or another heavy workload.
- Ordinary admission may wait/recheck for at most 180 seconds, then HOLD.
- Never recreate, replace, delete, chmod broadly, or bypass the lock.
- Do not change host memory/swap settings or kill unrelated processes.

## 7. Stop and recovery

Stop on actual OOM, sustained severe memory pressure, task identity loss, lock identity drift, unexpected process/service changes, or material scope expansion. One transient MemAvailable dip or ordinary swap activity is not an automatic failure under R5 Ordinary. Do not busy-loop while waiting.

Preserve failed attempts and evidence. No automatic retry, reroute, lock recreation, or unrelated cleanup. A timeout or truncated tool response is not PASS; inspect the original process/call result before recovery.

## 8. Authority

This policy selects route, model/effort request, and resource class only. It does not authorize T3 dispatch, service operations, live external calls, private-account access, Holdout, research execution, deployment, merge, commit, or push. The exact Owner task grant and applicable authority contract remain controlling.
