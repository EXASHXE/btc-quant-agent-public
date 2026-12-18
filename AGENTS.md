# Agent Entry Policy

QUANT is a personal, local, noncommercial quantitative research and decision-support system. `main` owns runtime/application contracts; `research/foundation` owns offline `quant_research`; `docs/engineering` owns canonical documentation. Optimize for first-principles clarity, real outcomes, and minimal context — zero defensive ceremony.

## Loading path (4 tiers)

1. **Startup must-read:** `AGENTS.md`, [CURRENT_CONTEXT](docs/project/CURRENT_CONTEXT.md), [ACTIVE_QUEUE](docs/project/ACTIVE_QUEUE.md), and [INDEX](docs/INDEX.md) (orientation).
2. **Role & lane on-demand:** Matching role bootstrap plus the single active lane doc ([S2_HYBRID_ML_PLAN](docs/project/S2_HYBRID_ML_PLAN.md) for Research 2.2; [INFRA20_CONTRACTS](docs/architecture/INFRA20_CONTRACTS.md) for Infra 2.0). Load [OPERATING_CONTRACT](docs/governance/OPERATING_CONTRACT.md), [STRATEGY_RESEARCH_2_2_BLUEPRINT](docs/project/STRATEGY_RESEARCH_2_2_BLUEPRINT.md), or [RESEARCH_REGISTRY](docs/RESEARCH_REGISTRY.md) only when governance, charter, or eligibility applies.
3. **Task-level evidence:** [PROJECT_STATE](docs/project/PROJECT_STATE.md) (authoritative evidence index & SHAs) -> specific `evidence/<PKG>/` bundle (`SUMMARY.md`, `manifest.json`, QA receipt).
4. **Historical archive (never default):** `docs/archive/` and [DECISION_LOG](docs/project/DECISION_LOG.md).

## Four hard boundaries (explicit Owner confirmation required)

1. **Sealed Holdout & Promotion:** `>= 2026-05-01 UTC` stays locked and unread; no strategy or Registry promotion without explicit Owner approval.
2. **Live Trading, Live Providers & Production Runtime:** `TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`; no live orders, live provider activations, or production service/release changes without explicit Owner instruction.
3. **Private Credentials & Account Data:** Never expose, stage, or log secrets, keys, tokens, or private identifiers; Layer 2 private reads stay default-locked absent explicit instruction.
4. **External Publication:** No `git push` or public publishing without explicit Owner instruction.

## Default-allow offline R&D & operating rules

Outside the four hard boundaries, **Owner direction in chat is full authorization** — zero grant JSONs, multi-stage approval forms, or invented safety gates. Edit code, integrate locally, run offline tests/benchmarks, and execute exposed DEV (`< 2026-05-01 UTC`) studies directly.

- **Roles, routing, T3 standalone dispatch, R5 host `flock` & QA:** Governed solely by [OPERATING_CONTRACT](docs/governance/OPERATING_CONTRACT.md) (`Neon Local` primary controller; `Astra Local` architect/auditor; `AGY Neon` primary worker; `Astra` extreme-difficulty or Owner-explicit).
- **Evidence & lineage:** Distinguish directly observed/reproduced facts from worker-reported claims. Preserve negative results, closed identities, and immutable trial accounting (`M_global=34`, `M_2.0=1`, R2.1 `seq 2-313`, `M_v21`).
- **Language & safety:** English for repo docs, task prompts, and formal receipts; Chinese for Owner discussion when natural. Never commit secrets, host-specific absolute paths, or private T3 URLs.
