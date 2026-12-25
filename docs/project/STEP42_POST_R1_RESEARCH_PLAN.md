# QUANT — Active Strategy Research Charter & Execution Plan

**Status:** Canonical Active Research Charter (reconciled `2026-12-25 UTC+08`) · **Platform:** `quant_research.studio` (`e252960` over `ab5f82c` / `15c1134` / `adb1c4c`, `spawn + mmap` `workers=4-6` under R5 `flock`, unified `studio_ref_panel_v2` + `dev_file_manifest_r1b_repaired.json`)
**Boundaries:** Active DEV `[2021-12-01, 2026-04-01)` UTC (April 2026 mixed-wall pre-open denied) · Sealed Holdout `>= 2026-05-01 UTC` LOCKED · `TRADE_MODE=DISABLED` · `CASH` incumbent · Zero Registry promotion or `git push` without explicit Owner approval.

---

## 1. Scientific Invariants & Research Posture

Timeless scientific rules preserved from prior cycles (archived R2.2 charter in `docs/archive/legacy/project/STRATEGY_RESEARCH_2_2_BLUEPRINT.md`):

- **Causal pre-action state:** Every feature, rank, threshold, and sizing input must satisfy `available_ms <= decision_ms`; forming bars and post-fill outcomes (`next_5m_*`, `v2_fill_*`) are strictly forbidden.
- **No hindsight training:** Never select parameters, assets, or regimes using future realized paths or unlogged manual filtering; preserve all negative results, closed identities, and immutable trial ledgers (`M_global=34`, `M_2.0=1`, `R2.1 seq 2-313`, `M_v21=16/18`, `ABC=137`).
- **Exact-5m adverse execution fidelity:** Authoritative economic verdicts run on `quant_research.studio` over accepted PACK-1 R2 exact-5m physics (`3e7e528`) with conservative mark-price, funding, liquidation, taker fee (`10` / `15 bp/side`), `2x` funding stress, and lot/min-notional rounding.
- **Strict `L1 / L2 / L3` separation:** Separate predictive evidence (`L1`), paired decision lift (`L2`), and continuous compounded account value (`L3`), surfacing lightweight `L2` small-account executability diagnostics before expensive `L3` runs.
- **Consumed-DEV honesty:** Consumed DEV (`[2021-12-01, 2026-04-01)` UTC) cannot serve as fresh out-of-sample proof. Live promotion requires independent opposite-family QA and fresh post-design forward confirmation (`L4 Shadow`) or Owner-authorized one-shot Holdout.
- **Posture:** Broad exploration, deep verification, light governance, economic value first. Even **one reliable system** surviving exact after-cost execution and independent QA counts as success.

---

## 2. Standard 3-Tier Capital Convention

All `studio` L2/L3 evaluations use `DEFAULT_CAPITALS = (500, 1000, 5000)`:

| Tier | Capital | Role in Decision Funnel |
|---|---:|---|
| **Primary Acceptance** | **`$5,000`** | Objective strategy acceptance and comparator ranking |
| **Intermediate Scaling** | **`$1,000`** | Mid-tier compounding and rounding sensitivity check |
| **Micro Live-Pilot** | **`$500`** | Shadow-replacement / survivability, skip-rate, and dust diagnostic (`$500` skip alone is **not** an alpha veto) |

---

## 3. Modeling Structures, Horizons & Dynamic Hierarchy

- **Four cross-asset structures** (no forced uniform pooling): (1) shared mechanism / shared params, (2) shared mechanism / per-asset params, (3) partial sharing / market-state conditioning, (4) independent single-asset, single-side systems (e.g., ETH-only, SOL-short, BTC-long) conditioned on causal market context.
- **Short-horizon priority (`6h-3d`):** Prioritize `1-3d` holds clearing `~20 bp` RT taker cost; reserve `6-24h` for selective high-move impulse/event triggers with high `CASH` abstention.
- **Adaptive budget & four-tier dynamic hierarchy:** Pre-register each wave's hypothesis and comparator; report correlated `M_eff`, DSR, block bootstrap, and plateau stability as risk diagnostics (never mechanical vetoes). Prefer simpler structure on equal after-cost economics across Tier 1 (static robust) -> Tier 2 (light causal conditioning) -> Tier 3 (adaptive refitting/allocation) -> Tier 4 (learned/nonlinear), separating feature (`1H-30D`), decision (`5m-4H`), hold (`6H-21D`), and update (`1D-1M`) timescales.

---

## 4. Six Hard Anti-Overfitting, Salvage & Tail-Risk Rules

Every new research proposal or portfolio revision must obey all six rules:

1. **Economic Mechanism First:** Pre-declare the counterparty transfer mechanism, why conditional moves clear `>= 20 bp` RT taker cost, expected hold horizon, and explicit failure regime. Pure indicator-grid mining is banned.
2. **Controlled Sub-Factor Salvage vs Permanent Tombstones:**
   - **Permanently banned illusions:** `k0` same-bar maker fills, per-bar LLM pruning / Gate A LLM exit, `T06` zero-fee promo, `T07` 40bp 2-leg RV pairs, and rename-only retries of closed standalone identities.
   - **Permitted salvage (role change only):** Extracting a physical factor from a closed strategy is allowed only when its role changes (e.g., standalone entry -> risk-off gate, dynamic exit, or cross-factor filter) with declared failure-bypass rationale and positive paired ablation lift.
   - **Data wall:** Active DEV `< 2026-04-01 UTC`, zero S3/S4 historical backtest inputs, and `signal_release_verified=False` caveats retained on `oi_metrics`/`funding` (never sole unverified trigger).
