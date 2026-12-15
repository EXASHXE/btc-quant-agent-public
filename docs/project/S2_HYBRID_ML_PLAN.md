# Research 2.2 V1.3 — S2 Hybrid-ML Master Roadmap

**Planning revision:** 2026-12-15 (UTC+08). **Status:** Stage A (PREP + PERF + A3 integration `653894c`) complete offline; Stage B covers exposed local DEV (`< 2026-05-01 UTC`) under Owner direction. The [Research 2.2 blueprint](STRATEGY_RESEARCH_2_2_BLUEPRINT.md) V1.2 remains the controlling scientific charter; governance follows the lean four-hard-boundaries + default-allow offline R&D policy (`AGENTS.md`, `AUTHORITY_AND_BOUNDARIES.md`). [ACTIVE_QUEUE](ACTIVE_QUEUE.md) alone tracks live task state.

## 1. Objective and decision hierarchy

Maximize useful net account value from per-opportunity decisions. Separate three claims:

1. **Prediction:** can the model estimate conditional plan outcomes and downside on information available at decision time?
2. **Decision:** does selecting among feasible plans improve choices over cash, fixed plans, and a simpler take/skip filter on the same opportunity population?
3. **Account value:** does the policy improve executable continuous-account economics after fills, costs, financing, capital competition, risk limits, and compounding?

A positive standalone hand-built rule is not a prerequisite for native learned opportunity discovery. Frozen B2 remains an engineering baseline, not evidence of Alpha. Research qualification, deployment, and trading remain separate decisions.

## 2. Roadmap and package structure

