# Research 2.2 V1.3 — S2 Hybrid-ML Master Roadmap

**Planning revision:** 2026-12-15 (UTC+08). **Status:** Owner-authorized bounded offline/synthetic Stage A task preparation and delegation; no H3 DEV grant. The [Research 2.2 blueprint](STRATEGY_RESEARCH_2_2_BLUEPRINT.md) V1.2 remains the controlling scientific charter. This V1.3 work plan consolidates the S2 roadmap, task dependencies, performance work, and result-driven follow-ons. [ACTIVE_QUEUE](ACTIVE_QUEUE.md) alone tracks live task state.

## 1. Objective and decision hierarchy

Maximize useful net account value from per-opportunity decisions. Separate three claims:

1. **Prediction:** can the model estimate conditional plan outcomes and downside on information available at decision time?
2. **Decision:** does selecting among feasible plans improve choices over cash, fixed plans, and a simpler take/skip filter on the same opportunity population?
3. **Account value:** does the policy improve executable continuous-account economics after fills, costs, financing, capital competition, risk limits, and compounding?

A positive standalone hand-built rule is not a prerequisite for native learned opportunity discovery. Frozen B2 remains an engineering baseline, not evidence of Alpha. Research qualification, deployment, and trading remain separate decisions.

## 2. Roadmap and package structure

| Phase | Work | Outcome / dependency |
|---|---|---|
| 1 · Engineering baseline | H12 repair and H5-A causal features | Both offline repair scopes are accepted; H5-B interop advisories remain open. |
| 2 · First economic study | `PKG-R22-S2-H3`: Stage A PREP + PERF in parallel; Stage B DEV separately authorized | First continuous ETH DEV comparison and opportunity-level diagnostics. |
| 3 · Decision and information increments | H4 joint plan/risk optimization and H5-B feature ablations | Selected from H3 diagnostics; H4 and H5-B may develop in parallel with disjoint write sets. |
| 4 · Native learned discovery | H6, `generator_kind="LEARNED"` | Challenges the hand-built opportunity population; does not depend on a profitable rule. May be prioritized directly if H3 shows the current population is the bottleneck. |
| 5 · Independent confirmation | S3 candidate freeze and confirmation | Only a supported, explicitly nominated candidate with a separate authorization. |

H3 is one logical research package with distinct preparation and empirical authorization. H3-PREP and H3-PERF are parallel Stage A workstreams, not two empirical studies. H3-DEV is Stage B and cannot inherit permission from either Stage A task.

## 3. Phase 1 · Accepted engineering baseline

### H12 — Hybrid-ML states, labels, fitting, and account replay

- Repair head: `ef7d79f9fc54dadd8a590b4a937430d41e825bc8`.
- Parent: `b9612d2059ba6a4c6a50977f1aa7a127030a749b`; shared S2-INT base: `c49baa3cf2fd5b71dfcace13af21d92428085737`.
- Opposite-family formal QA supplied by Neon WEB: `QA-NEON-R22-S2-H12-REPAIR-20261215`, **`ACCEPTED_OFFLINE`** at the exact repair head. Reported reproduction: 91/91 affected offline tests; Ruff check and format clean; `SOURCE_GAP` and truncated-wait adversarial probes passed; zero non-loopback markers.
- `F-H12-01` and `F-H12-02` are closed. `F-H12-03` (feature namespace and all-missing availability interop) is carried to H5-B.

### H5-A — Causal G-T / G-V feature adapter

