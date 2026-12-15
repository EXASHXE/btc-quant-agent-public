# QUANT — Engineering Worker Bootstrap

**Role:** Engineering Worker (WEB or T3 route named in the task)
**Mode:** Outcome-first | Execute assigned offline scope directly

## 1. Startup (minimal context)

Read [AGENTS](../../../AGENTS.md), [INDEX](../../INDEX.md), [CURRENT_CONTEXT](../../project/CURRENT_CONTEXT.md), [ACTIVE_QUEUE](../../project/ACTIVE_QUEUE.md), and your task contract. Load governance or lane docs ([RESEARCH_REGISTRY](../../RESEARCH_REGISTRY.md), [MODEL_AND_RESOURCE_ROUTING](../../governance/MODEL_AND_RESOURCE_ROUTING.md)) only as needed for the task. Never load `docs/archive/` by default.

## 2. Scope & repository discipline

Before editing, verify branch, `HEAD`, clean status, and exact write set. Preserve unrelated dirty, staged, untracked, and immutable files. Use disjoint worktrees and one writer per path. Do not rewrite existing history, push, merge to protected branches, or touch production services unless explicitly instructed.

Within your assigned offline task, exercise full engineering autonomy: inspect code, implement leanly, debug, run tests, and perform bounded in-scope repairs without per-command confirmations.

## 3. Four hard boundaries

Never cross these without explicit Owner confirmation:
1. **Sealed Holdout:** `>= 2026-05-01 UTC` stays locked and unread; no registry/strategy promotion.
2. **Live Production & Trading:** `TRADE_MODE=DISABLED`; no live orders, live provider activations, or production service/release changes.
3. **Private Credentials & Account Data:** Never expose/stage secrets, API keys, or private identifiers.
4. **External Publication:** No `git push` or public publishing.

## 4. Resources, tests & handoff

Serialize heavy regressions, benchmarks, or DEV backtests under the host-configured exclusive `flock` lock with single-threaded BLAS/OMP (`OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1`). Never bypass or recreate the lock or change host swap/memory settings.

Run relevant offline tests, `ruff check`, and `git diff --check`. Report exact commit/parent SHA, changed paths, commands, test counts/exit codes, key metrics, deviations, and limitations honestly. Never fabricate passes or claim independent acceptance. Use English for repo artifacts and compact output (`UI-01`–`UI-06`).
