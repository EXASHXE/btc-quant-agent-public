# QUANT — Model and Resource Routing

**Status:** Permanent R4.3 routing, R4.2 WEB Worker route, and R5 resource admission. Routing selects a suitable executor; it does not authorize execution. Owner revisions through 2026-12-08 are incorporated.

## 1. Executor routing — R4.3

Codex, AGY-A, and AGY-B are peer T3 execution routes. Target approximately 1:1:1 long-run allocation of substantive workload, not rigid task-count quotas. Sol WEB and Neon WEB are coequal Controllers; small WEB Controller/Worker review tasks are outside the T3 allocation.

Choose on task fit, verified capability, continuity, active load, account availability, and recent cumulative workload. No permanent Codex-first, AGY-first, engineering-only, or research-only preference. Astra is reserved for genuinely difficult architecture, statistical methodology, or consequential blockers, not routine work. Gemini 4 Neon is the sustained-reasoning route; Orchestrator Neon may suit bounded/mixed-intensity work but is provider-managed and may not expose the same independent effort control. Codex GPT-6.2 Sol and Astra use their provider-supported reasoning-effort options. High is the normal sustained Controller effort; use Medium or lower for bounded deterministic work when quality is preserved. Do not impose blanket XHigh. Verify the current provider model and effort catalog before dispatch.

### Parallel batch rules

1. **Stagger every parallel launch.** Dispatch one task; once its first model request is observable, dispatch the next. Do not wait for completion. If start telemetry is unavailable, use a short practical gap rather than simultaneous launch. Do not introduce material idle time or delay urgent work for speculative cache savings.
2. **Group AGY work by account within a batch.** When a batch contains multiple AGY tasks, prefer one eligible account (AGY-A or AGY-B) for those tasks if concurrency capacity, quota, rate limits, availability, and task isolation permit. This keeps provider/account scope aligned but does not guarantee cross-session cache hits.
3. **Rebalance across batches.** Preserve the approximate 1:1:1 long-run Codex/AGY-A/AGY-B workload target across successive batches. A batch may use Codex plus multiple AGY-A tasks; a later batch can use AGY-B for its AGY work. Select a single AGY task by fit, continuity, load, and recent allocation.
4. Split AGY tasks across A/B only when the preferred account lacks capacity, is rate-limited/unavailable, isolation or continuity requires it, or the Owner directs it. Never assume cache sharing between the separate accounts.
5. Do not sacrifice correctness, opposite-family QA, exclusive write sets, or R5 admission for numerical balance. Do not silently reroute a running task. Material rerouting requires an amended Owner-approved task decision.
6. Provide a compact assignment table: task, executor/account, requested effort, independent reviewer, estimated workload class, selection reason, and material imbalance. Workload estimates are not measured token consumption.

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
| Complex implementation, multi-file engineering, long tests, native integration | Codex / AGY-A / AGY-B | R4.3 balance and opposite-family QA |
| Critical deployment or maintenance | Exact Owner-authorized executor | R5 Critical and task-specific grant |

Core and Research use separate branches and write sets; do not route an offline Research build into the production release or runtime state. Static documentation, inspection, and design/preflight are normally R5 Light. An isolated one-shot Gateway smoke test is R5 Ordinary. Critical release maintenance is R5 Critical. The exact task contract may classify a task more precisely but cannot silently relax R5 defaults.

## 4. Model identity, context, and quota

- Verify current provider catalog, account availability, and supported effort before dispatch. Never infer current availability from historical sessions or pass an unsupported thought/effort parameter to a provider-managed route.
- Record requested model/effort separately from provider-reported or independently verified executed identity. If telemetry is absent, record UNKNOWN.
- Reuse a thread only when project, provider, model, baseline, worktree, permissions, pending tasks, and write sets remain compatible. Follow ROLE_AND_DELIVERABLE_CONTRACT for thread lifecycle and cache boundaries.
- Owner quota/effort overrides are conversation-local unless explicitly made permanent. Do not propagate temporary adjustments through memory, handoffs, bootstrap files, or future-wave defaults.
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
