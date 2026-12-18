# Research 2.2 · Next-Stage Three-Line Parallel Planning Brief (V2.2)

**Checkpoint · 2026-12-18 (UTC+08).** Minimal context entry for `Astra Local` global planning following `QA-R22-V21-WAVE2-ASTRA`. Scientific charter: [STRATEGY_RESEARCH_2_2_BLUEPRINT](STRATEGY_RESEARCH_2_2_BLUEPRINT.md) · Verified evidence index: [PROJECT_STATE](PROJECT_STATE.md) · Live queue: [ACTIVE_QUEUE](ACTIVE_QUEUE.md) · Eligibility: [RESEARCH_REGISTRY](../RESEARCH_REGISTRY.md).

This document defines verified starting conditions, open questions, and hard constraints for the three parallel lines. Concrete experimental parameters, gates, and worker task contracts are intentionally left to `Astra Local` global planning.

## 1. Post-W2 QA Starting Point

- **Primary frozen rule candidate (`KEEP_PRIMARY_CANDIDATE`):** `PORT_MOD_175+BATCH+SOL_SUB` (`ETH Q40:X3@24H`, `BTC Q40:X3_PROT@72H`, `SOL Q40:X3_PROT@72H`; `MOD_175`, Batch `0.875%/1.75%`, Sleeve A cap `5.25%`). Official DEV benchmark (`ADVERSE_PROXY` 10 bp/s Taker, `2023-01-01..2026-04-27`, `871` fills): **`+192.43%` return / `28.16%` MaxDD / `6.83` R/DD / `18.42 bp/s` BE**, `16/16` tested stress paths positive.
- **Strategic shift confirmed by Wave 1 & Wave 2 QA:** Traditional small-sample PnL-fitted ML (`ML-1`, `ML-2`) and 3-asset price-only medium-horizon `Sleeve B` (`B1/B2/14T`) are closed negative. Remaining value sits in three distinct lanes: (A) closing execution-engine safety blockers, (B) evaluating non-PnL-overfit distillation and multi-horizon `X3` exit improvements inside exact portfolio replay, and (C) resolving causal Maker execution reality, multi-factor stress, daily-loss coupling, and small-account risk.
- **Current release posture:** `CASH` remains incumbent; `SHADOW / SMALL LIVE = NOT_READY`; Sealed Holdout (`>= 2026-05-01 UTC`) remains untouched for final converged confirmation only; `TRADE_MODE=DISABLED`.

## 2. Three Parallel Planning Lines (Minimal Inputs & Scope)

### Line A — Execution Lab Engineering Remediation & Acceptance

- **Objective:** Close all safety, ledger-atomicity, reconciliation, risk-grant, and event-ordering blockers identified in `QA-R22-V21-WAVE2-ASTRA` (`PKG-V21-EXEC-LAB @ 87fc699`, `HOLD`) and establish a QA-accepted offline execution & shadow kernel.
- **Verified inputs:**
  - Defect spec: `evidence/QA-R22-V21-ASTRA-20261218/QA-R22-V21-WAVE2-ASTRA.md` §3 (`P0-EXEC-01..04`, `P1-EXEC-01..02`).
  - Delivered remediation candidate: `fix/v21-exec-lab-safety-20261218 @ 6a58c34` (parent `87fc699`) and `evidence/PKG-V21-EXEC-LAB-SAFETY-FIX-20261218/` (`7/7` manifest deliverables, `9/9` source hashes, `WORKER_DELIVERED`).
- **Hard constraints:** Core modules (`contracts`, `filters`, `ledger`, `state_machine`) stay 100% pure stdlib with zero network/exchange dependencies; `TRADE_MODE=DISABLED` fail-closed; synthetic demo `ExecutionLift` proves accounting/lineage plumbing only, never real execution edge.

### Line B — Distillation-Driven Entry/Exit Enhancement & Filtering, Multi-Horizon `X3` Exits & Joint Exact Replay

