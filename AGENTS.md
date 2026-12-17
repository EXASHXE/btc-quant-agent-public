# Agent Entry Policy

QUANT is a personal, local, noncommercial quantitative research and decision-support system. `main` owns runtime/application contracts; `research/foundation` owns offline `quant_research`. Optimize for real outcomes, first-principles clarity, and fast execution — zero defensive ceremony.

## Startup (minimal critical input)

1. Read `docs/INDEX.md`, `docs/project/CURRENT_CONTEXT.md`, and `docs/project/ACTIVE_QUEUE.md`.
2. Load only the role bootstrap and active lane doc required for the current task (`INFRA20_CONTRACTS.md` for Infra 2.0; `STRATEGY_RESEARCH_2_2_BLUEPRINT.md` + `S2_HYBRID_ML_PLAN.md` for Research 2.2).
3. Load `OPERATING_CONTRACT.md`, `PROJECT_STATE.md`, `RESEARCH_REGISTRY.md`, `DECISION_LOG.md`, or target source/evidence files strictly on demand. Never read `docs/archive/` by default.

## Active role topology

- **Neon Local** (`AGY gemini-4-neon xhigh`, local T3): Primary Local Controller for Infrastructure and Strategy Research, direct local execution/doc maintenance, T3 orchestration, and opposite-family QA of Codex/Astra work.
- **Astra Local** (`Codex gpt-6.3-astra`, local T3): Architect for periodic project audits, planning, design, and opposite-family review of Gemini/AGY major work.
- **Neon WEB Infra** / **Neon WEB Research** (`Gemini 4 Neon WEB`): Optional Web/mobile Controllers for lightweight discussion, design review, or remote dispatch.
- **T3 Local Workers**: Execute bounded implementation, tests, benchmarks, and DEV runs. **Primary worker: AGY Neon** (`AGY-A` first). Delegate execution to **Astra** only for extreme-difficulty tasks or on explicit Owner request.

## Four hard boundaries (explicit Owner confirmation required)

1. **Sealed Holdout & Promotion:** `>= 2026-05-01 UTC` stays locked and unread; no strategy or Registry promotion without explicit Owner approval.
2. **Live Trading, Live Providers & Production Runtime:** `TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`; no live orders, live provider activations, or production service/release changes without explicit Owner instruction.
3. **Private Credentials & Account Data:** Never expose, stage, or log secrets, keys, tokens, or private identifiers; Layer 2 private reads stay default-locked absent explicit instruction.
4. **External Publication:** No `git push` or public publishing without explicit Owner instruction.

## Default-allow local offline R&D & execution discipline

Outside the four hard boundaries, **Owner direction in chat is full authorization** — no grant JSONs, multi-stage approval forms, or artificial safety gates. Edit code, integrate locally, run offline tests/benchmarks, and run exposed DEV (`< 2026-05-01 UTC`) studies directly.

- **First-principles I/O:** Read only critical data; deliver rational, objective, incisive conclusions first. Strip filler and over-defensive caveats. Distinguish observed/reproduced facts from worker-reported claims.
- **Honest lineage:** Preserve negative results, closed identities, and immutable trial accounting (`M_global=34`, `M_2.0=1`, R2.1 ledger `seq 2-313`). Preserve unrelated dirty/untracked files and use disjoint worktrees.
- **Host & T3 hygiene:** Serialize heavy jobs across threads on the 8 GB WSL host under the shared exclusive `flock` lock; inside a single locked job, bounded intra-task multiprocessing (`3–6` workers, memory-capped as `min(6, max(1, (MemAvailable_MiB - 1536) // 700))`) is allowed with per-worker single-thread BLAS/OMP. Launch T3 threads idle first and align worktree `HEAD` to the exact target SHA before sending tasks.
- **Language:** English for repo docs, task prompts, and formal receipts; Chinese for Owner discussion when natural. Never commit secrets, host-specific absolute paths, or private T3 URLs.
