# Agent Entry Policy

QUANT is a personal, local, noncommercial quantitative research and automated trading system organized as a Dual-Track architecture: `main` owns the pure-stdlib Core Base, `quant_research.studio` owns offline strategy research, `Infra 2.0` (`apps/quant_api`, `apps/terminal`, converged runtime) owns trading infrastructure, and `docs/engineering` owns canonical documentation. Live pins and exact SHAs live solely in [CURRENT_CONTEXT](docs/project/CURRENT_CONTEXT.md).

## Loading path (4 tiers)

1. **Startup must-read:** `AGENTS.md`, [CURRENT_CONTEXT](docs/project/CURRENT_CONTEXT.md), and [ACTIVE_QUEUE](docs/project/ACTIVE_QUEUE.md) (add [INDEX](docs/INDEX.md) only when orienting).
2. **Role & lane on-demand:** Matching role bootstrap + target lane doc ([STEP42_POST_R1_RESEARCH_PLAN](docs/project/STEP42_POST_R1_RESEARCH_PLAN.md) or [INFRA20_CONTRACTS](docs/architecture/INFRA20_CONTRACTS.md)). Load [OPERATING_CONTRACT](docs/governance/OPERATING_CONTRACT.md) or [RESEARCH_REGISTRY](docs/RESEARCH_REGISTRY.md) only when routing, R5, QA, or eligibility rules apply.
3. **Task-level evidence:** [PROJECT_STATE](docs/project/PROJECT_STATE.md) (verified SHAs, QA verdicts & evidence index) -> target `evidence/<PKG>/` bundle.
4. **Historical archive (never default):** `docs/archive/` and [DECISION_LOG](docs/project/DECISION_LOG.md).

## Four hard boundaries (explicit Owner confirmation required)

1. **Sealed Holdout & Promotion:** `>= 2026-05-01 UTC` stays locked and unread; no strategy or Registry promotion without explicit Owner approval.
2. **Live Trading, Live Providers & Production Runtime:** `TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`; no live orders, live provider activations, or production service/release changes without explicit Owner instruction.
3. **Private Credentials & Account Data:** Never expose, stage, or log secrets, keys, tokens, or private identifiers; Layer 2 private reads stay default-locked absent explicit instruction.
4. **External Publication:** No `git push` or public publishing without explicit Owner instruction.

## Default-allow offline R&D & core discipline

Outside the four hard boundaries, **Owner direction in chat is full authorization** — zero grant JSONs, multi-stage approval forms, or invented safety gates. Edit code, integrate locally, run offline tests/benchmarks, and execute exposed DEV (`< 2026-05-01 UTC`) studies directly.

- **Governance & routing:** Roles, tiered AGY/Astra routing, zero-T3-quota fallback, R5 `flock`, and stage-QA isolation live solely in [OPERATING_CONTRACT](docs/governance/OPERATING_CONTRACT.md).
- **Evidence & lineage:** Separate `DIRECTLY_INSPECTED` / `REPRODUCED_OFFLINE` from `WORKER_REPORTED` / `INFERRED`. Preserve negative results, closed identities, and immutable counters (`M_global=34`, `M_2.0=1`, R2.1 `seq 2-313`, `M_v21=16/18`, `ABC=137`).
- **Language & safety:** English for repo docs, task prompts, and formal receipts; Chinese for Owner discussion when natural. Never commit secrets, host-specific absolute paths, or private T3 URLs (`scripts/validate_docs.py` must pass).
