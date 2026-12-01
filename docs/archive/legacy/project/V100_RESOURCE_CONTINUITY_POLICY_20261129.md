> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

# QUANT v1.0 — R5 resource continuity policy
Date: 2026-11-29 UTC+8 | OWNER_RESOURCE_OVERRIDE_ACTIVE / JOINTLY_ACCEPTED | prospective

Owner explicitly prefers completing routine offline work with tolerable swap and slower performance rather than repeated resource holds. R5 supplements R4.1/R4.2 model routing, supersedes conflicting resource defaults for future ordinary tasks, and applies to the expressly authorized CLIENT-01 Run2. Do not change an active task's contract silently.

| Class | Admission | Runtime policy |
|---|---|---|
| Routine bounded offline implementation/tests | MemAvailable >=640 MiB after lock and before each test batch; if below 1200 MiB, SwapFree >=512 MiB and no sustained severe memory pressure | Sample process-group RSS, advisory target 1400 MiB. Tolerate swap, temporary memory dips and slower completion. No abort solely for RSS crossing advisory target or swap use. |
| Long/heavy research, G3 full release regression, A2 critical maintenance/deployment | Retain 1200 MiB pre-heavy floor / 1000 MiB sampled RSS target unless explicitly reauthorized after workload review | Preserve task-specific acceptance, bounded safe resource controls and rollback coverage. |
| Light inspection/docs | No blanket heavy-job admission gate | Avoid needless duplicate work and heavyweight subprocesses. |

Use existing secure shared flock, one heavy/test batch at a time, single pytest worker. Verify root 0600 regular nlink1 and current inode/fd/path; no recreation or deletion. Bounded wait/recheck up to 180s for ordinary resource admission; split tests into short batches preserving all required tests. Avoid busy loop and indefinite waiting. Observe memory, swap headroom, PSI where available and OOM; stop on concrete instability, OOM, or sustained severe pressure threatening responsiveness, not transient pressure alone. Do not change host memory/swap configuration or kill unrelated processes. RSS is a sampled advisory target, not OS-enforced cap. No quota-driven automatic retry, escalation or reroute.

Historical resource evidence: CLIENT-01 Run1 held before pytest at 845060 KiB MemAvailable despite implementation complete (aad31c1b, exact 7 files, 12/12 seal, lint and 9 Card A / 4 Card B synthetic scenario checks). Run2 authorized and dispatched on original AGY-A Orchestrator Neon, provider-managed effort. Reuse accepted candidate, complete missing 6 Stage A + 4 affected Stage B test files, minimal bounded correction only if concrete failure. Pre-dispatch MemAvailable926340 KiB, SwapFree1941448 KiB, memory PSI full avg10/60/300=0, lock free inode712231. S9 Run5 remains under its original authorized resource contract; future ordinary retry may apply R5 with explicit authorization.

No test coverage, independent QA, release identity, research protocol, external-call, activation, private account, holdout or trade authorization is relaxed. No real DEV count authorized. R5 jointly accepted; evidence includes CLIENT-01 Run2 (157/157), S9 Run6 (29/29), and Bridge Prep (90/90), each under its scoped offline resource contract. These are prior results, not new DOC-01 tests. No heavy lock acquisition is required for light documentation/inspection; preserve the existing shared lock. R4.2 peer acknowledgement is separate and pending.