| Phase | Work | Outcome / dependency |
|---|---|---|
| 1 · Engineering baseline | H12 repair (`ef7d79f`) and H5-A causal features (`837cba6`) | Both offline repair scopes accepted; H5-B interop advisories carried forward. |
| 2 · First economic study | `PKG-R22-S2-H3`: Stage A (PREP + PERF + A3 `653894c`) complete offline; Stage B (`H3-DEV`) on exposed DEV | First continuous ETH DEV comparison and opportunity-level diagnostics on exposed DEV (`< 2026-05-01 UTC`). |
| 3 · Decision and information increments | H4 joint plan/risk optimization and H5-B feature ablations | Selected from H3 diagnostics; H4 and H5-B may develop in parallel with disjoint write sets. |
| 4 · Native learned discovery | H6, `generator_kind="LEARNED"` | Challenges the hand-built opportunity population; does not depend on a profitable rule. May be prioritized directly if H3 shows the current population is the bottleneck. |
| 5 · Independent confirmation | S3 candidate freeze and confirmation | Only for a supported, nominated candidate with explicit Owner approval (Hard Boundary #1: Holdout stays sealed). |

H3 is one logical research package. Stage A delivered the runner, performance engine, and unified Stage A3 integration (`653894c`); Stage B (`H3-DEV`) runs directly on exposed local DEV under Owner direction without separate grant JSON paperwork.

## 3. Phase 1 · Accepted engineering baseline

### H12 — Hybrid-ML states, labels, fitting, and account replay

- Repair head: `ef7d79f9fc54dadd8a590b4a937430d41e825bc8`.
- Parent: `b9612d2059ba6a4c6a50977f1aa7a127030a749b`; shared S2-INT base: `c49baa3cf2fd5b71dfcace13af21d92428085737`.
- Opposite-family formal QA supplied by Neon WEB: `QA-NEON-R22-S2-H12-REPAIR-20261215`, **`ACCEPTED_OFFLINE`** at the exact repair head (91/91 affected offline tests; Ruff clean; `SOURCE_GAP` and truncated-wait adversarial probes passed; zero non-loopback markers).
- `F-H12-01` and `F-H12-02` are closed. `F-H12-03` (feature namespace and all-missing availability interop) is carried to H5-B.

### H5-A — Causal G-T / G-V feature adapter

- Repair head: `837cba6277e7783f8d3915351d3e6d0b85c238f2`.
- Parent: `53e62e595472addc78d3af6ec929f7c836dbf7f0`; shared S2-INT base: `c49baa3cf2fd5b71dfcace13af21d92428085737`.
- Opposite-family Sol WEB QA: **`ACCEPTED_OFFLINE`** (98/98 affected offline tests and 34/34 synthetic feature comparisons against pinned G source). Neon WEB supplied same-family corroboration `AUDIT-NEON-R22-S2-H5A-REPAIR-20261215`, `VERIFIED_CORROBORATED_SAME_FAMILY`, including matching bundle hash `697410e96be05112167022273a12db58be5376bcc03df559aa2be0e983ff187d`.
- `F-H5A-04` and `F-H5A-05` are closed. `F-H12-03` and H5-A advisories `F-H5A-01` (H12 interop), `F-H5A-02` (streaming scale), and `F-H5A-03` (DATA-03 bar-span semantics) remain H5-B carry items.

## 4. Phase 2 · `PKG-R22-S2-H3`

### 4.1 Shared study question and baseline

At each eligible ETH recovery decision, does choosing among the five frozen actions using causal perpetual, spot, and volatility information add net value over cash, fixed executable plans, and a simple take/skip filter?

Baseline commits: S2-INT `c49baa3cf2fd5b71dfcace13af21d92428085737`, H12 repair `ef7d79f9fc54dadd8a590b4a937430d41e825bc8`, H5-A repair `837cba6277e7783f8d3915351d3e6d0b85c238f2`, and Stage A3 integrated H3 candidate **`653894cf65cf37224ef430defbcc3d56edddc1e1`**. The H3 baseline uses H12 features; the optional H5 feature hook is reserved and disabled for the primary H3 comparison.

### 4.2 Stage A · PREP, PERF & A3 Integration (Complete Offline)

| Workstream | Executor / effort | Review / Disposition | Exact HEAD |
|---|---|---|---|
| H3-PREP | Codex GPT-6.3 Astra · High | Neon `QA-NEON-R22-S2-H3-PREP-20261215` + Sol `QA_RECEIPT.md` · **`ACCEPTED_OFFLINE`** | `d877dc7799e1bae074b780b2dc9be98b783afa69` |
| H3-PERF | AGY-A Gemini 4 Neon · High | Sol `QA_RECEIPT.md` · **`ACCEPTED_OFFLINE`** | `4dc80d28c5aadc072166771a0f55ce60a57f6f8e` |
| Stage A3 integration | Neon WEB direct remote integration | **`INTEGRATED_OFFLINE`** (113/113 tests under R5 lock; 16-scenario × 160-account exact byte-match parity) | `653894cf65cf37224ef430defbcc3d56edddc1e1` (merge parent `a7f14f5`) |

#### Stage A1 · H3-PREP scope (delivered at `d877dc7`)

1. **DATA-03 contract:** verified manifest (`inventory_v1.json` `904f968d...`), five S1-B evidence pins, 212 declared ETH partition hashes, UTC event/availability semantics, known gaps, and unresolved real-projection items (`s2_h3_data.py`).
2. **Study entrypoint, folds & cross-fold cache:** `s2_h3_study.py` composes `population`, paired `labels`, chronological `purge`/`fit` (seed 2022; expanding refits at 2023/2024/2025/2026-01-01 UTC; continuous OOS 2023-01-01 through exclusive 2026-05-01 UTC), controls, continuous accounts, and 3-layer report serialization with a 6-field `CacheKey`.
3. **16 execution scenarios & controls:** `2 costs (BASE_PROXY, ADVERSE_PROXY) × 2 activation latencies (1s, 300s) × 2 funding priorities × 2 intrabar probe orderings`; 10 account controls per scenario (8 H12 accounts: `CASH`, 4 fixed plans, `FILTER`, `FIXED_PEER`, `JOINT_SELECTOR`; plus 2 separate original-A accounts: `A_SPOT`, `A_PERP`) and an L2-only hindsight `ACTIVITY_MATCHED` comparator.
4. **Oracle diagnostic & extension seams:** descriptive complete-case hindsight best-of-five opportunity ceiling (`s2_h3_report.py`, zero second label pass, unsupported never coerced to zero), immutable `PlanCatalog` seam for H4, and disabled-by-default `inject()` bridge for H5-B.

#### Stage A2 · H3-PERF scope (delivered at `4dc80d2`)

- Added `TapeIndex` (`prepare_tape_index`), `labels_fast`, `labels_for_scenarios` (chronological COW sharding + exact `PROTECTIVE_FIRST`/`FUNDING_FIRST` deduplication on non-collision windows), and sequential `account_fast` in `s2_h12_perf.py`.
- Synthetic 4.4-year scale benchmark (`926,851` combined perp+spot bars, `3,161` medium-density origins): all 16-path labels measured `112.42 s` at `workers=8` (peak PSS `4,357.56 MiB`, OOM delta `0`) vs `6,215.45 s` extrapolated baseline (`55.29×` vs projected baseline); continuous account replay `44.86 s` vs `52.48 s` (`1.17×`); 100% exact Decimal parity against `ef7d79f`.

#### Stage A3 · Integration status (delivered at `653894c`, 2026-12-15)

- Merged `d877dc7` (PREP) + `4dc80d2` (PERF) cleanly at `a7f14f5` and committed runner wiring at `653894cf65cf37224ef430defbcc3d56edddc1e1` on `feat/r22-s2-h3-stage-a3`:
  - `scenario_batches()` builds one shared `TapeIndex` per probe bundle and calls `perf.labels_for_scenarios(..., workers=label_workers)` on cache misses.
  - `run_study()` builds one shared OOS `TapeIndex` per probe bundle and runs each scenario's 8 independent H12 accounts via `perf.account_fast` across `1..4` workers (`MAX_ACCOUNT_WORKERS=4`, strictly sequential per account, clean pool teardown on exception); `A_SPOT` and `A_PERP` run sequentially to cap host memory.
- **Verification:** `113/113` affected offline regression tests passed under the exclusive R5 `flock` lock (`exit 0`, Ruff clean, OOM delta `0`). Full 16-scenario × 160-account synthetic comparison (`baseline_l1_a1` == `fast_l1_a1` == `fast_l4_a4`) matched byte-for-byte (`report_sha256: 833f92d8...`), with 16/16 cache hits on repeat invocation.
- **Reconciled 160-account DEV runtime estimate** (processing 1 probe bundle at a time, `label_workers=8, account_workers=4`): `~47–56 min` total (`~24–28 min` for 2 bundles + 16-path labels + 64 folds + 128 H12 accounts, plus `~23–28 min` for 32 sequential `_original` A runs).
- **Non-blocking carry notes:** unused `labels_for_scenarios.chunk_size` argument, Python 3.12 multithreaded-`fork()` deprecation warnings, and real `DATA-03` partition-byte/bar-span verification to be logged on first real DEV projection. Prior Sol Stage A QA receipt: `evidence/PKG-R22-S2-H3-QA-20261215/QA_RECEIPT.md`.

### 4.3 Stage B · H3-DEV (Exposed Local DEV)

Execute directly from `653894c` (via thin local runner script or Astra if deep troubleshooting is needed) under the shared `flock` lock once the Owner gives the go-ahead — either a fast 1-path primary check (`BASE_PROXY + 1s + PROTECTIVE_FIRST + LOW_THEN_HIGH`) first or the full 16-path × 160-account sweep.

- ETHUSDT only for the first pilot. Leading history begins 2021-12-01 UTC; 2022 seeds training. OOS accounts run continuously from 2023-01-01 through the exclusive 2026-05-01 UTC cutoff. All of this is exposed DEV, not Holdout.
- **Hard boundaries:** Holdout `>= 2026-05-01 UTC` remains strictly sealed and unread; no live trading, private account access, or registry promotion.
- Verify actual `DATA-03` partition hashes, bar-span distribution, mark/funding joins, and gaps when building the real projection; preserve unsupported outcomes as unknown (never zero).
- Report L1 prediction, L2 decision, and L3 continuous account value as distinct layers, plus the Oracle ceiling. A valid negative or inconclusive result completes the study cleanly.
- **Result-driven branching:** Weak or predominantly FLAT Oracle ceiling -> prioritize **H6 Native ML** directly instead of mechanically running H4/H5-B. Strong Oracle with weak learned selection -> prioritize **H5-B** features/modeling. Positive matched-risk selection with weak sized account economics -> prioritize **H4** brackets/sizing. Cost/latency ranking reversals -> investigate execution economics.

## 5. Phase 3 · H4 and H5-B (result-driven, parallelizable)

### H4 · Joint plan, protection, duration, and sizing

Merge former H4-A and H4-B into one coherent task guided by H3 diagnostics:

- Extend the plan catalog with structural-invalidation versus volatility-scaled protection, paired targets, and meaningful holding horizons.
- Compare complete entry/bracket/target/horizon plans at matched initial risk first, then evaluate feasible sizing against conditional loss tails, margin, liquidity, partial fills, funding, and commitments.
- Attribute matched-risk decision value separately from incremental size/leverage/exposure value. Compare the same selector at fixed risk and volatility sizing. Preserve planned, filled, incremental, and peak committed risk plus capital-time.
- A negative H3 account does not automatically veto H4 if diagnostics identify a specific exit or sizing failure.

### H5-B · Feature information increments and streaming adapter

H5-B combines economic ablation of H5-A's 17 causal G-T/G-V features with single-pass streaming extraction and the H12 bridge:

- Resolve H12/H5 interop (`g_t_*`/`g_v_*` namespacing and `available_ms=None` all-missing handling) without inventing timestamps.
- Replace per-origin full-history H5 recomputation with chronological single-pass/rolling extraction and prove synthetic numerical parity against H5-A `837cba6277e7783f8d3915351d3e6d0b85c238f2` before real ablations.
- Verify `DATA-03` `MarketRecord` bar-span semantics (`299,999` vs `300,000` ms) against real kline timestamps.
- Run one-at-a-time feature-group and full 17-feature ablations on the same H3 origins, folds, outcomes, controls, costs, and accounts.
- H5-B may develop in parallel with H4 using disjoint worktrees/write sets; heavy DEV runs serialize under the shared `flock` lock.

## 6. Phase 4 · H6 Native ML opportunity discovery

H6 is a separate research task introducing `generator_kind="LEARNED"` to discover opportunities and actions directly from causal market state (Long / Short / Flat) rather than only selecting plans after a hand-built setup. It does not require a profitable hand-built rule first.

Prioritize H6 directly if H3's Oracle/population diagnostics show the hand-built ETH recovery population has a weak hindsight ceiling or omits useful states. Preserve a distinct mechanism identity, causal protocol, and honest trial logging; never silently reopen closed strategy identities.

## 7. Phase 5 · S3 independent confirmation and replication

S3 applies only to a supported candidate with a clear economic claim, frozen identity, candidate-specific feature/decision/position/order contract, and one verified independent confirmation route with **explicit Owner approval** (Hard Boundary #1). BTC/SOL replication is selected by information value, not automatic expansion.

## 8. Shared scientific, accounting, and resource invariants

- Decision features use only information available at decision time (`event_ms <= available_ms <= decision_ms < 2026-05-01 UTC`); future fills, settlements, and end-of-trade states never enter model inputs.
- Common opportunity population and paired feasible outcomes: genuine FLAT/nonfill = `0`; unsupported = unknown (`None`), never zero.
- Exact `Decimal` for prices, quantities, money, and accounting; floats only at model boundaries. Preserve cash conservation, partial-fill protection, residual orders, fees, impact, funding, and account competition.
- Purge training on maximum supported maturity; fit transforms/calibration on training data only; group overlapping origins by move.
- Keep continuous OOS account state strictly sequential across chunks, folds, and refits.
- Preserve honest trial lineage (`M_global=34`, `M_2.0=1`, closed identities, R2.1 ledger) and log H3 attempts/outcomes cleanly.
- **Four hard boundaries:** Holdout `>= 2026-05-01 UTC` & Registry `v0.3.12 / OPPORTUNITY_ONLY` promotion; `TRADE_MODE=DISABLED` / live production; private credentials / Layer 2; external `git push`.
- Apply R4.3/R5 routing (`MODEL_AND_RESOURCE_ROUTING.md`): exclusive `flock` lock and single-threaded BLAS/OMP for heavy runs on the 8 GB WSL host.

## 9. Ownership and next actions

| Task | Route | Review policy | Current state |
|---|---|---|---|
| H3-PREP (`d877dc7`) | Codex GPT-6.3 Astra · High | Opposite-family QA complete (Neon + Sol) | **`ACCEPTED_OFFLINE`** |
| H3-PERF (`4dc80d2`) | AGY-A Gemini 4 Neon · High | Opposite-family QA complete (Sol) | **`ACCEPTED_OFFLINE`** |
| Stage A3 (`653894c`) | Neon WEB direct remote integration | Verified via 113/113 tests + exact 160-account parity | **`INTEGRATED_OFFLINE`** |
| H3-DEV | Direct remote runner on `653894c` (Astra only if deep debugging needed) | Formal opposite-family review of scientific conclusions after run | See [ACTIVE_QUEUE](ACTIVE_QUEUE.md) for live state. |
| H4 | Codex Astra · High | Proportionate QA | Conditional on H3 diagnostics |
| H5-B | AGY-A Neon · High | Proportionate QA | Conditional on H3 diagnostics |
| H6 | Task-selected | Formal opposite-family QA on new engine/claims | Result-driven; may short-circuit Phase 3 |
| S3 | Candidate-specific | Formal independent confirmation | Explicit Owner approval required (Holdout) |

**Immediate next action:** Run **H3-DEV** from `653894c` on local `DATA-03` ETHUSDT (`< 2026-05-01 UTC`) under the shared `flock` lock (optionally starting with a 3–5 min single-path primary check before the full ~50 min 16-path × 160-account sweep) to obtain the first real Oracle and L1/L2/L3 diagnostics.