- **Objective:** Determine whether zero-PnL LLM prior distillation (entry grading / exit management) and/or multi-horizon `X3` / `X3_PROT` exit refinements add verifiable, right-tail-preserving net portfolio value on top of `PORT_MOD_175+BATCH+SOL_SUB` inside exact 5m Decimal shared-margin replay.
- **Verified inputs:**
  - Exploratory distillation pilot: `evidence/PILOT-R22-V21-A-AI-FILTER-20261218/` (`DISTILLATION_PLAN_AND_PROGRESS.md`, `frozen_distill_models_v1.json`, 5-model / 3-family raw verdicts, `astra_final_family_exploratory.json`, `architecture_pilot_oof.json`). Simplified 689-trade blind test showed positive lift for positive-only sizing (`ens_dual_family_50_50` `t14/t28 = +1.82/+1.88`, `4/4` years), while hard `FAIL=0` pruning failed across all models.
  - Path & exit headroom data: `evidence/PKG-R22-V21-A-WAVE1-20261218/` (`path_5m.parquet`, `checkpoints.parquet`) and local diagnostic fix `fix/r22-v21-a-qa-20261218 @ 20e8a40` (`P1-A-02/03` giveback & over-cap repair).
  - Baseline exact replay engine: `t3/sleeve-a-wave2-convergence-2 @ 80827d2`.
- **Open questions for `Astra Local`:** Blinding hygiene (mandatory removal of static `ATR4H%` fingerprint in any new blind pack), exact candidate freeze & trial accounting (`M_v21`) to avoid post-hoc model shopping across the 5 pilot models, multi-horizon `X3` exit design vs asymmetric exit/SL distillation, and joint exact 5m Decimal shared-margin replay protocol (separating untouched 689-trade slice and full 889-trade calendar).

### Line C — Causal Maker Correction & Optimization, Execution Economics, Daily-Loss Rules & Account Risk

- **Objective:** Resolve the causal Maker-exit defect (`HOLD_EXEC_MICRO`), quantify realistic blended execution economics, close multi-factor stress gaps, and evaluate coupled account-level risk controls (including daily-loss halts and small-account lot/min-notional distortion) on the frozen portfolio.
- **Verified inputs:**
  - Defect & stress audit: `evidence/QA-R22-V21-ASTRA-20261218/QA-R22-V21-WAVE2-ASTRA.md` §5–§7 (`P1-MICRO-01`: `640/647` TTL2 fills on pricing bar `k0`, `+42.97% -> +6.42%` when delayed to `>= k0+1`; `P1-STRESS-01` missing combined/ordering paths; `P2-STRESS-02/03` parity & LBYO DD).
  - Coupled daily-loss gap: `PORT_MOD_175+BATCH+SOL_SUB` ADV curve experienced `12` end-of-day drops `>= 3.5%` (worst `-8.30%`, first `2023-04-30`), whereas `EXEC-LAB` enforces a `3.5%` UTC daily-loss halt that was never coupled into strategy replay.
  - Small-account filter sensitivity: `871`-ticket check under `BTC 100 USDT` min-notional showed `4.13%` rejects at `500 USDT`, `0.69%` at `800 USDT`, `0.11%` at `1,000 USDT` (non-compounding; live venue filters remain unverified).
  - Baseline code: `80827d2` (`s2_v21_a_exec_micro.py`, `s2_v21_a_stress.py`) and `6a58c34` (once Line A clears QA).
- **Open questions for `Astra Local`:** Causal Maker order-placement/TTL/fallback design & OHLC upper/lower bounds, joint multi-factor stress & independent oracle parity scope, daily-loss halt threshold/intraday-vs-EOD trigger/recovery semantics coupled into exact portfolio replay, and compounding small-account feasibility.

## 3. Hard Guardrails & Permanently Closed Scope

- **Never resurrect without new raw independent evidence:** Full-clock native ML return regression (`H6`/`H6R2`), `X4` continuation, small-sample PnL-fitted `ML-1`/`ML-2`, hard `FAIL=0` LLM trade pruning, fixed TP caps, standalone new-HWM `DD-Throttle`, `P1` 1D filter, 3-asset price-only `Sleeve B` (`B1/B2/14T`), ETH `M2_FADE_REJ`, SOL bare `X3@72H`, ATR-multiplier sweeps, and unablated feature dumps.
- **Lineage, locks & compute:** Preserve `M_global=34`, `M_2.0=1`, R2.1 `seq 2-313`, `M_v21` explicit family accounting, Registry `v0.3.12`, and all four hard boundaries. Enforce [OPERATING_CONTRACT](../governance/OPERATING_CONTRACT.md) R5 `flock` + memory-capped `3-6` intra-task workers and standalone T3 conversations.