- Repair head: `837cba6277e7783f8d3915351d3e6d0b85c238f2`.
- Parent: `53e62e595472addc78d3af6ec929f7c836dbf7f0`; shared S2-INT base: `c49baa3cf2fd5b71dfcace13af21d92428085737`.
- Opposite-family Sol WEB QA: **`ACCEPTED_OFFLINE`** (98/98 affected offline tests and 34/34 synthetic feature comparisons against pinned G source). Neon WEB supplied same-family corroboration `AUDIT-NEON-R22-S2-H5A-REPAIR-20261215`, `VERIFIED_CORROBORATED_SAME_FAMILY`, including matching bundle hash `697410e96be05112167022273a12db58be5376bcc03df559aa2be0e983ff187d`.
- `F-H5A-04` and `F-H5A-05` are closed. `F-H12-03` and H5-A advisories `F-H5A-01` (H12 interop), `F-H5A-02` (streaming scale), and `F-H5A-03` (DATA-03 bar-span semantics) remain H5-B carry items. Offline acceptance does not establish empirical information value or real DATA-03 compatibility.

These are offline engineering acceptances only. They do not establish H3 efficacy, strategy eligibility, a DEV grant, Holdout access, or deployment permission.

## 4. Phase 2 · `PKG-R22-S2-H3`

### 4.1 Shared study question and baseline

At each eligible ETH recovery decision, does choosing among the five frozen actions using causal perpetual, spot, and volatility information add net value over cash, fixed executable plans, and a simple take/skip filter?

Use the reviewed serial S2-INT implementation at `c49baa3cf2fd5b71dfcace13af21d92428085737`, H12 repair `ef7d79f9fc54dadd8a590b4a937430d41e825bc8`, and H5-A repair `837cba6277e7783f8d3915351d3e6d0b85c238f2` as exact code references. The H3 baseline uses H12 features; the optional H5 feature hook is reserved but disabled for the primary H3 comparison. Pin actual DATA-03 manifest, projection, and source hashes in the task contract after direct inspection; do not infer them from summaries.

### 4.2 Stage A · PREP and PERF (parallel)

The Owner authorized bounded offline/synthetic Stage A preparation and directed Neon WEB to draft and dispatch the two task contracts. This does not authorize outcome-bearing historical labels, DEV model fits, or account outcomes. The task contracts must retain the six-part Outcome-driven Task Prompt standard in `ROLE_AND_DELIVERABLE_CONTRACT` §4 and bind exact worktrees, write sets, source pins, requested/executed model identity, R5 class, tests, evidence, and handoff. This roadmap update does not itself perform either dispatch.

| Workstream | Executor / effort | Accountable Controller | Independent QA | Main write scope |
|---|---|---|---|---|
| H3-PREP | Codex GPT-6.3 Astra · High | Neon WEB (task drafting/dispatch) | Neon WEB exact-scope review | New H3 study modules, runner, fold/cache orchestration, comparison/report code, and (if needed) H12 plan/model interface; do not edit H12 replay hot paths. |
| H3-PERF | AGY-A Gemini 4 Neon · High (AGY-B only after verified AGY-A quota exhaustion) | Neon WEB | Sol WEB | H12 replay hot paths, optimized replay primitives, and benchmark tests; do not edit H3 runner, fold/cache orchestration, or shared model/contract paths. |

Use separate worktrees and disjoint write sets. Agree the minimal shared interfaces before implementation. If a shared path becomes necessary, use one writer and a reviewed handoff rather than concurrent edits. Astra and Neon may perform light design/code work concurrently; full-scale heavy benchmark runs must obey the single R5 heavy-workload lock and must not overlap another heavy workload.

#### Stage A1 · H3-PREP deliverables

