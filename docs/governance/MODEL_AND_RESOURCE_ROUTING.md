# QUANT v1.0 — Model and Resource Routing

**Status:** Active R4.1/R4.2 model routing and R5 resource continuity policy. Routing is not an execution grant.

## 1. Owner routing direction

- The flexible approximately 60/40 GPT/Gemini engineering allocation is a planning reference, not a quota mandate or measured optimum.
- Sol High is preferred for critical integration, release engineering, maintenance continuity, and tasks where established context materially reduces risk.
- Neon High is preferred for independent research execution, suitable complex engineering, and cross-family review.
- Astra is reserved for genuinely difficult architecture, statistical methodology, or consequential blockers.
- Orchestrator Neon is suitable for bounded or mixed-intensity work that does not require sustained high reasoning.
- High is the normal default for sustained Controller work. Use Medium or lower for bounded deterministic tasks when quality is preserved. No blanket XHigh requirement.

## 2. R4.2 — WEB Engineering Worker route

The Owner may open a separate GPT-6.2 WEB Engineering Worker conversation and explicitly authorize bounded documentation, evidence inspection, simple scripts, and small deterministic edits through actual Desktop Commander.

- Medium is the default; High is used when justified.
- Neon WEB independently reviews Sol WEB Worker output.
- Complex multi-file implementation, iterative autonomous work, long tests, native integration, release and maintenance normally remain on T3 Codex/AGY.
- The WEB Worker route does not guarantee quota savings, equivalent recovery behavior, or long-running execution continuity.

## 3. Task routing

| Task class | Preferred route | Effort / QA |
|---|---|---|
| Product, strategy and architecture planning | Sol and Neon as coequal Controllers | High where useful; reconcile material disagreement |
| Formal WEB QA | Opposite-family WEB Controller | Direct source/evidence review and complete receipt |
| Bounded docs, static inspection, small scripts | Separate WEB Worker via Desktop Commander | Medium default / High justified; Neon QA for Sol Worker |
| Complex implementation, multi-file engineering, long tests, native integration | T3 Codex / AGY | Task-specific executor and opposite-family WEB QA |
| Critical deployment or maintenance | Exact Owner-authorized executor in task contract | R5 Critical and task-specific grant |

### Current task-class mapping

- Documentation consolidation, static review, and A2-R-LITE design/preflight: R5 Light.
- A2-R-LITE isolated one-shot Gateway smoke test: R5 Ordinary.
- M2 A2-I APPLY and critical release maintenance: R5 Critical.
- F2-B is closed as a single-use event and is not a future scheduled workload or eligible for rerun.

## 4. Model identity and quota

- Standard Gemini 4 Neon is the sustained-reasoning option. Gemini Orchestrator Neon is provider-managed and may not expose the same independent effort parameter; never pass or assume an unsupported thought-level setting.
- Codex GPT-6.2 Sol and Astra use their provider-supported reasoning-effort options. Verify the current catalog and advertised effort before dispatch.
- Verify current provider catalog, account availability and supported effort before dispatch; do not assume historical availability.
- Record requested model/effort separately from provider-reported or independently verified executed identity.
- If provider telemetry does not expose the executed model or effort, record UNKNOWN.
- Reuse a settled thread only after checking project, provider, model, source baseline, worktree, permissions, pending tasks and write-set collisions. Thread reuse does not guarantee prefix-cache hits or quota savings.
- Quota constraints may change executor or effort only if task quality and acceptance coverage remain intact. Never reduce mandatory tests, evidence, independent QA, resource gates, or safety boundaries.
- Do not silently reroute a running task. A material reroute requires a new or amended Owner-approved decision.
- If the available route cannot meet the task contract, HOLD and replan.

## 5. R5 resource classes

| Class | Admission | Runtime / stop policy | Heavy lock |
|---|---|---|---|
| Light | No blanket MemAvailable threshold | Avoid duplicate heavy subprocesses; stop for actual host instability or scope drift | Not required |
| Ordinary | MemAvailable >=640 MiB after lock and before each batch. If below 1200 MiB, require SwapFree >=512 MiB and no sustained severe pressure | Sample process-group RSS; 1400 MiB is advisory, not a hard cap. Stop on OOM or sustained severe pressure | Required for shared heavy-workload classes |
| Critical | MemAvailable >=1200 MiB before execution; sampled process-group RSS target <=1000 MiB unless separately authorized | Preserve bounded rollback and complete verification; no silent fallback to Ordinary | Required |

R5 Critical's 1000 MiB value is a sampled process-group RSS target, not a kernel-enforced memory cap. Record SwapFree, PSI and OOM observations. R5 Critical has no blanket SwapFree >=1000 MiB floor; a task-specific contract may add a stricter floor but cannot relax the R5 defaults without an explicit Owner decision.

## 6. Shared heavy-workload lock

Use the host-configured shared heavy-workload lock with the established exclusive flock protocol.

- Verify the live path and identity at runtime: root-owned, mode 0600, regular file, nlink=1, and matching open-file/path identity.
- Never recreate, replace, delete, chmod broadly, or bypass the lock.
- Run one heavy worker/group at a time. Do not overlap Gateway smoke tests, release regression, critical deployment, or another heavy workload.
- Ordinary admission may wait/recheck for at most 180 seconds, then HOLD.
- Do not change host memory/swap settings or kill unrelated processes.

## 7. Stop and recovery rules

Stop on actual OOM, sustained severe memory pressure, task identity loss, lock identity drift, unexpected process/service changes, or material scope expansion. Do not treat one transient MemAvailable dip or ordinary swap activity as automatic failure under R5 Ordinary. Do not busy-loop while waiting. Preserve failed attempts and evidence; no automatic retry, reroute, lock recreation, or unrelated cleanup.

A timeout or truncated tool response is not PASS. Inspect the original process/call result before recovery.

## 8. Authority

This policy selects a route and resource class only. It does not authorize T3 dispatch, service operations, live external calls, private-account access, Holdout, research execution, deployment, merge, commit, or push.

## 9. Current Wave II continuation routing (planning reference)

G0 was a shared-heavy offline regression; parallel isolated branches still share one R5 lock. A lock HOLD is preserved until a task-level Owner-authorized resume. G4 report review and G1 receipt/CA preparation are Light when static only; native G2 multi-file integration is normally T3 Sol High with opposite-family QA and Ordinary heavy-test admission; actual deployment or service transitions use the applicable separately approved operational contract and resource class. G3 sustained observation and empirical G4 qualification require their own bounded admission and explicit resource/stop plan. No new dispatch or automatic resume follows from this mapping.

## v1.3 routing overlay

Track 1 Codex Sol High / Neon independent QA (accepted offline); Track 2 AGY-A Neon High and Track 3 AGY-B Neon High / Sol independent QA (R2 delivered). Wave 2 proposed Codex Sol High / Neon independent QA, R5 Ordinary under shared heavy lock for full dual-mode suite. SCI-01 AGY-B Neon XHigh was explicitly selected in its task prompt after catalog review reported Carbon max High; actual provider execution telemetry remains UNKNOWN. Do not generalize that catalog snapshot to other accounts or future tasks. R5 Light for report-only SCI-01, no backtests or heavy lock. ARCH-01 deferred. Verify actual supported model and effort before any authorized dispatch.
