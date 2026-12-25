# QUANT Documentation Index — V3.1

**Purpose:** Single authoritative source per topic and 4-tier minimal-context loading for the Dual-Track architecture (Offline Strategy Research `Studio V1` -> `Infra 2.0` Trading). Reconciled checkpoint: `2026-12-25 (UTC+08)`.

## 4-tier loading architecture

| Tier | Documents | Load when |
|---|---|---|
| **1 · Startup must-read** | [AGENTS](../AGENTS.md) · [CURRENT_CONTEXT](project/CURRENT_CONTEXT.md) · [ACTIVE_QUEUE](project/ACTIVE_QUEUE.md) | Every new session (load this `INDEX` on demand for orientation) |
| **2 · Role & lane on-demand** | Role bootstrap below + target lane doc ([STEP42_POST_R1_RESEARCH_PLAN](project/STEP42_POST_R1_RESEARCH_PLAN.md) or [INFRA20_CONTRACTS](architecture/INFRA20_CONTRACTS.md)) + [OPERATING_CONTRACT](governance/OPERATING_CONTRACT.md) / [RESEARCH_REGISTRY](RESEARCH_REGISTRY.md) | Only when the task requires that role, lane contract, routing/R5 rule, or eligibility check |
| **3 · Task-level evidence** | [PROJECT_STATE](project/PROJECT_STATE.md) (verified SHAs, QA verdicts & evidence registry) -> exact local `evidence/<PKG>/` files | When auditing, reproducing, or referencing concrete experimental/QA artifacts |
| **4 · Historical archive** | [DECISION_LOG](project/DECISION_LOG.md) · [Archive](archive/README.md) | Never default context; provenance lookup only |

## Active role bootstraps (stateless — 5 canonical roles)

| Role | Runtime / Model | Primary responsibility | Bootstrap |
|---|---|---|---|
| **Neon Local** | Local T3 `AGY` `gemini-4-neon` (`xhigh`) | Primary Local Controller — Dual-Track execution, doc sync, direct checks, Codex/Astra QA | [NEON_LOCAL](prompts/bootstrap/NEON_LOCAL.md) |
| **Astra Local** | Local Codex `gpt-6.3-astra` | Principal Architect — periodic audits, design, AGY/Gemini opposite-family QA | [ASTRA_LOCAL](prompts/bootstrap/ASTRA_LOCAL.md) |
| **Neon WEB** | Gemini 4 Neon WEB | Unified Web/Mobile Controller — Research & Infra light direct ops and remote T3 dispatch | [NEON_WEB](prompts/bootstrap/NEON_WEB.md) |
| **Sol WEB** | ChatGPT GPT-6.2 Sol WEB | Optional Web/Mobile Controller — same Dual-Track scope as `Neon WEB` | [SOL_WEB](prompts/bootstrap/SOL_WEB.md) |
| **Neon Windows** | Gemini 4 Neon Windows | Optional Dual-Track Controller via local Bridge V4.1 | [NEON_WINDOWS](prompts/bootstrap/NEON_WINDOWS.md) |

## Authority map (single source of truth)

| Topic | Canonical file | Control rule |
|---|---|---|
| Entry policy & hard boundaries | [AGENTS](../AGENTS.md) | Compact boundary lock; operational rules live in `OPERATING_CONTRACT` |
| Compact live snapshot | [CURRENT_CONTEXT](project/CURRENT_CONTEXT.md) | Active pins, Dual-Track state & immutable counters |
| Live work queue | [ACTIVE_QUEUE](project/ACTIVE_QUEUE.md) | Open Dual-Track tasks only; grants no hard-boundary actions |
| Verified state & evidence index | [PROJECT_STATE](project/PROJECT_STATE.md) | Verified commits, QA verdicts, open findings, closed lineage & `evidence/` index |
| Governance, roles, routing & R5 | [OPERATING_CONTRACT](governance/OPERATING_CONTRACT.md) | Role topology, T3 dispatch, exact-base alignment, R5 `flock`, `spawn + mmap` & QA rules |
| Active Strategy Research charter | [STEP42_POST_R1_RESEARCH_PLAN](project/STEP42_POST_R1_RESEARCH_PLAN.md) | Scientific invariants, 3-tier capital, 6 anti-overfitting rules, S1-S4 policy & current stage |
| Research eligibility & ledger | [RESEARCH_REGISTRY](RESEARCH_REGISTRY.md) | Machine-readable eligibility (`configs/research_registry.json`) & immutable trial counters |
| Infrastructure 2.0 contracts | [INFRA20_CONTRACTS](architecture/INFRA20_CONTRACTS.md) | REST/SSE, SQLite, `ntfy`/UnifiedPush, Terminal, AI C-lite, `execution_kernel`, `StrategyPluginV2`, `J1-J5` |
| Dual-Track system architecture | [SYSTEM_OVERVIEW](architecture/SYSTEM_OVERVIEW.md) | Offline `Studio V1` plane, pure-stdlib 3-package Core + `apps/`, `studio.export` bridge, 9+2 SQLite |
| Product roadmap | [PRODUCT_ROADMAP](project/PRODUCT_ROADMAP.md) | Dual-Track product direction & 4-phase execution status |
| Decision history | [DECISION_LOG](project/DECISION_LOG.md) | Append-only audit trail; never rewrite past entries |

## Status vocabulary

`IMPLEMENTED` · `WORKER_DELIVERED` · `REPRODUCED_OFFLINE` · `ACCEPTED_OFFLINE` / `ACCEPT_WITH_ADVISORIES` (opposite-family QA) · `HOLD` · `INCONCLUSIVE` · `LOCKED / DISABLED`.
