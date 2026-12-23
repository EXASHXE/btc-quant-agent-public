# QUANT Documentation Index — V2.2

**Purpose:** Single authoritative source per topic and 4-tier minimal-context loading. Reconciled checkpoint: 2026-12-20 (UTC+08).

## 4-tier loading architecture

| Tier | Documents | Load when |
|---|---|---|
| **1 · Startup must-read** | [AGENTS](../AGENTS.md) · [CURRENT_CONTEXT](project/CURRENT_CONTEXT.md) · [ACTIVE_QUEUE](project/ACTIVE_QUEUE.md) | Every new session (add this `INDEX` only for orientation) |
| **2 · Role & lane on-demand** | Role bootstrap below + single active lane doc ([S2_HYBRID_ML_PLAN](project/S2_HYBRID_ML_PLAN.md) or [INFRA20_CONTRACTS](architecture/INFRA20_CONTRACTS.md)) + [OPERATING_CONTRACT](governance/OPERATING_CONTRACT.md) / [STRATEGY_RESEARCH_2_2_BLUEPRINT](project/STRATEGY_RESEARCH_2_2_BLUEPRINT.md) / [RESEARCH_REGISTRY](RESEARCH_REGISTRY.md) | Only when the task requires that role, lane plan, scientific charter, routing/R5 rule, or eligibility check |
| **3 · Task-level evidence** | [PROJECT_STATE](project/PROJECT_STATE.md) (verified SHAs & structured Research Evidence Index) -> exact local `evidence/<PKG>/` files | When auditing, planning, reproducing, or referencing concrete experimental/QA artifacts |
| **4 · Historical archive** | [DECISION_LOG](project/DECISION_LOG.md) · [Archive](archive/README.md) | Never default context; provenance lookup only |

## Active role bootstraps (stateless — no project progress inside)

| Role | Runtime / Model | Primary responsibility | Bootstrap |
|---|---|---|---|
| **Neon Local** | Local T3 `AGY` `gemini-4-neon` (`xhigh`) | Primary Local Controller — orchestration, doc sync, direct checks, Codex/Astra QA | [NEON_LOCAL](prompts/bootstrap/NEON_LOCAL.md) |
| **Astra Local** | Local Codex `gpt-6.3-astra` | Architect — audits, planning, design, AGY/Gemini opposite-family QA | [ASTRA_LOCAL](prompts/bootstrap/ASTRA_LOCAL.md) |
| **Neon Windows** | Gemini 4 Neon Windows app | Local-first Controller covering infrastructure and strategy research | [NEON_WINDOWS](prompts/bootstrap/NEON_WINDOWS.md) |
| **Neon WEB Infra** | Gemini 4 Neon WEB | Optional Web/Mobile Infra Controller — UI/UX, API/SSE, Terminal, remote dispatch | [NEON_WEB](prompts/bootstrap/NEON_WEB.md) |
| **Neon WEB Research** | Gemini 4 Neon WEB | Optional Web/Mobile Research Controller — hypotheses, attribution, remote dispatch | [NEON_WEB_RESEARCH](prompts/bootstrap/NEON_WEB_RESEARCH.md) |
| **Sol WEB** | ChatGPT GPT-6.2 Sol WEB | Optional Web/Mobile Controller — infrastructure or strategy research, same scope as the matching Neon WEB role | [SOL_WEB](prompts/bootstrap/SOL_WEB.md) |
| **T3 Worker** | Local T3 (`AGY Neon` primary; `Astra` extreme-difficulty / Owner-explicit) | Bounded local code, tests, benchmarks, and DEV runs | [ENGINEERING_WORKER](prompts/bootstrap/ENGINEERING_WORKER.md) |

## Authority map (single source of truth)

| Topic | Canonical file | Control rule |
|---|---|---|
| Entry policy & hard boundaries | [AGENTS](../AGENTS.md) | Compact boundary lock; operational rules live in `OPERATING_CONTRACT` |
| Compact live snapshot | [CURRENT_CONTEXT](project/CURRENT_CONTEXT.md) | Current SHAs, frozen candidate, and top-level status; derived from canonical sources |
| Live work queue | [ACTIVE_QUEUE](project/ACTIVE_QUEUE.md) | Sole active task queue & three-line planning handoff; grants no boundary actions |
| Verified state & evidence index | [PROJECT_STATE](project/PROJECT_STATE.md) | Sole registry of verified commits, QA verdicts, findings, open defects, reusable assets & `evidence/` paths |
| Governance, roles, routing & R5 | [OPERATING_CONTRACT](governance/OPERATING_CONTRACT.md) | Sole source for role topology, T3 standalone dispatch, exact-base alignment, R5 `flock`/worker cap & QA rules |
| Strategy Research 2.2 charter | [STRATEGY_RESEARCH_2_2_BLUEPRINT](project/STRATEGY_RESEARCH_2_2_BLUEPRINT.md) | V1.2 scientific charter (causal execution, L1/L2/L3 separation, ambiguity, S3 confirmation) |
| Strategy Research 2.2 active plan | [S2_HYBRID_ML_PLAN](project/S2_HYBRID_ML_PLAN.md) | Post-W2 QA three-line parallel planning entry (Lines A / B / C) |
| Step 4.2 Post-R1 research plan | [STEP42_POST_R1_RESEARCH_PLAN](project/STEP42_POST_R1_RESEARCH_PLAN.md) | Astra-approved Post-R1 plan (`R0–R8`, single-asset & `6h–3d` elevation, Tiers 1–4, L2 shift-left) |
| One-shot S3 Holdout protocol | [S3_HOLDOUT_PREREGISTRATION](project/S3_HOLDOUT_PREREGISTRATION.md) | Sealed pre-reveal contract (`PREREG-R22-S3-HOLDOUT-V1.0`; do not modify sealed hash) |
| Research eligibility & ledger | [RESEARCH_REGISTRY](RESEARCH_REGISTRY.md) | Sole eligibility authority (`configs/research_registry.json`) & immutable trial accounting |
| Infrastructure 2.0 contracts | [INFRA20_CONTRACTS](architecture/INFRA20_CONTRACTS.md) | Gate G0 API/SSE, Terminal, `ntfy`, AI Option C-lite, `TRADE-02` sim, `StrategyPluginV2` |
| Deployed runtime topology | [SYSTEM_OVERVIEW](architecture/SYSTEM_OVERVIEW.md) | 4-package Core Base, 3-layer API, 9-domain SQLite layout, offline research boundary |
| Product baseline | [PRODUCT_ROADMAP](project/PRODUCT_ROADMAP.md) | Owner product decisions & priority tracks; no execution/live grant |
| Decision history | [DECISION_LOG](project/DECISION_LOG.md) | Append-only audit trail; never rewrite past entries |

## Status vocabulary

`IMPLEMENTED` (code exists) · `WORKER_DELIVERED` (unverified worker output) · `VERIFIED_CORROBORATED_SAME_FAMILY` (same-family offline reproduction) · `ACCEPTED_OFFLINE` / `ACCEPT_WITH_ADVISORIES` (opposite-family offline QA) · `PARTIAL_HOLD` / `HOLD` (blocking defect or unresolved prerequisite) · `INCONCLUSIVE` · `NOT_READY` · `LOCKED / DISABLED / DEFAULT_OFF`.
