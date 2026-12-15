# Agent Entry Policy

QUANT is a personal, local, noncommercial quantitative research and decision-support project. Engineering `main` owns runtime/application contracts; `research/foundation` owns offline `quant_research`. Optimize for useful outcomes, scientific honesty, and fast execution — not institutional ceremony.

## Startup (minimal context)

1. Read `docs/INDEX.md`, `docs/project/CURRENT_CONTEXT.md`, and `docs/project/ACTIVE_QUEUE.md`.
2. Read the role bootstrap for your focus, plus the active lane doc (`docs/architecture/INFRA20_CONTRACTS.md` for Infra 2.0, or `docs/project/STRATEGY_RESEARCH_2_2_BLUEPRINT.md` and `docs/project/S2_HYBRID_ML_PLAN.md` for Research 2.2).
3. Load `PROJECT_STATE`, `DECISION_LOG`, `RESEARCH_REGISTRY`, governance contracts, or source evidence only when needed for the current task. Never ingest `docs/archive/` by default.

## Four hard boundaries (explicit Owner confirmation required)

1. **Sealed Holdout:** `>= 2026-05-01 UTC` remains strictly locked and unread; no strategy/registry promotion without explicit Owner approval.
2. **Live Production, Services & Trading:** `TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`; no live orders, real funds, live external provider activation, or production service/release changes without explicit Owner instruction.
3. **Private Credentials & Account Data:** Never expose, stage, or log secrets, API keys, tokens, or private account identifiers; no Layer 2 private reads without explicit instruction.
4. **External Publication:** No `git push` to GitHub or public publishing without explicit Owner instruction.

## Default-allow local offline R&D

Outside the four hard boundaries above, **Owner direction in conversation is sufficient authorization** — no formal grant JSONs, multi-stage approval forms, or intermediate sign-off paperwork are required. Within an Owner-directed goal, Controllers and Workers may directly:

- edit code, integrate branches, run offline tests/benchmarks, and commit locally in isolated branches/worktrees;
- inspect local data and run exposed DEV (`[2021-12-01, 2026-05-01) UTC`) backtests, fits, and diagnostics.

## Execution hygiene

- **Preserve honest history:** Never erase negative results, closed identities, or legacy trial accounting (`M_global=34`, `M_2.0=1`, R2.1 ledger). Preserve unrelated dirty/untracked files and use disjoint worktrees for parallel writers.
- **Host protection (8 GB WSL):** Run heavy regressions, benchmarks, or DEV backtests one heavy group at a time under the host-configured exclusive `flock` lock with single-threaded BLAS/OMP.
- **T3 exact baseline:** When launching a T3 thread from a local/unpublished commit, launch idle first and verify/align the clean worktree to the exact target SHA before sending the task message.
- **Remote WSL access:** Prefer native Linux access when available; otherwise use the Windows agent via `wsl.exe -d Ubuntu -u root -- bash -lc`.
- **Output:** English for repo docs, task prompts, and formal artifacts; Chinese for Owner discussion as appropriate. Keep responses direct, compact, and evidence-grounded; never fabricate test passes or private paths/URLs in public docs.
