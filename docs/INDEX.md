# QUANT Documentation Index — V3.0

**Purpose:** Single authoritative source per topic and 4-tier minimal-context loading for the Dual-Track architecture (Offline Strategy Research `Studio V1` -> `Infra 2.0` Trading). Reconciled checkpoint: 2026-12-23 (UTC+08).

## 4-tier loading architecture

| Tier | Documents | Load when |
|---|---|---|
| **1 · Startup must-read** | [AGENTS](../AGENTS.md) · [CURRENT_CONTEXT](project/CURRENT_CONTEXT.md) · [ACTIVE_QUEUE](project/ACTIVE_QUEUE.md) | Every new session (add this `INDEX` only for orientation) |
| **2 · Role & lane on-demand** | Role bootstrap below + single active lane doc ([STEP42_POST_R1_RESEARCH_PLAN](project/STEP42_POST_R1_RESEARCH_PLAN.md) for Research or [INFRA20_CONTRACTS](architecture/INFRA20_CONTRACTS.md) for Infra) + [OPERATING_CONTRACT](governance/OPERATING_CONTRACT.md) / [RESEARCH_REGISTRY](RESEARCH_REGISTRY.md) | Only when the task requires that role, lane plan/charter, routing/R5 rule, or eligibility check |
| **3 · Task-level evidence** | [PROJECT_STATE](project/PROJECT_STATE.md) (verified SHAs & structured Research Evidence Index) -> exact local `evidence/<PKG>/` files | When auditing, planning, reproducing, or referencing concrete experimental/QA artifacts |
| **4 · Historical archive** | [DECISION_LOG](project/DECISION_LOG.md) · [Archive](archive/README.md) (incl. closed R2.2 `STRATEGY_RESEARCH_2_2_BLUEPRINT`, `S2_HYBRID_ML_PLAN`, `S3_HOLDOUT_PREREGISTRATION` under `docs/archive/legacy/project/`) | Never default context; provenance lookup only |

## Active role bootstraps (stateless — 5 canonical roles)

| Role | Runtime / Model | Primary responsibility | Bootstrap |
|---|---|---|---|
| **Neon Local** | Local T3 `AGY` `gemini-4-neon` (`xhigh`) | Primary Local Controller — Dual-Track orchestration, doc sync, direct checks, Codex/Astra QA | [NEON_LOCAL](prompts/bootstrap/NEON_LOCAL.md) |
| **Astra Local** | Local Codex `gpt-6.3-astra` | Principal Architect — periodic audits, planning, design, AGY/Gemini opposite-family QA | [ASTRA_LOCAL](prompts/bootstrap/ASTRA_LOCAL.md) |
| **Neon WEB** | Gemini 4 Neon WEB | Unified Web/Mobile Controller — Strategy Research (`Studio V1`) & Infrastructure (`Infra 2.0`), light direct ops & remote T3 dispatch | [NEON_WEB](prompts/bootstrap/NEON_WEB.md) |
| **Sol WEB** | ChatGPT GPT-6.2 Sol WEB | Optional Web/Mobile Controller — Strategy Research or Infrastructure, same scope as `Neon WEB` | [SOL_WEB](prompts/bootstrap/SOL_WEB.md) |
| **Neon Windows** | Gemini 4 Neon Windows | Optional Dual-Track Controller via local Bridge | [NEON_WINDOWS](prompts/bootstrap/NEON_WINDOWS.md) |

## Authority map (single source of truth)

| Topic | Canonical file | Control rule |
|---|---|---|
| Entry policy & hard boundaries | [AGENTS](../AGENTS.md) | Compact boundary lock; operational rules live in `OPERATING_CONTRACT` |
| Compact live snapshot | [CURRENT_CONTEXT](project/CURRENT_CONTEXT.md) | 6 active pins, Dual-Track state, and immutable counters; derived from canonical sources |
| Live work queue | [ACTIVE_QUEUE](project/ACTIVE_QUEUE.md) | Sole Dual-Track active task queue; grants no hard-boundary actions |
| Verified state & evidence index | [PROJECT_STATE](project/PROJECT_STATE.md) | Sole registry of verified commits, QA verdicts, findings, open defects, reusable assets & `evidence/` paths |
| Governance, roles, routing & R5 | [OPERATING_CONTRACT](governance/OPERATING_CONTRACT.md) | Sole source for role topology, T3 standalone dispatch, exact-base alignment, R5 `flock`, `studio` `workers=1`, 3-tier capital & QA rules |
| Active Strategy Research charter & plan | [STEP42_POST_R1_RESEARCH_PLAN](project/STEP42_POST_R1_RESEARCH_PLAN.md) | Sole active research charter & execution plan (`Studio V1`, `$5,000 / $1,000 / $500` tiers, `R0–R8`, L1/L2/L3 invariants) |
| Research eligibility & ledger | [RESEARCH_REGISTRY](RESEARCH_REGISTRY.md) | Sole eligibility authority (`configs/research_registry.json`) & immutable trial accounting |
| Infrastructure 2.0 contracts | [INFRA20_CONTRACTS](architecture/INFRA20_CONTRACTS.md) | Gate G0 API/SSE, Terminal, `ntfy`/UnifiedPush, AI Option C-lite, `TRADE-02` sim, `StrategyPluginV2` |
| Dual-Track system architecture | [SYSTEM_OVERVIEW](architecture/SYSTEM_OVERVIEW.md) | Offline `Studio V1` plane, pure-stdlib 3-package Core + `apps/` plane, `studio.export` bridge, 9+2 SQLite topology |
| Product roadmap | [PRODUCT_ROADMAP](project/PRODUCT_ROADMAP.md) | V3.0 Dual-Track product direction & 4-phase execution plan; no live/Holdout grant |
| Decision history | [DECISION_LOG](project/DECISION_LOG.md) | Append-only audit trail; never rewrite past entries |

## Status vocabulary

`IMPLEMENTED` (code exists) · `WORKER_DELIVERED` (unverified worker output) · `VERIFIED_CORROBORATED_SAME_FAMILY` (same-family offline reproduction) · `ACCEPTED_OFFLINE` / `ACCEPT_WITH_ADVISORIES` (opposite-family offline QA) · `PARTIAL_HOLD` / `HOLD` (blocking defect or unresolved prerequisite) · `INCONCLUSIVE` · `NOT_READY` · `LOCKED / DISABLED / DEFAULT_OFF`.
