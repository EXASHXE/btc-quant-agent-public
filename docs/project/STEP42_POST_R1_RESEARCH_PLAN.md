# QUANT — Active Strategy Research Charter & Execution Plan

**Status:** Canonical Active Research Charter & Plan (reconciled 2026-12-24 UTC+08) · **Platform:** `quant_research.studio` (`adb1c4c` over `13f170f`, `studio-1-r3.2`, **`ACCEPTED_OFFLINE`** via independent Neon QA, safe `spawn + mmap` `workers=4–6` verified `0`-diff)
**Boundaries:** `DEV < 2026-05-01 UTC` (`[2021-12-01, 2026-04-01)` UTC active; April 2026 mixed-wall pre-open denied) · Sealed Holdout (`>= 2026-05-01 UTC`) LOCKED · `TRADE_MODE=DISABLED` · `CASH` incumbent · No Registry promotion or `git push` without explicit Owner approval.

---

## 1. Scientific Invariants & Research Posture

Timeless scientific rules preserved from prior research cycles (archived R2.2 charter in `docs/archive/legacy/project/STRATEGY_RESEARCH_2_2_BLUEPRINT.md`):

- **Causal pre-action state:** Every feature, rank, threshold, and sizing input must be strictly measurable prior to decision time (`available_ms <= decision_ms`); forming bars and post-fill outcomes are strictly forbidden.
- **No hindsight training:** Never select parameters, assets, or regimes using future realized paths or unlogged manual filtering; preserve all negative results, closed identities, and immutable trial ledgers (`M_global=34`, `M_2.0=1`, `R2.1 seq 2-313`, `M_v21=16/18`, `ABC=137`).
- **Exact-5m adverse execution fidelity:** All authoritative economic verdicts run on `quant_research.studio` over accepted PACK-1 R2 exact-5m physics (`3e7e528`) with conservative mark-price, funding, liquidation, fee (`10` / `15 bp/side` taker), and lot/min-notional rounding rules.
- **Strict `L1 / L2 / L3` separation:** Separate predictive evidence (`L1`), paired decision lift (`L2`), and continuous compounded account value (`L3`), while surfacing lightweight `L2` small-account executability diagnostics (lot granularity, min-notional, skip rate, step distortion, cost headroom) before expensive `L3` runs.
- **One-shot confirmation discipline:** Consumed DEV (`[2021-12-01, 2026-04-01)` UTC) cannot serve as fresh out-of-sample proof. Any candidate proposed for live promotion requires independent opposite-family QA and fresh post-design forward confirmation or Owner-authorized one-shot Holdout.
- **Core posture:** Broad exploration, deep verification, light governance, economic value first. Even **one reliable single-asset, single-side system** surviving exact after-cost execution and independent QA counts as success.

---

## 2. Standard 3-Tier Capital Evaluation Convention

All `studio` L2/L3 evaluations use the Owner's 3-tier capital standard (`DEFAULT_CAPITALS = (500, 1000, 5000)`):

| Tier | Capital | Role in Decision Funnel |
|---|---:|---|
| **Primary Acceptance** | **`$5,000`** | Objective strategy acceptance and comparator ranking |
| **Intermediate Scaling** | **`$1,000`** | Mid-tier compounding and rounding sensitivity check |
| **Micro Live-Pilot** | **`$500`** | Shadow-replacement / survivability, skip-rate, and dust-handling diagnostic (`$500` micro-skip friction alone is **not** an alpha veto) |

---

## 3. Single-Asset & Short-Horizon Elevation (P0)

### 3.1 Four Modeling Structures
Support all four cross-asset structures without forcing uniform multi-asset pooling:
1. **Shared mechanism / shared parameters** across assets.
2. **Shared mechanism / per-asset parameters** reflecting distinct microstructure or volatility regimes.
3. **Partial sharing / asset conditioning** (shared core signal modulated by asset- or market-level state).
4. **Fully independent single-asset, single-side systems** (e.g., ETH-only, SOL-short, BTC-long) permitted to condition on full-market causal context (breadth, BTC anchor, relative flow/basis).

