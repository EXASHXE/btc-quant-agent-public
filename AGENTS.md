# Agent Entry Policy

QUANT is a personal, local, noncommercial quantitative research and automated trading system organized as a Dual-Track architecture: `main` owns pure-stdlib Core runtime contracts, `feat/quant-studio-v1-20261223` (`quant_research.studio`) owns offline strategy research, and `docs/engineering` owns canonical documentation. Optimize for first-principles clarity, real outcomes, and minimal context — zero defensive ceremony.

## Loading path (4 tiers)

1. **Startup must-read:** `AGENTS.md`, [CURRENT_CONTEXT](docs/project/CURRENT_CONTEXT.md), [ACTIVE_QUEUE](docs/project/ACTIVE_QUEUE.md), and [INDEX](docs/INDEX.md) (orientation).
2. **Role & lane on-demand:** Matching role bootstrap plus the single active lane doc ([STEP42_POST_R1_RESEARCH_PLAN](docs/project/STEP42_POST_R1_RESEARCH_PLAN.md) for Offline Strategy Research; [INFRA20_CONTRACTS](docs/architecture/INFRA20_CONTRACTS.md) for Infra 2.0). Load [OPERATING_CONTRACT](docs/governance/OPERATING_CONTRACT.md) or [RESEARCH_REGISTRY](docs/RESEARCH_REGISTRY.md) only when governance, routing/R5, or eligibility applies.
3. **Task-level evidence:** [PROJECT_STATE](docs/project/PROJECT_STATE.md) (authoritative evidence index & SHAs) -> specific `evidence/<PKG>/` bundle (`SUMMARY.md`, `manifest.json`, QA receipt).
4. **Historical archive (never default):** `docs/archive/` (including archived R2.2 docs) and [DECISION_LOG](docs/project/DECISION_LOG.md).

## Four hard boundaries (explicit Owner confirmation required)

1. **Sealed Holdout & Promotion:** `>= 2026-05-01 UTC` stays locked and unread; no strategy or Registry promotion without explicit Owner approval.
2. **Live Trading, Live Providers & Production Runtime:** `TRADE_MODE=DISABLED`, `TRADE_API_KEY=NOT_CONFIGURED`; no live orders, live provider activations, or production service/release changes without explicit Owner instruction.
3. **Private Credentials & Account Data:** Never expose, stage, or log secrets, keys, tokens, or private identifiers; Layer 2 private reads stay default-locked absent explicit instruction.
4. **External Publication:** No `git push` or public publishing without explicit Owner instruction.

## Default-allow offline R&D & operating rules

Outside the four hard boundaries, **Owner direction in chat is full authorization** — zero grant JSONs, multi-stage approval forms, or invented safety gates. Edit code, integrate locally, run offline tests/benchmarks, and execute exposed DEV (`< 2026-05-01 UTC`) studies directly.

- **Roles, routing, T3 standalone dispatch, R5 host `flock` & QA:** Governed solely by [OPERATING_CONTRACT](docs/governance/OPERATING_CONTRACT.md) (`Neon Local` primary controller; `Astra Local` architect/auditor; unified `Neon WEB` & `Sol WEB` optional web controllers; tiered AGY workers: `gemini-helium` simple, `AGY-A gemini-pro-orchestrator-neon` or `Neon -> gemini-helium` moderate, `gemini-4-neon` core; `Astra` extreme-difficulty, opposite-family QA, or Owner-explicit). Default `studio` batch concurrency is `workers=1` (QA P2-2); standard evaluation tiers are `$5,000` primary / `$1,000` scaling / `$500` micro live-pilot.
- **Evidence & lineage:** Distinguish directly observed/reproduced facts from worker-reported claims. Preserve negative results, closed identities, and immutable trial accounting (`M_global=34`, `M_2.0=1`, R2.1 `seq 2-313`, `M_v21=16/18`, `ABC=137`).
- **Language & safety:** English for repo docs, task prompts, and formal receipts; Chinese for Owner discussion when natural. Never commit secrets, host-specific absolute paths, or private T3 URLs.
