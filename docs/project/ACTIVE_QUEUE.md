# QUANT — Active Queue

**As of 2026-12-18 (UTC+08).** Sole live queue. Closed V1.5, V2.0, and V2.1 Wave 1/2 packages are indexed in [PROJECT_STATE](PROJECT_STATE.md); retired Feishu/V6/Hermes items are excluded.

## Strategy Research 2.2 · Next-Stage Three-Line Parallel Prep

Planning brief: [S2_HYBRID_ML_PLAN](S2_HYBRID_ML_PLAN.md) · Evidence index: [PROJECT_STATE](PROJECT_STATE.md) · Charter: [STRATEGY_RESEARCH_2_2_BLUEPRINT](STRATEGY_RESEARCH_2_2_BLUEPRINT.md)

| Track / Item | Current Pin / Evidence | Status | Next action |
|---|---|---|---|
| **Global Planning (`Astra Local`)** | `QA-R22-V21-WAVE2-ASTRA` (`evidence/QA-R22-V21-ASTRA-20261218/`) | `READY_FOR_PLANNING` | Produce concrete task contracts, parameters, and sequencing for Lines A, B, and C below |
| **Line A · Execution Lab Safety Fix & Acceptance** | `fix/v21-exec-lab-safety-20261218 @ 6a58c34` (`evidence/PKG-V21-EXEC-LAB-SAFETY-FIX-20261218/`) | `WORKER_DELIVERED` | Run `Astra Local` opposite-family QA on `6a58c34` (parent `87fc699`) to verify closure of `P0-EXEC-01..04` and `P1-EXEC-01..02` before lifting `HOLD` |
| **Line B · Distillation Entry/Exit, Multi-Horizon X3 & Joint Replay** | `PILOT-R22-V21-A-AI-FILTER-20261218` · `80827d2` · `20e8a40` | `PLANNING_READY` | `Astra Local` to scope exact 5m Decimal shared-margin validation of distilled entry/exit enhancements, multi-horizon `X3` exit alternatives, and `ATR4H%`-stripped blinding rules |
| **Line C · Causal Maker, Execution Economics, Daily-Loss & Account Risk** | `80827d2` · `QA-R22-V21-WAVE2-ASTRA` (`HOLD_EXEC_MICRO`) | `PLANNING_READY` | `Astra Local` to scope causal Maker-exit retest/optimization (`P1-MICRO-01`), multi-factor stress (`P1-STRESS-01`), coupled `3.5%` daily-loss replay, and small-account (`500/800/1,000 USDT`) portfolio feasibility |
| **W1 QA Repair Hygiene (`V21-W1-QA-FIX`)** | `fix/r22-v21-a-qa-20261218 @ 20e8a40` · `fix/r22-v21-b-qa-20261218 @ 2f4b89b` | `LOCAL_UNSEALED` | Resolve B verification script `KeyError: 'modes'`, seal artifacts if reused in Line B/C, and perform exact-head QA without reopening closed Sleeve B strategy search |

## Infrastructure 2.0 (Gate G0 -> Android Terminal Cutover)

Contracts: [INFRA20_CONTRACTS](../architecture/INFRA20_CONTRACTS.md) · Product baseline: [PRODUCT_ROADMAP](PRODUCT_ROADMAP.md)

| Workstream | Current Pin | Status | Next action |
|---|---|---|---|
| Phase I-1 · `apps/quant_api` | `b241a22` (on `5488078`) | `WORKER_DELIVERED` | Offline QA (`Neon` / `Astra Local`); verify API/SSE/`ntfy` contracts & read-only projections |
| Phase I-1 · `apps/terminal` | `88520e3` (on `5488078`) | `WORKER_DELIVERED` | Integrate offline with `apps/quant_api` (`AGY Neon`); verify real-account coverage |
| UI Lab R4.2 (Daybreak / Ouroboros) | Local preview | `LOCAL_PREVIEW` | Verify visually on physical Android and port approved tokens into WP-2 `apps/terminal` |
| Phase I-2..I-4 (AI C-lite, `TRADE-02` Sim, `StrategyPluginV2`, Android APK) | — | `PLANNED` | Dispatch sequentially to `AGY Neon` after Phase I-1 integration; archive `quant_agent_bridge` upon Owner-approved cutover |
| Core Base C03 Hygiene | `5488078` | `MERGED_LOCAL_AND_GITHUB` | Confirm hosted CI green; no live deployment without Owner approval |

## Execution rules

Follow [OPERATING_CONTRACT](../governance/OPERATING_CONTRACT.md) for standalone T3 dispatch, exact-base worktree alignment, `AGY Neon` primary / `Astra` escalated routing, R5 host `flock` + memory-capped `3-6` intra-task multiprocessing, and the four hard boundaries.