### 3.2 Short-Horizon Priority (`6h–3d`)
- Prioritize **`1–3d`** holding horizons where signal-to-cost ratio naturally clears exchange fees.
- Reserve dedicated exploration space for **`6–24h`** horizons under `~20 bp` round-trip taker cost (`10 bp/side`): favor large conditional moves, selective event/impulse triggers, and high `CASH` abstention.

---

## 4. Adaptive Budget & Four-Tier Dynamic Hierarchy

- **Adaptive search accounting:** No hard caps on trial count or parameter breadth; pre-register each wave's hypothesis, comparator, and initial budget; log manual filters and coin/side picks in search degrees of freedom; report correlated cluster `M_eff` and Nested Walk-Forward (causality check, not fresh OOS). Use DSR, block bootstrap, and plateau stability as risk diagnostics, never mechanical vetoes.
- **Four-tier dynamic mechanism hierarchy** (cross-tier exploration allowed without sequential gating; every dynamic component must prove after-cost value via ablation; prefer simpler structure on equal net economics):
  - **Tier 1 (Static robust):** Broad parameter plateaus, absolute thresholds, volatility normalization.
  - **Tier 2 (Light causal conditioning):** Rolling quantiles with absolute floors, parameter ensembles, exogenous regime filters.
  - **Tier 3 (Adaptive refitting & allocation):** Rolling refits, dynamic factor weights, regime-driven switching.
  - **Tier 4 (Learned & nonlinear policies):** Online learning, nonlinear decision models.
- **Four decoupled timescales:** Separate (1) feature windows (`1H–30D`), (2) decision cadence (`5m–4H`), (3) holding horizons (`6H–21D`), and (4) parameter update cadence (`1D–1M`).

---

## 5. Research Tracks (`R0–R8`) & Execution Sequence

| Track | Priority | Scope & Rules |
|---|---|---|
| **`R0`** | **P0 · ACCEPTED_OFFLINE** | Batch 1 Tier 1 exact-5m `$5,000` pass (`PKG-STUDIO-BATCH1-REPRO @ 9d4aa49`) and consolidated hardening/perf patch (`PKG-STUDIO-HARDEN-PERF @ adb1c4c` over merged `8ede1d6`) completed and independently **`ACCEPTED_OFFLINE`** via Neon opposite-family QA (`0` P0/P1, `2` P2 operational notes: restore archived read-only `REF` 1h panel before Swarm; new alt-coin policies inherit `retry_clock_ms = HOUR_MS`). `spawn + mmap` `workers=4–6` verified `0`-diff (`3.64x` L3 / `2.67x` L2 speedup). |
| **`R1`** | **P0** | Single-asset / single-side discovery across BTC, ETH, and SOL (all 4 modeling structures, including mandatory native long-only + native short-only asymmetric mechanisms). |
| **`R2`** | **P0** | Short-horizon discovery (`1–3d` primary; dedicated `6–24h` selective high-move slot; semivariance/jump asymmetry via `up_rv_5m`/`dn_rv_5m` and `gk_5m` vs `rv_5m`). |
| **`R3`** | **P1** | Medium-horizon discovery (`3–21d`) and liquidity-aware cross-asset lead-lag / rotation. |
| **`R4`** | **P0 / P1** | New alpha families, Controlled Sub-Factor Salvage (role-changed physical factors from `TIER_3_CLOSED` with paired ablation; zero strategy renames), and light **S1/S2 Exogenous PIT Information Integration** (`PKG-STUDIO-EXOGENOUS-S2 @ ea61dd2`: `studio/data/exogenous.py`, 10 sealed PIT series, NYSE session calendar, paired `SYS-A1` ablation). |
| **`R5`** | **Cross-Cutting P0** | Complete 7-link system design, **`Type B` Pluggable Modules** (regime gates, dynamic exits, sizing throttles), and `Stage 2.5` cross-track component synthesis with ablation proof. |
| **`R6`** | **Conditional P0** | Multi-tier (`$5,000 / $1,000 / $500`) and unified-account portfolio construction with worst-5%-day joint left-tail correlation checks; retain single-system path if only one survives. |
| **`R7`** | **Cross-Cutting P0** | Permanent `studio` experiment registry + immutable cryptographic receipts (`studio-1-r3.2`, `workers=4–6` accepted on `adb1c4c`). |
| **`R8`** | **Parallel P0** *(Owner-gated)* | Zero-capital `L4 Shadow` / `$500` micro live-pilot via `studio.export` -> `StrategyPluginV2` upon explicit Owner authorization; judge sufficiency by independent trades, regime coverage, and statistical uncertainty. |