1. **DATA-03 contract:** verify permitted manifest/projection metadata, symbol and interval coverage, UTC event/availability semantics, bar close spans, funding/mark joins, gaps, and source lineage. Record exact hashes and unresolved semantics. No outcome-bearing historical label generation, model fit, or account replay in PREP. Any data access beyond existing non-outcome authority must be requested explicitly.
2. **Study entrypoint:** compose population, paired labels, chronological purge/fits, fixed controls, policy decisions, continuous OOS accounts, and compact evidence/report output. Reuse H12 lifecycle and accounting; do not build a second replay engine.
3. **Population and actions:** preserve the common ETH recovery population and the five actions `FLAT`, `IMMEDIATE_12H`, `IMMEDIATE_24H`, `SPOT_CONFIRM_12H`, `SPOT_CONFIRM_24H`. Keep decision-time features separate from future outcomes; retain invalidations, expiries, missing spot, nonfills, overlaps, and episode grouping.
4. **Folds:** seed training with 2022; expanding fits at 2023-01-01, 2024-01-01, 2025-01-01, and 2026-01-01 UTC. Continuous OOS accounts span 2023-01-01 through 2026-05-01 UTC. Purge each fold on maximum supported maturity across all compared plans. Carry open positions and pending orders across refits under their original plan.
5. **Execution scenarios:** predeclare 16 paths as `2 cost regimes × 2 activation latencies × 2 funding priorities × 2 intrabar extreme orderings`. Primary is base costs / 1s activation; separately report adverse-cost and 300s-latency stresses and their joint stress. Fit, labels, and accounts remain scenario-specific; share invariant projections.
6. **Controls:** cash; each fixed plan; original spot and perpetual policies; a take/skip filter restricted to the reference immediate-24h plan; and the joint selector. Deduplicate only after verifying exact equivalence. Select any fixed peer on mature training data only and carry it forward. Include a same-risk or activity-matched comparison where needed to separate timing skill from exposure.
7. **Oracle diagnostic:** reuse the five-plan paired labels to report the complete-case, hindsight best-of-five opportunity-level net outcome (including modeled fees, impact, and funding) on the same ETH recovery population. Report FLAT share, coverage, unsupported share, concentration, and episode overlap. This is a descriptive opportunity ceiling, not a feasible policy, training target, or account return; never replace unsupported outcomes with zero. It should require no second label replay. The task contract must state its trial-accounting treatment under the Registry rather than silently assume a zero increment.
8. **Extension seams:** expose a small immutable plan-catalog interface for later H4 brackets/targets/sizing, while validating the exact five-plan H3 catalog for this study. Reserve an optional external-feature injection hook for H5-B. Bridge H5-A `g_t_*` / `g_v_*` names into H12's namespaced extension contract and preserve `available_ms=None` when all extension features are missing. Keep the hook disabled in the primary H3 comparison. Do not build a general plugin framework.
9. **Economics and reporting:** report prediction, decision, and account value separately. Include paired net value per origin, disagreements and skipped value; then continuous account net growth versus cash/fixed/filter peers, drawdown, recovery, downside, turnover, fees/impact/funding, capital-days, risk and compounding. Show uncertainty by independent time/episode blocks, concentration, adverse-case break-even costs, unsupported shares, and plausible censoring direction.

#### Stage A2 · H3-PERF deliverables

The purpose is to minimize total H3 DEV wall time without changing labels, fills, accounting, causal timing, or the scientific claim.

