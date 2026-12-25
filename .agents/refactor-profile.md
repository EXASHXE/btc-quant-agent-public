# QUANT Refactor Profile (Pointer Binding)

Thin repository binding for `codebase-scale-refactor` (V1.1 Final). Live governance,
hard boundaries, and host protection policies remain owned by their canonical docs.

## 1. Live Authority Pointers (Dynamic Resolution — Worktree-Safe)
Never rely on a fixed relative `../docs/` path from isolated worktrees.
Resolve canonical docs root dynamically:
1. Locate main repo root via `git rev-parse --git-common-dir` -> parent of `.git`
   (or check sibling `docs/` under the parent workspace directory).
2. Fail fast and report if canonical docs cannot be resolved; do not guess.
- **Code Repo Contract:** `<worktree-root>/AGENTS.md`
- **Canonical Docs (`docs/engineering`):**
  - Entry & Hard Boundaries: `<docs-root>/AGENTS.md`
  - Live Pins & Queue: `<docs-root>/docs/project/CURRENT_CONTEXT.md`, `<docs-root>/docs/project/ACTIVE_QUEUE.md`
  - Routing, R5 Guard & QA Policy: `<docs-root>/docs/governance/OPERATING_CONTRACT.md`

## 2. Locked & High-Sensitivity Surfaces
- **Frozen Core (SHA-256 immutable — `Skip` unconditionally):**
  - `packages/quant_core/src/quant_core/{model,engine_v1,strategy_v1,risk_v1}.py`
  - `packages/quant_transport/src/quant_transport/clock.py`
- **Frozen Gate `J1` Kernel & Legacy Fallback (`Skip` / `Architect-RFC` required):**
  - `packages/quant_core/src/quant_core/execution_kernel/` (Gate J1 frozen safety kernel)
  - `packages/quant_core/src/quant_core/strategy_v2.py`
  - `packages/quant_agent_bridge/` (frozen production fallback until physical Android 15 `T1-T6` passes per `CURRENT_CONTEXT.md`)
- **Frozen ABI Surface (`Architect-RFC` required for any external/ABI change):**
  - `packages/quant_core/src/quant_core/portfolio_v2.py`
- **`J3`-Sealed Economic & Runtime Surfaces (require full-span 0-diff Golden Replay + opposite-family Astra QA on any internal refactor):**
  - `packages/quant_core/src/quant_core/plugins/{sp2_portfolio_core,sp2_portfolio_plugin}.py`
  - `packages/quant_core/src/quant_core/portfolio_rebalancer.py`
  - `packages/quant_research/src/quant_research/step4/lanes/common/{l3_simulator,eval_harness}.py`
- **Pure-Stdlib Boundary (`0` third-party or `quant_research` AST violations):**
  - `packages/{quant_runtime,quant_transport,quant_core}/src/`
- **Zero-Firebase Frontend Boundary:**
  - `apps/terminal/` (`tsc --noEmit`, Vitest, `FIREBASE_COUNT=0`, `GMS_COUNT=0`, Android UnifiedPush contract)

## 3. QA Override, Tiered Routing & Protected Test Targets
- **QA Precedence Override:** For `DEEP` refactors or any Core/ABI/Engine/Parity
  change, follow `OPERATING_CONTRACT.md` **opposite-family independent read-only
  QA** (Codex Astra reviews AGY/Gemini; Neon reviews Codex). Generic
  fresh-context same-family review is **insufficient** and must not substitute.
- **Tiered Swarm Routing & Concurrency:** Default refactor Coordinators and core
  engine workers to `gemini-4-neon (high)`; route mechanical cleanup, dead-code
  pruning, test tiering, lint/AST gates, UI, and audits to `gemini-helium (high)`.
  Reserve `xhigh` strictly for deep math or state-machine bug diagnosis.
- **Offline QA Entrypoint:** `scripts/qa/run_offline.sh <pytest targets>`
  *(Wrap heavy runs in the outer R5 `flock`, 7 thread pins `=1`, and memory
  admission policy in `OPERATING_CONTRACT.md`; report PSS/USS + host
  `MemAvailable` low-water mark for `spawn + mmap` workloads. Note:
  `tests/studio/test_harden_concurrency.py::test_spawn_exact_hashes` acquires
  the host R5 lock internally — isolate its inner lock path or invoke separately
  to avoid self-deadlock under outer `flock`.)*
- **Protected Invariant Suites (optimize IO/fixtures only; never weaken assertions):**
  - Core & Oracle: `tests/phase01/oracle/`, `tests/phase01/test_budget_clock_funding.py`, `tests/phase01/test_admission.py`
  - ABI & Execution Safety: `tests/infra20/test_abi_v4_contracts.py`, `tests/infra20/test_s2_execution_kernel_and_policy.py`, `tests/infra20/test_stage_b_live_adapter.py`, `tests/infra20/test_v4_manifest_rebalancer.py`, `tests/infra20/test_v4_market_feed_v2.py`, `tests/infra20/test_v4_e2e_pipeline.py`, `tests/infra20/test_v4_remediation_*.py`
  - Research Causality & J3 Parity: `tests/studio/test_data_integrity_r1b.py`, `tests/studio/test_exogenous_s2.py`, `tests/studio/test_harden_concurrency.py`, `tests/studio/test_v4_a1_hardening.py`, `tests/studio/test_v4_export_j3_parity.py`, `tests/studio/test_v4_a4_golden_j3_lock.py`, `tests/studio/test_v4_r1_track1_remediation.py`, `tests/step4/test_step4_l3_simulator.py`
  - Frontend & API Seam: `apps/terminal/tests/` (`tsc --noEmit` + Vitest + zero-Firebase check)

## 4. Semantic Non-Merge Boundaries, Workspace Hygiene & Outcome Metrics
- **Do Not Collapse Precision Tiers:** Keep `Studio` L1 vectorized research,
  L2 portfolio sim, L3 exact event-driven replay, and live `quant_core` runtime
  separate. Consolidate only shared pure economic/validation primitives.
- **Protected Workspace Cleanup Denylist (NEVER delete/prune during hygiene):**
  - `main`, `feat/v4-converged-base` (Stage QA #1 `ACCEPT` baseline), `v1.3.0-runtime-f0e8e9e` (live fallback tag)
  - `worktrees/data-integrity-r1b-20261224` (immutable R1B audit pin), `worktrees/global-revalidation-v1-20261225`, `worktrees/infra20-stage-a-converged-20261221`
  - All sealed bundles under `evidence/`
- **Differential Parity Surfaces (on accepted baseline only):** Target weights /
  `ROUND_FLOOR` quantization, orders/fills/fees/funding, margin/equity/drawdown,
  S2 staleness/degradation, confirmed catastrophe stops, and `EXEC-08` restart recovery.
- **Outcome Metrics:** Research↔Runtime `J3` diff = `0`; valid hypotheses/hour
  and `L0`/`L1`/`L2` feedback latency under WSL RAM ceiling (`host_oom_delta=0`);
  incremental LOC to onboard a new strategy onto `ABI-V4` + `ManifestLoader`;
  historical defect recurrence rate.