**Execution Sequence:** (1) `PKG-STUDIO-HARDEN-PERF @ adb1c4c` (`ACCEPTED_OFFLINE`) -> restore read-only frozen `REF` 1h panel from Wave 2 archive; (2) execute **Two-Wave Heterogeneous Swarm (`PKG-STUDIO-SWARM-R1`, Charter V1.1)** — Round 1 broad screen + `Stage 2.5` cross-track component synthesis -> Round 2 targeted deep surgery on Top 3–4 promising partial survivors (`40%` `R1+R2` · `20%` `R3+R4` · `15%` `R5` · `15%` `R6` · `10%` `R7`, reallocated freely by evidence); (3) run 3-tier (`$5k/$1k/$500`) `L3_audit` + opposite-family `Astra Local` QA on Top 1–3 finalists only; (4) export surviving candidates (`0–3`) to `StrategyPluginV2` for `J3` parity and Owner-gated `R8` Shadow / live pilot (`CASH` remains incumbent throughout).

---

## 6. Heterogeneous Swarm Round 1 Charter (V1.1) & Exogenous S1–S4 Policy

### 6.1 Heterogeneous Swarm Round 1 (`PKG-STUDIO-SWARM-R1` — Charter V1.1 Locked)

Ideation (high creative freedom, zero repo-core mutation, zero heavy compute lock) is strictly decoupled from `Studio` validation (single deterministic funnel on `adb1c4c`, immutable `R7` ledger). **All Neon roles route explicitly to `AGY-B` (`agy_b`); Astra routes to `Codex` (`codex`).** Brainstormers output two composable asset types: **`Type A` (Standalone Sleeve)** and **`Type B` (Pluggable Module: regime gate / dynamic exit / risk sizer / salvaged risk factor)**.

#### A. Roster, Routing & Expanded Breadth Mandates