1. **Baseline profile:** profile the complete synthetic pipeline by stage (market bundle/projection, population, time-window selection, plan replay, label materialization, fitting, continuous account replay, and report serialization). Record the exact code/config/environment pins and baseline wall time, CPU, process-group peak RSS, memory pressure, and throughput.
2. **Scale workload:** use deterministic, outcome-free synthetic data spanning approximately 4.4 years of ETH 5m perpetual and spot bars (roughly 0.9–0.93 million combined bars), with representative mark/funding series, gaps, overlaps, market regimes, and low/medium/high opportunity densities. Exercise all 16 execution paths, five actions, and the expected thousands-of-origins workload. Scale and density are benchmark inputs, not claims about the actual DATA-03 opportunity count.
3. **Profile before optimizing:** inspect `s2_h12_replay.labels()` and `_window()` first. The current label path calls `account()` for each non-FLAT plan per episode; measure the cost of repeated plan replay, window handling, allocation, indexing, I/O, and memory before assuming the bottleneck. Prioritize algorithmic reuse and avoidable reconstruction before adding worker processes.
4. **Algorithmic and streaming improvements:** consider a chronological single-pass/rolling-index design, reusable immutable projections and tape indexes, bounded decision-window reuse, reduced object churn, and streaming/reduction of replay results. Preserve exact lifecycle semantics and Decimal accounting; do not approximate away execution details.
5. **Cross-fold reuse:** H3-PREP owns study-level fold/cache orchestration; H3-PERF supplies efficient replay primitives and benchmarks it. Generate each scenario's immutable per-origin labels once per exact data/code/config key, then reuse them for the four fold-specific maturity purges and fits. The cache key must bind code HEAD, DATA-03 manifest/projection hashes (for future real runs), scenario, plan catalog, and relevant execution config. Each fold still performs its own purge, fit, calibration, and OOS policy/account run. Do not cache across changed pins or silently reuse stale outputs.
6. **Parallelism:** parallelize only independent origin/episode label work and independent scenario/model jobs where profiling shows benefit. Preserve serial ordering and state continuity within each continuous account; never split an account into independently reset chunks. Benchmark worker counts 1/2/4/8 first; test higher counts only when measured throughput, memory headroom, and R5 admission support them. Avoid nested process/thread oversubscription.
7. **Chunking and memory:** bound in-flight origins and retained outcomes; reuse read-only data; avoid full multi-year Step tuples when reduced sufficient outputs are enough. Preserve representative traces for audit and debugging. Chunk boundaries must not reset pending orders, fills, funding, positions, cash, or account state.
8. **Benchmark report:** compare baseline and optimized implementations for wall time, origins/sec, plan replays/sec, CPU utilization, process-group peak RSS, SwapFree/PSI/OOM observations, scaling efficiency, and numerical parity. Recommend the fastest stable worker count, chunk size, cache strategy, and expected H3 DEV runtime. Treat 1,400 MiB working RSS as an optimization guide, not a hard cap.
9. **Correctness:** run deterministic synthetic parity against the accepted H12 baseline across lifecycle edge cases, partial fills, funding timing, latency, terminal waits, scenario ordering, and continuous account state. No speedup is accepted if outcomes, accounting, causal availability, or report semantics change.
10. **R5:** classify and admit the full-scale benchmark under the existing R5 Ordinary rules and live host-configured exclusive heavy lock. One heavy worker group at a time. Recheck admission before batches; record memory/swap/PSI and OOM evidence. Do not change WSL memory/swap settings, kill unrelated processes, bypass/recreate the lock, or treat transient pressure as an invented stop condition. Apply the actual R5 thresholds and recovery rules in `MODEL_AND_RESOURCE_ROUTING.md`.

#### Stage A3 · Integration and Stage A acceptance

- Integrate the H3 runner and accepted performance implementation through explicit handoffs and one writer per path. Preserve both exact parents and source hashes.
- Reproduce the benchmark from a clean worktree; report baseline-versus-optimized throughput and RSS with exact commands and evidence files.
- Confirm optimized H12 outputs match the accepted reference on deterministic synthetic fixtures; confirm cache invalidation and fold-specific purge behavior.
- Confirm H3 primary five-plan behavior is unchanged, optional H4/H5 seams are inert by default, and no H5 features leak into the primary H3 fit.
- Confirm DATA-03 timestamp and projection semantics are pinned or clearly unresolved for the DEV grant; do not infer real-data compatibility from synthetic bars.
- Neon independently reviews Astra H3-PREP; Sol independently reviews Neon H3-PERF. A mixed integration review records which exact paths and claims each reviewer covered.
- Stage A completion makes H3 DEV ready to request; it does not authorize outcome-bearing execution.

### 4.3 Stage B · H3-DEV (separate Owner grant)

Only after Stage A is complete and the exact H3-DEV grant is issued may the worker materialize DEV labels, fit models, reveal outcomes, or run continuous accounts. The grant must bind the study identity, exact code and DATA-03 pins, symbols, exposed DEV window, folds, 16 scenarios, plan/control catalog, parameters, cost and latency assumptions, trial-accounting treatment, resource class, and expected outputs. No prior A-ETH or other grant transfers.