3. **Complexity & Ledger Discipline:** Core free parameters `<= 4` per standalone sleeve (`<= 2` added per pluggable module). Log every tested run (PASS/FAIL/INVALID) in immutable `R7` ledgers; never mix disjoint-window means with pooled daily series.
4. **Robustness & Hard Risk Ceilings:** Perturb core continuous params `±20%` (mean Sharpe retention `>= 70%`, no negative cliff); report recent regimes (`2025H2`, `2026Q1`) explicitly; prove paired `Control` ablation lift. Hard `L3` ceilings: solo `max_peak_dd_pct <= 28%` / `peak_leverage <= 1.5x`; portfolio `max_peak_dd_pct <= 20%` / `peak_leverage <= 2.0x`. Report worst 1D/7D loss, max underwater days, `ex-Top-3 > 0`, `min_maint_headroom_usdt`, and worst-5%-day joint left-tail correlation.
5. **Execution Realism & Causality:** Pass prefix-truncation `0`-diff causality tests, enforce exact parquet/manifest hash admission before decoding, respect Studio's `1%` 5m participation cap + causal liquidity floor on alts, inherit `retry_clock_ms = HOUR_MS`, close `FLAT_CLEAN` (`valid=True`), and stay positive at `15 bp/side` and `2x` funding.
6. **Consumed-DEV Honesty:** Passing DEV yields `DEV_FINALIST` only — never live eligibility.

---

## 5. Exogenous Information Policy (`S1-S4`)

| Tier | Scope | Backtest Policy |
|---|---|---|
| **S1 — Market Crowding** | Binance panel fields (`funding_rate_hour`, `prem_mean`, `oi_value_usdt`, `count_long_short_ratio`, taker flows) | Light filters/interactions only; retain `signal_release_verified=False` on `oi_metrics`/`funding` |
| **S2 — Macro, US Equities, Flows & Calendar** | `SPY`, `QQQ`, `VIX`, `DXY`, `US10Y`, `COIN`, `MSTR`, stablecoin supply, Spot BTC ETF net flows, FOMC/CPI/NFP calendar (`exogenous_s2_v1`, `exogenous.py`) | Admissible PIT feed (`available_ms <= decision_ms`, `< 2026-04-01 UTC`); must prove paired ablation lift |
| **S3 — Social Attention** | X / Reddit / search buzz | Deferred (no clean 4-year PIT archive) |
| **S4 — Unstructured News & LLM Semantics** | Policy, regulatory, and project news | **Advisory ONLY (`Infra 2.0` Option C-lite) — NEVER a historical DEV backtest input** |

---

## 6. Current Stage Status & Next Execution Path (`2026-12-25`)

- **Completed Offline Milestones (full SHAs & receipts in [PROJECT_STATE](PROJECT_STATE.md)):** `Studio V1` (`13f170f`) -> Batch 1 (`9d4aa49`) & S1/S2 (`ea61dd2`) -> Hardening/`spawn+mmap` (`adb1c4c`, `ACCEPTED_OFFLINE`) -> Swarm R1 (`3193db9`) & R2 (`adc4668`/`829fb68`) -> `FOUND-R` (`bfc3e88`) & `S-PACK-1/2` (`15d3923`/`730ac55`) -> Pack A + Sweep R2 (`15c1134`, `ACCEPT_WITH_ADVISORIES`) -> Data Integrity R1/R1B (`ab5f82c`, rebuilt `studio_ref_panel_v2` + 56-partition repaired 5m tape) -> Global Revalidation V1 (`e252960`, 123/123 reconciled, 299 jobs) -> Consolidated Astra Stage QA (`QA-STAGE-CLOSEOUT-ASTRA-20261225` + `P1-R1` `25/25` seals closing `BREADTH` & `RANK` offline).
- **Admitted DEV Finalists (isolated `$5k J3` preparation ONLY):**
  1. **`SP2_DEFENSIVE_RB5_R1B_3M` (primary `$5k`):** `+154.35%` net, Sharpe `1.987` (`+0.192` vs ES), PeakDD `6.03%`, `RECENT` `1.451` vs `1.389`.
  2. **`SP2_BALANCED_RB5_R1B_3M` (secondary `$5k`):** `+227.17%` net (`+18.81pp` vs ES), Sharpe `1.858`, PeakDD `9.22%` (`RECENT` `1.318` vs ES `1.355`; ES preferred at `$500`).
  - `SP2_ALPHA_SC4_R1B_3M` remains `HOLD`; `0` non-SP2 single strategies clear both `Sharpe >= 1.20` and `max_corr < 0.60` (min max-corr `0.7706`).
- **Immediate Track 1 Execution Sequence:**
  1. **Isolated `J3` Export & Parity (`P0`):** Explicitly encode the `SPACK1_TA2_REF_3M_H42` swap (currently injected in Global V1 `phase3a/run_phase3a_native.py`) into `studio.export` for `DEF-3M` and `BAL-3M`, resolve/bound `G1_EPS` (`1e-12` exposure epsilon) if needed, emit `candidate_manifest.json` + pure-stdlib `StrategyPluginV2` pinned to `studio_ref_panel_v2`, and verify `0`-diff Research↔Runtime replay in `-I -S -B` isolation with opposite-family QA.
  2. **Non-Blocking P2 Cleanup (`P1`):** Address remaining diagnostic P2 items (`FUNDING`, `BTC_SHARE`, `CLOCK`, `FEES`, `SUMMARY`) cleanly without altering sealed historical packages.
  3. **Deferred (`P2`):** `S-PACK-3` discovery and broad platform refactoring wait until the selected candidate and an Owner-authorized pilot (`L4 Shadow` / micro live-pilot) are operational.