| Node ID | Provider / Model / Effort | Research Mandate (Direction & Breadth Coverage, Not Rigid Templates) | Output Boundary |
|---|---|---|---|
| **`SWARM-R1-BRAIN-N1`** | `agy_b` · `gemini-4-neon` (`xhigh`) | **`R1` Single-Asset / Single-Side & Native Asymmetry:** Break symmetric multi-asset rules across `BTC` (macro/ETF slow trends), `ETH` (relative lag/trap regimes), and `SOL` (high-beta crowding & blow-off exhaustion). **Mandatory breadth quota:** include at least **1 native long-only + 1 native short-only** distinct economic mechanism with explicit `CASH` abstention | 3–5 Proposal Cards (`Type A` primary; optional `Type B`) |
| **`SWARM-R1-BRAIN-N2`** | `agy_b` · `gemini-4-neon` (`high`/`xhigh`) | **`R2` Short-Horizon Impulse & Volatility Asymmetry (`1–3d` primary, selective `6–24h`):** Exploit under-explored local fields (**`up_rv_5m` / `dn_rv_5m` semivariance asymmetry** and **`gk_5m` vs `rv_5m` jump/shadow structure**), volatility compression/expansion, post-impulse continuation vs liquidity-vacuum exhaustion, targeting `A1`'s `2025H2–2026Q1` slowdown | 3–5 Proposal Cards (`Type A` + `Type B` exit/vol modules) |
| **`SWARM-R1-BRAIN-N3`** | `agy_b` · `gemini-4-neon` (`high`/`xhigh`) | **`R5/R6` S2 Macro/US-Equity/Flow Conditioning & Dynamic Exits/Sizing:** Exploit **`nyse_session_bounds_ms`** (`09:30/16:00 ET` session transitions), **stablecoin supply acceleration**, **Spot BTC ETF net-flow momentum/exhaustion**, **`COIN`/`MSTR` vs `BTC` divergence**, and `QQQ`/`VIX`/`US10Y`/pre-known `FOMC-CPI-NFP` windows (including solving `QQQ` risk-off's `59.1%` drawdown while preserving its `80.0 bp/s` BE) | 3–5 Proposal Cards (`Type B` pluggable modules primary + `Type A`) |
| **`SWARM-R1-BRAIN-A1`** | `codex` · `gpt-6.3-astra` (`high`/`xhigh`) | **`R3/R4` Cross-Sectional / Lead-Lag / Portfolio Synthesis + Adversarial Reviewer:** (1) Propose cross-asset lead-lag diffusion (`BTC -> ETH/SOL`, `COIN/MSTR -> Crypto`), liquidity-aware 24-symbol rotation (causal volume floor respecting `1%` 5m caps), salvaged risk-off switches, and low-left-tail-corr sleeves; (2) **adversarially triage `N1–N3` proposals** before coding | 3–5 Proposal Cards (`Type A` / `Type B`) + Adversarial Triage Brief |
| **`SWARM-R1-VAL-MGR`** | `agy_b` · `gemini-4-neon` (`medium`) | **Unified Validation Pipeline Manager (sole `Studio` runner on `adb1c4c`):** Implement lean plugins & causal unit tests, run the 5-stage funnel (incl. `Stage 2.5` cross-track synthesis, `workers=4` under R5 `flock`), append every run to `R7`, and publish Round 1 Leaderboard + Partial-Survivor Deep-Dive Handoff for Round 2 | `SWARM_R1_LEADERBOARD.md`, `SWARM_R1_LEDGER.jsonl`, `FAILURE_ATTRIBUTION_R1.md` |
| **`FINALIST-QA`** | `Astra Local` *(opposite-family)* | Engaged **selectively** for Top 1–3 finalists only (`$5k/$1k/$500` `L3_audit`, Nested WF, export parity) | Independent QA Receipt |

**Champions to beat (`$5,000` Exact-5m Arm `X`, verified on `adb1c4c`):** Single-system champion `ABC_A1_A2REG_TRAIL_35V` (`FULL +250.25%`, `Sh +1.333`, `BE 72.5 bp/s`, `15bp +230.21%`, **causal running-peak DD `24.75%`** / fixed-capital DD `52.80%`, `0/0` valid; weakened in `2025H2 +4.21%` / `2026Q1 +3.80%`) and portfolio champion `ABC_PORT_3SYS_EQ_A1R_S1_B1` (`3/3` clean `0/0`, `3W` comp `+138.46%`, `Sh +1.603`, `Recent +52.53%`, running-peak DD `11.45%`, `15bp +89.41%`). Any independent mechanism or pluggable module delivering positive recent (`2025H2–2026Q1`) alpha, low left-tail correlation (`corr < 0.50` overall + improved crisis tail), or verified `R/PeakDD` ablation lift counts as a high-value discovery.

#### B. Six Hard Anti-Overfitting, Controlled Salvage & Tail-Risk Discipline Rules (Non-Negotiable)

Because DEV (`[2022-01-01, 2026-04-01)` UTC) has already absorbed `570+` prior trials (`M_global=34`, `M_2.0=1`, `R2.1=312`, `M_v21=18`, `PACK2=73`, `ABC=137`), every Swarm proposal and validation run must obey all six rules:

1. **Economic Mechanism First:** Pre-declare the counterparty transfer mechanism, why conditional move clears `>= 20 bp` RT taker cost, expected hold horizon, and the explicit failure regime. Pure indicator-grid data mining is banned.
2. **Controlled Sub-Factor Salvage vs Permanent Tombstones & Data Wall:**
   - **Category A (Permanently Banned Illusions — zero revival):** `k0` same-bar maker fills, per-bar LLM pruning / Gate A LLM exit, `T06` zero-fee promo artifact, `T07` 40bp 2-leg RV pairs, and rename-only retries of closed standalone strategies (`TIER_3_CLOSED`).
   - **Category B/C (Controlled Sub-Factor Salvage — permitted ONLY on role change):** Extracting an individual physical factor from `TIER_3_CLOSED` is **explicitly allowed** if and only if its role changes (e.g., from standalone entry to risk-off gate, dynamic exit trigger, or cross-factor interaction — such as `prem_24h` squeeze gating, `T08` 24-symbol return dispersion inverted into a crash risk-throttle, or `R22 D20 Ridge` continuation-exit ported onto `A1`/`S1`). Requires declaring original failure cause, why the new role bypasses it, and proving positive paired `Control` ablation lift.
   - **Data wall:** Active DEV `< 2026-04-01 UTC` (Sealed Holdout `>= 2026-05-01 UTC` locked), zero S3/S4 historical backtest inputs, and `signal_release_verified=False` caveats retained on `oi_metrics`/`funding` (never sole trigger).
3. **Complexity & Trial Budget Caps:** Core free parameters **`<= 4`** per standalone `Type A` sleeve (**`<= 2`** added parameters per `Type B` module; no hidden piecewise magic thresholds). Round 1 caps: **`<= 16`** raw proposals -> **`Top 6–8`** approved slate after `A1` triage -> **`<= 24`** `L1/L2` variants per mechanism -> **`<= 3`** representative points into `L3_fast` -> **`<= 12`** controlled `Stage 2.5` cross-track combinations. Log **every** tested run (PASS/FAIL/INVALID) in the append-only `R7` ledger.
4. **Robustness Trifecta + Hard Tail / Left-Tail Risk Gates:**
   - **Plateau & Recent Regime:** Perturb core continuous parameters by **`±20%`** — neighborhood mean `Sharpe` must retain **`>= 70%`** of anchor without a negative cliff; report **`2025H2` and `2026Q1`** explicitly; every `Type B` module must beat its unmodified `Control` in paired ablation.
   - **Hard Risk Ceilings & Tail Metrics (mandatory on all `L3_fast` outputs):** Solo sleeve **`max_peak_dd_pct <= 28%`** and **`peak_leverage <= 1.5x`**; portfolio **`max_peak_dd_pct <= 20%`** and **`peak_leverage <= 2.0x`**. Report **`Worst 1D / 7D` loss**, **`Max Underwater Days`**, **ex-Top-3 trades PnL > 0** (anti-outlier), **`min_maint_headroom_usdt`**, and **worst-5%-day joint left-tail correlation** when evaluating portfolio additions (must genuinely reduce combined `max_peak_dd_pct` or crisis drawdown).
5. **Execution Realism, Liquidity Floor & Zero Causality Drift:** Every new plugin must pass prefix-truncation `0`-diff causality tests (zero `.bfill()`, zero `next_5m_*`/`v2_fill_*`, S2 `available_ms <= decision_ms`), respect Studio's `1%` 5m volume participation cap, embed a **causal liquidity floor** (e.g., rolling 7d volume filter or netted scaling) whenever trading non-major alts, inherit `retry_clock_ms = HOUR_MS`, and close flat cleanly (`valid=True` required for leaderboard eligibility). Advancing candidates must stay meaningfully positive at **`15 bp/side`** (and **`2x Funding`** for multi-day holds).
6. **Consumed-DEV Honesty:** Passing all DEV gates grants **`DEV_FINALIST`** status only — never live eligibility. Live promotion requires opposite-family 3-tier `L3_audit` plus real-time zero-capital **`L4 Shadow`** forward observation on `Infra 2.0` or Owner-authorized One-Shot Holdout.

#### C. Dual-Asset Proposal Card (`Type A`/`Type B`), `Stage 2.5` Synthesis & Two-Wave Depth Loop

- **Required Proposal Card fields (all 4 brainstorm tracks):** `proposal_id`, `track`, `asset_type` (`TYPE_A_SLEEVE` | `TYPE_B_MODULE`), `archetype` (`shared` / `per_asset` / `regime_cond` / `single_asset_single_side` / `pluggable_module`), `universe`, `horizon_target`, `economic_mechanism`, `failure_regime`, `tombstone_diff`, `salvaged_factor_rationale` (mandatory if salvaging a `TIER_3_CLOSED` physical factor; else `NONE`), `required_inputs`, `signal_and_exit_spec`, `liquidity_and_risk_guard`, `free_params` (`<= 4` for `Type A`, `<= 2` for `Type B`, with preset `±20%` plateau grid), `ablation_control`, and `expected_be_bps`.
- **5-Stage Validation Funnel (`AGY-B · Neon medium`, `workers=4` under R5 `flock` on `adb1c4c`):**
  1. **Gate 0 (Adversarial Triage):** Controller + `A1` audit all raw `Type A` & `Type B` cards -> lock `Top 6–8` orthogonal `proposal_id`s.
  2. **Stage 1 (Lean Plugin + `L1/L2` Fast Screen):** Code minimal `studio/sdk` plugins + causal truncation tests -> run `L1/L2_shift_left` (`<= 24` variants/mechanism); drop fee-negative or zero-lift ideas immediately.
  3. **Stage 2 (`$5,000` `L3_fast` + Stress + Plateau + Tail Risk):** Run `<= 3` representative points per `Type A` survivor and paired `Control vs Module` tests per `Type B` module (on `ABC_A1_A2REG_TRAIL_35V` / `ABC_S1_BASE_48H` / `SYS-A1`) at `$5,000` exact-5m E/X (`10 bp/s`) -> verify `valid=True`, `15 bp/s`, `2x Funding`, `±20%` plateau, and all hard tail-risk gates.
  4. **Stage 2.5 (Cross-Track Component Synthesis, `<= 12` Controlled Combinations):** Assemble Top 3 surviving `Type A` entry sleeves × Top 2–3 verified `Type B` gates/exits/sizers into unified multi-component systems; every added component must prove positive `R/PeakDD` or tail-risk ablation lift.
  5. **Stage 3 (Unified Portfolio Assembly + Round 2 Deep-Dive Handoff):** Combine orthogonal systems via left-tail correlation + vol-parity/equal-weight netting against `ABC_PORT_3SYS_EQ_A1R_S1_B1`, seal `R7` ledger, publish Round 1 Leaderboard & `FAILURE_ATTRIBUTION_R1.md` flagging **Top 3–4 promising partial survivors** (real L1/L2 edge degraded by turnover, drawdown, or subperiod drag) for **Round 2 Targeted Deep Surgery**, and promote Top 1–3 `DEV_FINALIST`s to `Astra Local` for 3-tier `L3_audit`.

### 6.2 Light Exogenous Information Policy (`S1–S4`)
Keep exogenous work lightweight and grounded in point-in-time (`available_ms <= decision_ms`) data hygiene without building a second backtest engine:

| Tier | Scope | Backtest Policy | Implementation Owner & Scope |
|---|---|---|---|
| **S1 — Market-Implied Crowding** | Existing Binance panel fields (`funding_rate_hour`, `prem_mean`, `oi_value_usdt`, `count_long_short_ratio`, `taker_buy/sell_volume`, `spot_taker_buy/sell_volume`) | **Light reuse only** (filters/interactions; zero re-runs of falsified standalone `TIER_3` S1 identities; retain `signal_release_verified=False` on `oi_metrics`/`funding` until latency verified) | Minimal exposure in `studio/data/panel.py` (no standalone heavy package) |
| **S2 — Macro, US Equities, Flows & Event Calendar** | `SPY`, `QQQ`, `VIX`, `DXY`, `US10Y`, `COIN`, `MSTR` + Stablecoin supply change + Spot BTC ETF daily net flows + objective FOMC / CPI / NFP release calendar | **P0 Backtestable PIT Feed** — zero LLM leakage, orthogonal to crypto OHLCV, and establishes US-session calendar alignment for future US-equity contracts. Must prove after-cost lift via paired ablation (`Control` vs `Regime / Entry / Exit / Sizing`). | **`Neon` (`medium`/`high`)** — lean read-only `studio/data/exogenous.py` (`~120–200 LOC`), `< 2026-05-01 UTC` wall, SHA-256 manifest, strict `available_ms <= decision_ms` as-of join |
| **S3 — Social Media Attention** | X / Reddit / search buzz | **Deferred** (no clean 4-year PIT archive without deletion/timestamp bias) | None in Phase 1 |
| **S4 — News & LLM Event Semantics** | Unstructured news, policy, regulatory & project events via LLM | **Advisory reference ONLY — NEVER a historical backtest strategy input** (prevents pretraining hindsight leakage on 2022–2026Q1 events) | Future forward-only sidecar feeding `Infra 2.0` AI Option C-lite risk/context analysis |

## 7. Post-R1B targeted global revalidation and consolidated QA (planning, 2026-12-25 UTC+08)

Preserve current strategy selection and evidence; defer broad platform refactoring until the current selection and an explicitly authorized pilot are operational. Controller's proposed lean `PKG-STUDIO-GLOBAL-STRATEGY-REVALIDATION-V1` is not a new execution grant. The baseline is exact `ab5f82c`, R1B manifest and v2 reference hashes in PROJECT_STATE; DEV before 2026-04-01 UTC only, no parameter search, Holdout locked, CASH incumbent.

- Preflight: directly verify spawn manifest propagation, base-panel/cache key binding, fail-closed missing manifest, v2 breadth binding, prior failure witnesses and frozen anchors. Repair only evidenced high-priority defects before batching.
- Reuse the existing 52-family historical inventory (17 Tier 1, 12 Tier 2, 23 closed Tier 3); incrementally add Batch 1, S1/S2, Swarm R1/R2, S-PACK-1/2 and R1B. Keep defect-to-lineage impact matrix. Replay existing registered Studio plugins at frozen parameters and targeted Tier 2 where repaired data or capital convention plausibly mattered; leave scientifically rejected unaffected Tier 3 closed. No indiscriminate legacy adapter rebuild or new optimization.
- Use existing Studio/R5; proposed Controller + one light inventory worker + one R5-exclusive replay worker; standalone top-level tasks only. Distinguish CONFIRMED_KEEP, RECOVERED, FALSE_POSITIVE, CONFIRMED_DROP, RE_RANKED and BLOCKED; old and new receipts retained. Compare ES vs 3M portfolio variants mutually exclusively, identical clocks/capital/stress and no double-counted sleeves.
- Compact artifacts: structured research registry/defect matrix/replay/candidate delta, SHA256SUMS, global revalidation report, updated candidate ranking and single stage QA brief. All results provisional until one consolidated opposite-family Astra XHigh stage review covers Harden R1 research/infra, R1/R1B and revalidation (no per-subpackage duplicate review). No J3/export, Registry/Holdout or live promotion on worker completion.