- ETHUSDT only for the first pilot. Leading history begins 2021-12-01 UTC; 2022 seeds training. OOS accounts run continuously from 2023-01-01 through the exclusive 2026-05-01 UTC cutoff. All of this is exposed DEV, not independent Holdout.
- Holdout `>= 2026-05-01 UTC` remains sealed and unread. No private account data, live venue operation, order submission, deployment, or trading.
- Preserve exact event-time and availability-time semantics; use the DATA-03 pins verified in PREP. Unsupported outcomes remain unknown, not zero. Preserve partial fills, funding, fees, impact, residual orders, account competition, and continuous state.
- Report L1 prediction, L2 decision, and L3 account value as distinct evidence layers. A valid negative or inconclusive result completes the study if execution and evidence are correct; profitability is not an execution-QA requirement.
- Interpret the Oracle diagnostic as a population/plan-space ceiling only. Weak or predominantly FLAT Oracle outcomes can prioritize H6 Native ML or a separately justified population replication rather than mechanically starting H4 and H5-B. Strong Oracle with weak learned selection points to model/features; positive matched-risk selection but poor sized account outcomes points to H4; cost/latency reversals point to execution economics.

## 5. Phase 3 · H4 and H5-B (result-driven, parallelizable)

### H4 · Joint plan, protection, duration, and sizing

Merge the former H4-A and H4-B into one coherent task. Use H3's error, support, cost, and Oracle diagnostics to select a small set of economically distinct contrasts:

- Extend the plan catalog with structural-invalidation versus volatility-scaled protection, paired targets, and meaningful holding horizons.
- First compare complete entry/bracket/target/horizon plans at matched initial risk.
- Then evaluate feasible quantity/sizing against conditional loss tails, margin, liquidity, partial fills, funding, and current account commitments.
- Attribute matched-risk decision value separately from incremental size/leverage/exposure value. Compare the same selector at fixed risk and volatility sizing. Preserve planned, filled, incremental, and peak committed risk plus capital-time.
- A negative H3 account does not automatically veto H4 if diagnostics identify a specific exit or sizing failure. Do not perform frequent live-position reoptimization or treat greater exposure as Alpha.

### H5-B · Feature information increments and streaming adapter

H5-B combines the economic ablation of H5-A's 17 causal G-T/G-V features with the single-pass streaming implementation and thin H12 bridge:

- Resolve H12/H5 interop: H12 extension names require a namespace; H5-A exposes `g_t_*` / `g_v_*`; all-missing feature availability can be `None`. Preserve causal per-feature availability and missing flags without inventing timestamps.
- Replace per-origin full-history H5 recomputation with a chronological single-pass/rolling feature extraction where profiling supports it. Bound memory and preserve deterministic ordering.
- Before real ablations, verify synthetic numerical parity against exact H5-A repair head `837cba6277e7783f8d3915351d3e6d0b85c238f2` (and its pinned G source `94cf0960a3398071d4d12af98362f0bca91bae5c`).
- Verify DATA-03 `MarketRecord` bar-span semantics against raw Binance kline timestamps, including the 299,999ms versus 300,000ms boundary; do not relax validation without source evidence.
- Run one-at-a-time feature-group and full 17-feature ablations on the same H3 origins and folds, with identical outcomes, controls, costs, and accounts. Report incremental prediction, decision, and account value. Do not build separate strategies unless a distinct population hypothesis warrants it.
- H5-B may run in parallel with H4 after H3 diagnostics and task-specific grants, using disjoint worktrees/write sets. Heavy empirical runs still serialize under R5.

## 6. Phase 4 · H6 Native ML opportunity discovery

H6 is a separate research task, not a subtask of H5-B. It introduces `generator_kind="LEARNED"` to discover opportunities and actions directly from causal market state, including Long / Short / Flat, rather than only selecting plans after a hand-built Setup. It does not require a profitable rule first.

