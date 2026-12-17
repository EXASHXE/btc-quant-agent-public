# QUANT Documentation Index — V2.1

**Purpose:** Single authoritative source per topic; strict minimal-context loading. Reconciled checkpoint: 2026-12-18 (UTC+08).

## Startup path (load only what the task needs)

| Order | Document | Read when |
|---|---|---|
| 1 | [Agent entry policy](../AGENTS.md) | Every new session |
| 2 | [Current context](project/CURRENT_CONTEXT.md) | Every new session — compact pins & active state |
| 3 | [Active queue](project/ACTIVE_QUEUE.md) | Every new session — live tasks & next actions |
| 4 | [Role bootstrap](#active-role-bootstraps) | Match your exact active role |
| 5 | [Operating contract](governance/OPERATING_CONTRACT.md) | Boundaries, routing, T3 worktrees, R5 host lock, or QA rules |
| 6 | Domain doc | Only the active lane doc below; never load unrelated lanes or `docs/archive/` |

## Active role bootstraps

| Role | Runtime / Model | Primary responsibility | Bootstrap |
|---|---|---|---|
| **Neon Local** | Local T3 `AGY` `gemini-4-neon` (`xhigh`) | Primary Local Controller — Infra & Research orchestration, doc sync, direct local checks, Codex/Astra QA | [NEON_LOCAL](prompts/bootstrap/NEON_LOCAL.md) |
| **Astra Local** | Local Codex `gpt-6.3-astra` | Architect — periodic audits, planning, design, AGY/Gemini QA | [ASTRA_LOCAL](prompts/bootstrap/ASTRA_LOCAL.md) |
| **Neon WEB Infra** | Gemini 4 Neon WEB | Optional Web/Mobile Infrastructure Controller — UI/UX, API/SSE, Terminal, remote dispatch | [NEON_WEB](prompts/bootstrap/NEON_WEB.md) |
| **Neon WEB Research** | Gemini 4 Neon WEB | Optional Web/Mobile Research Controller — hypotheses, attribution, remote dispatch | [NEON_WEB_RESEARCH](prompts/bootstrap/NEON_WEB_RESEARCH.md) |
| **T3 Worker** | Local T3 (`AGY Neon` primary; `Astra` extreme-difficulty / Owner-explicit) | Bounded local code, tests, benchmarks, and DEV runs | [ENGINEERING_WORKER](prompts/bootstrap/ENGINEERING_WORKER.md) |

## Lane reading paths

| Lane | Read first | Use for |
|---|---|---|
| **Infrastructure 2.0** | [INFRA20_CONTRACTS](architecture/INFRA20_CONTRACTS.md) and [PRODUCT_ROADMAP](project/PRODUCT_ROADMAP.md) | Gate G0 API/SSE, Terminal, `ntfy` push, AI Option C-lite, `TRADE-02` simulation, `StrategyPluginV2`, Android cutover |
| **Research 2.2** | [STRATEGY_RESEARCH_2_2_BLUEPRINT](project/STRATEGY_RESEARCH_2_2_BLUEPRINT.md), [S2_HYBRID_ML_PLAN](project/S2_HYBRID_ML_PLAN.md), and [RESEARCH_REGISTRY](RESEARCH_REGISTRY.md) | Scientific charter, V2.1 dual-track parallel R&D + execution/shadow lab roadmap, eligibility and trial accounting |
| **Current runtime** | [SYSTEM_OVERVIEW](architecture/SYSTEM_OVERVIEW.md) | Deployed 4-package Core Base, module inventory, 3-layer API, 9-domain SQLite topology, frozen B2/Hermes fallback |

## Authority map

| Domain | Canonical file | Control rule |
|---|---|---|
| Compact snapshot | [CURRENT_CONTEXT](project/CURRENT_CONTEXT.md) | Derived summary; canonical sources override if any conflict |
| Live tasks | [ACTIVE_QUEUE](project/ACTIVE_QUEUE.md) | Sole live queue; does not grant hard-boundary actions |
| Verified state & evidence | [PROJECT_STATE](project/PROJECT_STATE.md) | Exact SHAs, QA verdicts, accepted scope, and limitations |
| Governance, roles & routing | [OPERATING_CONTRACT](governance/OPERATING_CONTRACT.md) | Four hard boundaries, local-first role topology (`Neon Local` + `Astra Local`), AGY Neon/Astra routing, R5 lock, proportionate QA |
| Product baseline | [PRODUCT_ROADMAP](project/PRODUCT_ROADMAP.md) | Owner product decisions; no execution/live grant |
| Research eligibility | [RESEARCH_REGISTRY](RESEARCH_REGISTRY.md) | Sole eligibility authority (`configs/research_registry.json`) |
| Decision history | [DECISION_LOG](project/DECISION_LOG.md) | Append-only audit trail; never rewrite past entries |
| Historical archive | [Archive index](archive/README.md) | Superseded docs (`Sol WEB`, old governance/architecture overlays, R2.1); never default context |

## Status vocabulary

`IMPLEMENTED` = code exists; `ACCEPTED_OFFLINE` = verified offline only; `VERIFIED_CORROBORATED_SAME_FAMILY` = same-family reproduced offline check; `PARTIAL_ACCEPTANCE` = scoped subset accepted; `WORKER_DELIVERED` = unverified worker output; `HOLD` = prerequisite/integrity failure; `INCONCLUSIVE` = neither positive nor negative efficacy proven; `LOCKED / DISABLED / DEFAULT_OFF` = intentionally unavailable.
