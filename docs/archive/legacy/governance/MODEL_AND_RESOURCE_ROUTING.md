> ARCHIVED HISTORICAL DOCUMENT — Consolidated into docs/governance/OPERATING_CONTRACT.md on 2026-12-17. Not current instructions.

# QUANT — Model and Resource Routing

**Status:** Practical R4.3 executor routing, T3 exact-baseline binding, and R5 host memory protection for the 8 GB WSL machine.

## 1. Executor routing (R4.3)

Choose Codex or AGY by task fit, capability, and quota availability:

- **Codex:** Use `gpt-6.3-astra` only; choose reasoning effort before the first request.
- **AGY:** Use one account at a time — start with `AGY-A`, switch to `AGY-B` only after `AGY-A` quota is exhausted. Do not split a parallel batch across both AGY accounts.
- **Fixed thread identity:** Keep model and reasoning effort fixed for the life of a thread. Use a new thread with a compact handoff if either must change.
- **Staggered parallel launches:** Start one task, confirm it has entered its run (or pause briefly if telemetry is unavailable), then start the next. Never claim prefix-cache hits without provider telemetry.
- **Direct WEB execution:** When a task is small (bounded edits, integration glue, doc updates, quick scripts, or direct verification), a WEB Controller may execute it directly via Desktop Commander instead of spinning up a T3 Worker.

## 2. T3 worktree exact-baseline binding

When dispatching a T3 thread based on a local or unpublished commit (not `origin/main`):

1. Launch the thread **idle** (omit the initial message) with explicit `workspaceStrategy` (`type: "worktree"`, `baseRef`, `startFromOrigin: false`, and the absolute repo path).
2. Verify the created worktree's branch, `HEAD`, and clean status (`git status --porcelain=v1 -uall`).
3. If the new branch is clean and unused (init-only reflog) but landed on the wrong base, align only that new branch via `git reset --keep <exact_base_sha>` and re-verify before sending the task message. Never reset a dirty or active worker branch.

## 3. R5 host protection (8 GB WSL)

Keep host protection simple and real — prevent OOM crashes without generating bureaucratic reports:

| Workload | Admission & Lock | Runtime rule |
|---|---|---|
| **Light** (docs, lint, small unit tests, static inspection) | No lock required | Avoid duplicate heavy subprocesses |
| **Heavy** (full regressions, multi-year synthetic benchmarks, DEV backtests) | Acquire the host-configured exclusive `flock` lock (`flock -x -w 180`); require `MemAvailable >= 640 MiB` (if `< 1200 MiB`, require `SwapFree >= 512 MiB` and no sustained severe PSI) | One heavy worker group at a time; set `OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1`. Treat `1,400 MiB` working RSS as an optimization guide, not a hard cap. Stop only on actual OOM or sustained host hang. |
| **Critical** (production release / service maintenance) | Exclusive `flock` lock + `MemAvailable >= 1200 MiB` | Explicit Owner approval required; keep rollback intact |

- Never delete, replace, or bypass the shared `flock` lock, never mutate host memory/swap settings, and never kill unrelated processes.
- Record brief resource observations (peak PSS/RSS, OOM=0) for heavy benchmarks or major DEV runs; skip multi-page telemetry wrappers for ordinary tests.