Use H3's Oracle and population diagnostics to prioritize H6 when the hand-built recovery population has a weak hindsight ceiling, is predominantly FLAT, or omits economically useful states. Preserve a distinct mechanism identity, causal discovery protocol, economic comparators, and exact DEV authorization. Do not silently reopen closed strategy identities or treat a different learner alone as a new mechanism.

## 7. Phase 5 · S3 independent confirmation and replication

S3 is considered only for a supported candidate with a clear economic claim, frozen identity, candidate-specific feature/decision/position/order contract, and independent confirmation route. A successful DEV result is not deployment or trading approval. BTC/SOL work is a separate replication question selected for information value, not an automatic expansion of the first ETH pilot. Keep the registry and Holdout authority unchanged until separately authorized.

## 8. Shared scientific, accounting, and resource invariants

- Decision features use only information available at decision time. Keep event time and `available_ms` distinct; future fills, settlements, and end-of-trade states never enter model inputs.
- Use one common opportunity population and paired feasible outcomes. Genuine FLAT/nonfill outcomes are zero trading P&L; unsupported outcomes are unknown and remain explicitly counted.
- Use Decimal for prices, quantities, money, and canonical accounting; floats only at model boundaries. Preserve cash conservation, partial-fill protection, residual-order handling, fees, impact, funding, and account competition.
- Purge training on the maximum supported maturity of all compared plans. Fit transforms/calibration on training data only. Group overlapping origins by move so repeated observations do not dominate.
- Keep the continuous OOS account and pending state across chunks, folds, and refits. Independent accounts may run separately by policy/scenario; a single account's chronological state is not parallelized by resetting chunks.
- Preserve `M_global=34`, `M_2.0=1`, closed identities, and the immutable R2.1 ledger. The H3 grant must explicitly state trial-accounting treatment under the Registry. Do not assume that a new model, scenario, diagnostic, or rerun has zero accounting impact.
- DEV `[2021-12-01, 2026-05-01)` is exposed; Holdout `>= 2026-05-01 UTC` remains sealed. Registry `v0.3.12 / OPPORTUNITY_ONLY` remains unchanged unless separately authorized.
- `TRADE_MODE=DISABLED`; `TRADE_API_KEY=NOT_CONFIGURED`. No deployment, registry promotion, private-account read, live order, or trading follows from this plan.
- Apply existing R4.3/R5 routing and resource admission. Keep requested and executed model/effort separate; one AGY account at a time (AGY-A first, AGY-B only after verified AGY-A quota exhaustion). Stagger task dispatches and do not claim cache hits without telemetry.

## 9. Ownership, QA, and next actions

| Task | Worker | Requested effort | Independent QA | State after this plan update |
|---|---|---|---|---|
| H3-PREP | Codex GPT-6.3 Astra | High | Neon WEB | See [ACTIVE_QUEUE](ACTIVE_QUEUE.md) for delivery and QA state. |
| H3-PERF | AGY-A Gemini 4 Neon | High | Sol WEB | See [ACTIVE_QUEUE](ACTIVE_QUEUE.md) for delivery and QA state. |
| H3-DEV | Codex GPT-6.3 Astra | High | Neon WEB | NOT_AUTHORIZED; requires exact separate Owner grant. |
| H4 | Astra | High | Neon WEB | Conditional on H3 diagnostics and separate task authorization. |
| H5-B | Neon (AGY-A first) | High | Sol WEB | Conditional on H3 diagnostics and separate task authorization. |
| H6 | To be selected by task-specific routing | High as appropriate | Opposite-family WEB | Result-driven proposal; not dispatched. |
| S3 | Exact candidate-specific route | Per confirmation plan | Independent route | Not started; separate authorization. |

**Execution order:** Neon WEB owns the two Stage A contracts and dispatch. Review each exact candidate with its opposite-family reviewer before Stage A3 integration. See [ACTIVE_QUEUE](ACTIVE_QUEUE.md) for the live queue. Submit the exact H3-DEV grant for Owner review only after the required handoffs and QA; do not start DEV automatically.
