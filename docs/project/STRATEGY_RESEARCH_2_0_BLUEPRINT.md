# QUANT Strategy Research 2.0 — Locked Master Blueprint (V1.2)

**Document ID:** `BLUEPRINT-QUANT-R20-V1.2-LOCKED`  
**Status:** `OWNER_LOCKED_BASELINE` (Locked 2026-12-12 UTC+08)  
**Supersedes:** `BLUEPRINT-QUANT-R20-A00-ASTRA63-V1` and `BLUEPRINT-QUANT-R20-A00-ASTRA63-V1.1` (reconciled synthesis of Astra V1.1 with joint Neon/Sol review amendments and Owner auto-execution planning premise)  
**Provenance:**
- **Upstream Design (`A-00`):** Codex planning thread (requested `gpt-6.3-astra` at `xhigh`; `ordinal:1` executed `gpt-6.3-astra`, `ordinal:2` delivered `BLUEPRINT-QUANT-R20-A00-ASTRA63-V1.1` with provider `executedModel` telemetry `UNKNOWN`; zero repo/doc/data writes, zero real-data or Holdout reads).
- **Independent Opposite-Family Review:** Gemini 4 Neon WEB `QA-NEON-R20-A00-BLUEPRINT-20261212-R2` (`ACCEPTED_FOR_OWNER_LOCK`, `0` blocking findings, phase-local items `NB-01..NB-06` and `ADV-01`).
- **Joint Peer Concurrence:** Sol WEB (`RECOMMENDED_FOR_OWNER_LOCK_WITH_PHASE_LOCAL_ACTIONS`, 8-point joint concurrence).
- **Downstream Planning Premise:** Future system supports **automated order execution + rapid human response**. This premise informs research representation and roadmap priority only; it grants **no** live trading, Holdout, trial, or deployment authority.

**Code & Authority Pins:**
- Research 2.0 code baseline: `research/foundation` at `ceb4b9d9575dc10c148e7f30df9b2b743119cfc8` (`40` Python source files / `17,558` LOC).
- Core engineering baseline: `main` / `origin/main` at `5488078ddfaaa797b5ff3a09b183bf1481be5041` (5 frozen B2 files unchanged from `f0e8e9e`).
- Research 1.0 archive: immutable Git tag `archive/research-1.0-v1.5-final` and branch `archive/research-1.0` at `2c370ae`.
- Companion Charter: [STRATEGY_RESEARCH_2_0_CHARTER](STRATEGY_RESEARCH_2_0_CHARTER.md) (`CHARTER-QUANT-RESEARCH-2.0-FINAL`).
- Qualification authority: [RESEARCH_REGISTRY](../RESEARCH_REGISTRY.md) and machine-readable `configs/research_registry.json` (`v0.3.12`, `OPPORTUNITY_ONLY`, `0` qualified Direction engines).

**Non-Negotiable Invariants:** `M_2.0 = 0` (`legacy_research_1_0_ref: M_global = 34 ARCHIVED_READ_ONLY`) | `HOLDOUT=LOCKED (>= 2026-05-01T00:00:00Z)` | `B2=FROZEN` | `S9=DEFAULT_OFF` | `F2-B=CLOSED` | `TRADE_MODE=DISABLED` | `TRADE_API_KEY=NOT_CONFIGURED` | `HYPEUSDT` excluded from L1–L3 | Zero Tier C feature dependency in qualifying F1–F6 strategies. Locking this document establishes the technical cornerstone for subsequent Research 2.0 workstreams; every data-bearing run, trial, L2/L3 exposure, or runtime integration still requires its separate Owner grant.

---

## Part I — Locked Core Architecture & Scientific Specification (D1–D6)

### 1. Executive Rulings & Reconciled Phase-Local Amendments

| Domain | Locked V1.2 Ruling |
|---|---|
| **D1 — Statistics** | Two frequency-sensitive tiers (`Standard 1h` vs `Swing 4h/1d`). Track A retains core economic/statistical hard gates; regime positivity and parameter perturbations are diagnostics. Six prospective variants per family (`K_explore <= 36`) with transparent K-adjusted DSR. Explicit unit-`1R` vs portfolio-budget MDD basis (`NB-01`). |
| **D2 — Strategies** | Six mechanism-matched base families (`F1–F6`) with 24–120H holding horizons, differentiated explicitly from closed Research 1.0 trials (`#25/#29/#30/#31/#32/#33/#34`). F6 compares relative strength (`A`), residual continuation (`B`), and residual pullback/recovery (`C`). Frozen B2 (`C3`) compared via equal-risk occupied portfolio replay. |
| **D3 — Execution** | Raw `+5m` open-to-initial-stop `1R = |E - S_0|`, outward Decimal tick rounding, all-taker `S1/S2/S5` economics, unconditional next `+5m` open subject only to structural invalidation `d(E - I_t) <= 0` (no `+/-50 bps` band or `10m` expiry). Remaining-quantity funding and chronological precedence. `t+0` latency sensitivity deferred to Phase 4/L4 (`NB-04`). |
| **D4 — ML** | Base-strategy ML overlay implementation deferred to Phase 3 (`ML-04`, `ML-05`, `ML-06`, CPCV, `models.py` E5 fix). Chronological WF1–WF6 primary, single scalar daily objective `J(A)`, must beat both `C0` and `C1`, LINK negative-transfer veto. Native ML Alpha discovery capability preserved under `X3` (not limited to deterministic overlays). |
| **D5 — Engineering** | NumPy `replay.py` primary kernel + Decimal `simulator.py` parity/B2 oracle; lean 5-module `quant_research/v2/` adapter + `exits/`; 4 `replay.py` accounting fixes (`P0-B01..B04`); 4-symbol `LINKUSDT` record validation; linear $O(N_{\text{trades}} + N_{\text{days}})$ Daily MTM (`< 1e-12 R`); `DailyPanel`-first `metrics.py` (`NB-05`); `NB-02` final pre-cutoff bar alignment; 12 synthetic acceptance groups (`T01–T12`); flat 13-field JSONL Ledger 2.0. |
| **D6 — Graduation** | Power-driven L3 Holdout duration (calibrated at Phase 4 freeze per `NB-03`), single-use temporal audit, Phase 4 Feature Parity + live `qty_step`/`min_notional`/`reduceOnly` execution checks (`NB-06`), and 30–45 day L4 Forward Shadow. |

#### Reconciled Phase-Local Actions (`NB-01..NB-06` & `ADV-01`)

| ID | Target Phase | Locked Disposition |
|---|---|---|
| **`NB-01`** | **Phase 0 (`metrics.py`)** | Standalone Track A (`MDD <= 20R`) and Track B (`MDD <= 15R`) gates evaluate on **unit-`1R` per-trade risk**; occupied portfolio, Track B pairing, and `C3` comparator runs evaluate on **`1R` total portfolio risk budget** split `1/S` per symbol (`0.5R / 0.5R` for pairs). Both `RunResult` and `GateResult` record active risk basis explicitly. |
| **`NB-02`** | **Phase 0 (`feed.py` / `T03`)** | Align strictly with `ml_data/normalization.py` and `records.py` (`close_ms = open_ms + width_ms` exclusive interval end; `available_ms >= close_ms`). Under `available_ms < HOLDOUT_CUTOFF_MS` (`1777593600000`), the `2026-04-30T23:55Z..2026-05-01T00:00Z` 5m bar is excluded; the last eligible finalized pre-cutoff 5m bar closes at `1777593300000` (`2026-04-30T23:55:00Z`, 287 bars on `2026-04-30`). Continuity checks treat this boundary as expected without masking interior gaps. |
| **`NB-03`** | **Phase 4 (L3 Freeze)** | Fixed `delta = 0.01 R/day` can yield impractical 3–8 year sample requirements if portfolio long-run daily volatility `sigma_LR >= 0.15 R/day`. At Phase 4 portfolio freeze, Owner calibrates target minimum effect via annualized Sharpe or a `7–12` month ceiling with full disclosure of `MDE_D` and simulated block-bootstrap power. |
| **`NB-04`** | **Phase 1 diag / Phase 4 L4** | Retain conservative `t+5m` open entry in Phase 0/1 to guard against turn-of-hour microstructure bias; add `t+0` (immediate next 5m open) latency sensitivity in Phase 4 / L4 to match automated execution latency. |
| **`NB-05`** | **Phase 0 (`metrics.py`)** | Decouple core daily statistics, common-calendar intersection, gap-respecting block bootstrap, paired portfolio comparisons, and daily Sharpe/PSR/K-adjusted DSR around **`DailyPanel`** as the primary input (`TradeTrace`/clustering as an optional composable layer) so Phase 0 is 100% reusable by `X1` and `X2`. |
| **`NB-06`** | **Phase 4 / Auto-Exec** | Enforce live `qty_step`, `min_notional` (e.g., `STAGED_TREND` 20% tail tranche on BTC requires `>= 50 USDT` -> `>= 250 USDT` total notional), tail-tranche rounding, `reduceOnly` stop updates, and partial-fill reconciliation at Phase 4 graduation and auto-execution sandbox integration. |
| **`ADV-01`** | **Phase 1A (Blind Audit)** | Confirm `funding_oi_crowding_6` sign convention and historical `oi_log_change_6` coverage across `[2021-12, 2026-04]` prior to opening L1 outcomes for `F3`. |

---

### 2. D1 — Statistical Qualification, Exploration & Slim Ledger 2.0

#### 2.1 Common Measurement Panel
- **Pools:** `L1` = `BTCUSDT`, `ETHUSDT`, `SOLUSDT`; `L2` = `LINKUSDT`; historical span `[2021-12-01, 2026-05-01)` UTC (`1,612` reporting dates; 32-day common initialization; earliest common scored date `2022-01-02`; max `1,580` common scored dates).
- **Execution resolution:** `5m`. Primary scenario: `S1`. Primary clustering: `48H` (sensitivities: `72H`, `120H`). Bootstrap: synchronized gap-respecting circular moving-block (`14d` primary, `7d`/`28d` sensitivities, `10,000` replicates, seed `20261212 + block_days`, never crossing invalid-data gaps, no pre-gate rounding).
- **Attribution regimes (reporting only; never lookahead inputs):** `R1` (2022 bear), `R2` (2023 low-vol range), `R3` (2024 expansion), `R4` (2025–Apr 2026 rotation).
- **Additive normalized R metrics:** Mean trade expectancy `mu = sum(r_i) / N`; daily cumulative equity `E_d = sum_{j<=d} x_j`; `MDD_R = max_d(P_d - E_d)`; `Calmar_R = 365 * mean(x_d) / MDD_R`. Undefined metrics never qualify a candidate.

#### 2.2 Frequency Tiers & Qualification Matrix

| Tier | Decision Frame | Typical Holding Horizon | Track A Min 48H Clusters | Track B Min 48H Clusters | L2 LINK Min 48H Clusters |
|---|---|---:|---:|---:|---:|
| **Standard** | `1h` | `24–96H` | `80` | `60` | `30` |
| **Swing** | `4h` or `1d` | `>= 72H` | `50` | `45` | `15` |

*Initial tier assignment:* `F1–F4` and `F6` are `Standard`; `F5` is `Swing`. Tier is locked prospectively and cannot change post-outcome.

| Criterion | Track A — Standalone | Track B — Complement |
|---|---:|---:|
| Frequency-specific 48H cluster floor | Mandatory | Mandatory |
| `S1` net expectancy | `>= +0.05R/trade` | `> 0` |
| `S2` net expectancy (`1.5x` cost) | `> 0` | `> 0` |
| `S5` adverse-only funding | `> 0` | Diagnostic |
| Cluster-`L2WO` (anchored 48H) | `> 0` | Diagnostic |
| Trade-level `L2WO` | Diagnostic | Diagnostic |
| `LOSO` | `>= 2/3` positive (`F6`: ETH & SOL both positive) | Diagnostic |
| Marked `MDD_R` (**unit-`1R` basis**, `NB-01`) | `<= 20R` | `<= 15R` |
| Primary 80% 14d bootstrap lower bound | Expectancy `> 0` | Executed complement DD contribution `> 0` |
| Individual regime positivity & parameter perturbation | Diagnostic | Diagnostic |
| Daily correlation vs frozen qualified primary | Diagnostic | `< 0.30` |
| Executed complement return on primary drawdown days `D_P` | Diagnostic | `mean > 0` (+ disclose `Delta DDContribution`) |
| Equal-risk occupied portfolio `Calmar_R(PB) > Calmar_R(P)` | Diagnostic | Strict improvement (`1R` portfolio budget) |
| Zero-tuning `L2` (`LINKUSDT`) transfer | Mandatory (`S1 >= max(0.01R, 30% of L1)`) | Mandatory (`S1 >= max(0.01R, 30% of L1)`) |

- **Cluster construction:** Sort executed trades by `(entry_open_ms, symbol, event_id)`; anchor non-transitive windows `[a_k, a_k + W)`. `CL2WO` removes the two highest-contributing clusters (ties broken by earliest anchor).
- **Common calendar & occupied portfolio:** Construct per-day `(calendar_date, valid_date, daily_net_r, active_exposure, coverage_reason)` and score multi-strategy comparisons strictly on the intersection `D_G`. Replay occupied portfolio chronologically (`1R` total risk budget, `0.5R` primary + `0.5R` complement split `1/S` across tradable symbols, max 1 active position per symbol across the entire book, exits before entries, tie-break primary -> family_id -> event_id, no intra-cycle risk recycling). Frozen B2 never substitutes for a failed Track A primary.

#### 2.3 Exploration Budget & Slim Ledger 2.0
- **Phase 1 budget:** `6` prospective variants per family (3 structural configs x 2 horizons), `K_explore,max = 36` (`C3` is a fixed comparator). Select at most 1 configuration per family for `L2` (highest 14d bootstrap lower bound among eligible variants; ties by `S2` expectancy, 48H support, variant ID). Publish full family response surface plus raw Sharpe, PSR, discovery-adjusted DSR (`m_primary = max(2, K_explore)`), `K_explore`, and `M_2.0`.
- **Ledger 2.0 (`v2/ledger.py`):** Single append-only JSONL file with 4-field header (`schema: "QUANT_RESEARCH_LEDGER_V2"`, `m_initial: 0`, `legacy_research_1_0_ref: {"m_global": 34, "status": "ARCHIVED_READ_ONLY"}`, `l1_prior_exposure: true`) and 13 flat fields (`seq`, `recorded_at_utc`, `record_type`, `data_pool`, `strategy_id`, `variant_id`, `spec_hash`, `code_commit`, `m_delta`, `m_after`, `result_status`, `evidence_path`, `note`). `record_type` in `{EXPLORATION, PARAM_COMPARE, FROZEN_VERIFY}`; `data_pool` in `{L1, L2_FIRST_EXPOSURE, L2_RECHECK, L3}`. Only `FROZEN_VERIFY` increments `M_2.0` (`m_delta = 1` recorded before first authorized outcome access). No hash chains, cryptography, or crash state machine.

---

### 3. D2 — Six Mechanism-Matched Base Families & Research 1.0 Differentiation

All drifting features use strictly causal per-symbol prior percentile rank `Q_N(x_t)` over `j = t-N .. t-1` (direction-adjusted `Q_N^d`: `Q_N` for `d=+1`, `1 - Q_N` for `d=-1`). Unavailable required features produce abstention.

| Family | Strategy ID | Frame | Tier | Structural Configs (A / B / C) | Horizons | Exit Profile | Structural Invalidation `I_t` |
|---|---|---|---|---|---|---|---|
| **F1** | `R20_F1_TREND_PULLBACK_V1` | `1h` | A | `e_{t-1} >= 0.30`, `|s_{t-1}| >= {0.25, 0.35, 0.45}`, `d(C_{t-1}-C_{t-2}) < 0`, `d(C_t-C_{t-2}) > 0`, `rel_trade_count_20[t] > [t-1]` | `48H / 96H` | `STAGED_TREND` | Pullback bar low (long) / high (short) |
| **F2** | `R20_F2_RANGE_REENTRY_V1` | `1h` | A | `e_{t-1} <= 0.20`; long `p_{t-1} <= {0.10, 0.15, 0.20}`, `p_t >= 0.25`, `C_t > C_{t-1}` (short symmetric) | `24H / 48H` | `FIXED_REVERSION` (`+1.25R`) | Adverse boundary of frozen 20-bar box ending at `t-1` |
| **F3** | `R20_F3_LEVERAGE_UNWIND_V1` | `1h` | B1 | `o_{t-1} > 0`, `e_{t-1} > 0.20`, `Q_168^c(g_{t-1}) >= {0.80, 0.85, 0.90}`, `c*b_{t-1} >= 0`, `c*b_t <= -0.04`, enter `d = -c` (`ADV-01` sign/coverage audit in Phase 1A) | `24H / 48H` | `FIXED_UNWIND` (`+1.5R`) | Adverse extreme of 2-bar reversal formation |
| **F4** | `R20_F4_REALIZED_VOL_RELEASE_V1` | `1h` | A | `e_{t-1} < 0.30`, `w_{t-1} <= {0.15, 0.25, 0.35}`, `v_{t-1} <= 0.75`, `v_t > 0.75`, long `C_t > H_{t-1}` / short `C_t < L_{t-1}` | `48H / 96H` | `STAGED_TREND` | Opposite boundary of pre-breakout bar |
| **F5** | `R20_F5_BASIS_DISLOCATION_V1` | `4h` | B1-Series | `Q_180^c(B_{t-1}) >= {0.85, 0.90, 0.95}`, `Q_180^c(B_t) < 0.80`, `Q_30^c(F_t) >= 0.70` (`mark_index_basis_bps` + 30 distinct funding settlements), enter `d = -c` | `96H / 120H` | `FIXED_BASIS` (`+1.5R`) | Adverse extreme of trigger bar |
| **F6** | `R20_F6_BETA_RESIDUAL_V1` | `1h` | A | ETH & SOL (BTC context, `q_BTC <= 0.50`, `d = sign(m_t)`): **A** multi-bar rel strength `Q_168^d(m)` cross `0.80`; **B** `Q_168^d(m_t) >= 0.80` + `Q_168^d(u_{t-1}) >= 0.85`, `d*u_t > 0`; **C** `Q_168^d(m_t) >= 0.80` + `Q_168^d(u_{t-2}) >= 0.85`, `d*u_{t-1} < 0`, `|u_{t-1}| < |u_{t-2}|`, `d*u_t > 0` | `48H / 72H` | `FIXED_RESIDUAL` (`+1.75R`) | Adverse extreme of preceding 3 completed bars |

*Feature symbol key:* `e_t = trend_efficiency_20`, `b_t = taker_buy_imbalance`, `p_t = donchian_pos_20`, `s_t = ema_slope_20_atr`, `v_t = vol_compression_ratio_6_60`, `w_t = bb_width_pct_rank_60`, `g_t = funding_oi_crowding_6`, `o_t = oi_log_change_6`, `m_t = rel_return_vs_btc_24`, `u_t = btc_residual_return_24`.

#### Research 1.0 Differentiation Matrix

| Family | Closest Closed Research 1.0 Evidence | V1.2 Structural Differentiation |
|---|---|---|
| **F1** | `#32` `S02-V2-ATR-FLOOR` (48H, `+0.0894R/trade`, failed 3/6 quarter rule) | Adds efficiency & participation-reclaim channel (`rel_trade_count_20`), tests `48H/96H` staged trend, full-calendar stability without retired quarter veto. |
| **F2** | `#33` `ML-02B` & `#34` `ML-03C` (24H fixed, weak incremental/robustness) | Explicit range-only efficiency gate, failed-excursion trigger, `+1.25R` reversion target, `24H/48H` comparison before ML. |
| **F3** | `#31` Crowding (4h/120H, limited price-only `L2_PASS`, CI crossing zero) | Requires OI expansion (`o_{t-1} > 0`) + shorter 1h flow-unwind timing (`24H/48H`), direct B2 comparison and zero-tuning LINK transfer. |
| **F4** | `#30` `FLOW_VOL_TREND_V1` (4h/504H, negative paired increment vs no-flow) | Realized-vol compression release before mature trend, removes failed TBI confirmation, shortens capital lockup to `48H/96H`. |
| **F5** | `#25` `N2` funding carry (120H, `-0.0935R/trade`, 0 positive symbols) | Normalized mark/index basis dislocation & re-entry trigger on 4h (`96H/120H`), must stay profitable under `S5` adverse-only funding. |
| **F6** | `#29` `N3` XS momentum (120H, `+0.0265R/trade`, negative LOO) | Separates multi-bar relative strength (`m_t`) from 1h lagged-beta residual (`u_t`), compares continuation vs pullback, single-leg friction only. |

- **Orthogonality & `C3` Frozen B2:** Phase 1C computes daily Pearson/Spearman matrices, co-drawdown, shared-symbol occupancy, and `+/-24H` co-firing (`>= 60%` or daily corr `>= 0.50` flagged; portfolio admission `< 0.30`). `C3` wraps existing `baseline_b2.py` + Decimal `simulator.py` preserving native 5m admission/bands/expiry/6h cap while rebasing to raw-open-to-native-stop `1R` and S1/S2/S5 accounting on equal-risk `1R` total-budget occupied books.

---

### 4. D3 — Unified Execution & Economic Accounting

- **Canonical risk:** `D_raw = E * max(2 * atr_pct_14, 0.012)`; outward Decimal integer-grid stop `S_0` (floor for longs, ceil for shorts); universal denominator `1R = |E - S_0|`; normalized size `Q = w / |E - S_0|`. Targets round away from entry.
- **Verified instrument geometry:** `BTCUSDT` (`tick=0.10, step=0.001, min_notional=50`), `ETHUSDT` (`0.01, 0.001, 20`), `SOLUSDT` (`0.01, 0.01, 5`), `LINKUSDT` (`0.001, 0.01, 20`).
- **Pure taker entry (`v2.contracts.EntrySignal`):** Evaluate on completed bar `t`; freeze direction `d` and structural invalidation `I_t`; execute at next eligible `+5m` open `E` unless `d(E - I_t) <= 0` (or mechanical data/geometry/occupancy/horizon exclusion). No `+/-50 bps` band or `10m` expiry. Legacy `interfaces.EntrySignal` remains untouched for B2. (`NB-04`: `t+0` latency sensitivity added at Phase 4/L4.)
- **Exit profiles:** Fixed profiles (`FIXED_REVERSION +1.25R`, `FIXED_UNWIND +1.5R`, `FIXED_BASIS +1.5R`, `FIXED_RESIDUAL +1.75R`, `EXIT_A_FIXED_TB_24H +2.0R`) and `STAGED_TREND` (`50%` @ `+1.5R`, `30%` @ `+2.8R`, `20%` residual, breakeven at actual adverse entry fill after TP1, 1h Wilder ATR14 x 2 tighten-only next-bar-visible trail, 32-bar warmup). Five archived `ExitContract` hashes in `exit_contract.py` remain immutable.
- **10-step bar execution precedence:** (1) adverse open gap -> (2) scheduled discretionary exit (Phase 3) -> (3) new entry -> (4) strictly interior funding -> (5) intrabar effective stop -> (6) ordered targets if no stop -> (7) breakeven & completed-frame trail updates (next-bar-visible) -> (8) bar-close funding on remaining quantity -> (9) mandatory time-cap exit -> (10) checkpoint evaluation (Phase 3). Entry requires `entry_open_ms + max_hold_ms < pool_end`.
- **Friction & funding:** `S1` (`5 + 1.5 bps/side = 13 bps RT`, signed funding), `S2` (`7.5 + 2.25 bps/side = 19.5 bps RT`, signed funding), `S5` (`13 bps RT`, adverse-only funding `min(0, F_k)`). Funding `F_k = -d * rate_k * mark_k * Q_remaining,k` uses actual outstanding quantity; intrabar stops/TPs precede exact bar-close funding; time exits follow funding; new entries do not pay opening settlement.

---

### 5. D4 — Hybrid ML 2.0 (Deferred to Phase 3; Native ML Discovery Preserved)

- **Base-overlay eligibility:** `ML-04` and `ML-05` apply only to `L1+L2` certified base strategies. Expanding chronological folds `WF1–WF6` (`2023-05` to `2026-04`, 6m validation windows), purge `G = H + 5m`, minimum `40` train / `10` val clusters per usable fold, `>= 5` usable folds, `>= 80` OOF clusters.
- **Locked scalar objective:** `J(A) = mean_d(x_{A,d}^{S1})` (daily marked net R). Require positive paired 14d bootstrap 80% lower bound vs both `C0` and `C1`, improvement in `>= 4` folds, nonnegative aggregate `S2`, and Holm 10% FWER across promotable comparisons. If ML beats `C0` only, adopt deterministic `C1`.
- **`ML-04` (Conditional sizing):** Per-mechanism Ridge (`alpha = 100`, unpenalized intercept, inverse-concurrency weights, fold-local normalization) on 3 inputs `[d * TBI, log(relQuoteVolume_20), d * CVDNorm_20]`; `1.0R` if predicted net R `>= 0.05` else `0.5R`. Fix `models.py` E5 hardcoded `[is_eth, is_sol]` intercepts in Phase 3.
- **`ML-05` (Adaptive exits):** Single checkpoint (`12H` for `24H/48H` caps; `24H` for `72H/96H/120H` caps). Stage 1 deterministic `Exit-C1` flattens at `+5m` when `z_1 <= 0` or `(z_2 < 0 and z_3 >= 1)`. Stage 2 Ridge predicts incremental net value `Y = R_continue - R_flatten`.
- **CPCV & LINK recheck:** 8 contiguous calendar groups (`28` fits, `7` paths) as path-stability diagnostic. Single frozen L1 refit must pass LINK recheck (`J_LINK,new > 0`, `>= 0.90 * J_LINK,C0`, `MDD_LINK,new <= 1.20 * MDD_LINK,C0`); failure vetoes the overlay without LINK tuning.
- **`ML-06` (Portfolio intelligence):** Requires `>= 2` certified strategies with pairwise corr `< 0.30`. Stage 1 deterministic inverse-vol (90d window, 60% cap, 50% haircut at rolling corr `>= 0.60`, gross `<= 1R`, side `<= 0.60R`, drawdown step multipliers `1.00 / 0.75 / 0.50 / 0.25` at `<5R / 5-10R / 10-15R / >=15R`). Stage 2 macro routing deferred until `>= 3` certified mechanisms exist.
- **Native ML Alpha discovery (`X3` alignment):** Per joint Controller reconciliation, Research 2.0 preserves native ML Alpha discovery (unconditional risk/funding/cross-sectional ranking models under Part II `X3`) rather than restricting ML strictly to deterministic strategy overlays, subject to the same chronological CV, deterministic comparators, and separate Owner promotion gates.

---

### 6. D5 — Lean Phase 0 Engineering Contract (`PKG-R20-PHASE0-V2-ADAPTER`)

- **Minimal package layout (zero real strategies, zero ML/CPCV/heavy locks):**
  - `packages/quant_research/src/quant_research/v2/{__init__,contracts,feed,runner,metrics,ledger}.py` and `v2/exits/__init__.py`.
  - Shared-layer surgical fixes in `ml_research/empirical/replay.py` (`P0-B01..B04`: remaining-qty funding, interim staged MTM, chronological bar-close settlement precedence, exclusive `end_ms == HOLDOUT_CUTOFF_MS` + linear $O(N_{\text{trades}} + N_{\text{days}})$ Daily MTM with `< 1e-12 R` conservation) and `records.py` / `_common.py` (4-symbol supported research validation while preserving 3-symbol `SYMBOLS` default).
  - Protected & untouched in Phase 0: `packages/quant_{core,transport,runtime,agent_bridge}/`, 5 frozen B2 files, `exit_contract.py` (5 archived hashes), `ml_data/` (byte-identical to `2c370ae`), and `ml_research/empirical/models.py`.
- **Reconciled Phase 0 contracts:**
  - `NB-01`: unit-`1R` standalone vs `1R`-budget portfolio MDD basis.
  - `NB-02`: final pre-cutoff 5m bar at `close_ms = 1777593300000` (`2026-04-30T23:55:00Z`, 287 bars on `2026-04-30`).
  - `NB-05`: `DailyPanel`-first `metrics.py` interfaces reusable by `X1`/`X2`.
  - Synthetic manifest SHA-256 reference constants pinned to DATA-03/04 (`904f968d...`, `bc2a3cc4...`, `bebe0e6f...`); zero real market-data reads in Phase 0.
- **Twelve synthetic acceptance groups (`T01–T12`):** `T01` foundation & hash compatibility; `T02` synthetic dual-source causal feed; `T03` holdout boundary (`NB-02`); `T04` 4-symbol LINK & outward Decimal geometry; `T05` pure taker `+5m` timing & structural invalidation; `T06` Decimal `simulator.py` parity (`< 1e-12 R`); `T07` stops & staged/trailing exits; `T08` funding & `S1/S2/S5` friction (`P0-B01/B03`); `T09` linear-time Daily MTM (`P0-B02/B04`, 1,612-date calendar, `< 1e-12 R`); `T10` occupied portfolio, `C3`, `NB-01`, `NB-05`; `T11` clustering, `CL2WO`, gap-respecting bootstrap, frequency tiers, Track A/B/L2, K-adjusted DSR; `T12` flat Ledger 2.0 + P-02-scale `1,392,765` synthetic 5m-bar benchmark.
- **Lightweight R5 policy:** `MemAvailable >= 640 MiB`, `OPENBLAS_NUM_THREADS=1`, sequential symbol processing, no external heavy lock file; verified offline via `scripts/qa/run_offline.sh packages/quant_research/tests` and scoped `ruff check`.

---

### 7. D6 — Power-Driven Holdout (`L3`), Feature Parity & `L4` Shadow

- **L3 portfolio freeze & power sizing:** Owner freezes portfolio weights, configs, code/data pins, endpoint `E`, and primary criterion before any post-`2026-05-01` read. Pre-Holdout 14-day long-run daily volatility `sigma_LR` drives required sample `D_req` (`alpha = 10%` one-sided, `80%` target power, verified via centered 14d block bootstrap simulation). Per **`NB-03`**, calibrate target minimum effect via annualized Sharpe or a `7–12` month ceiling with disclosed `MDE_D` at freeze so high-volatility portfolios are not forced into multi-year waits. Primary verdict: `q_0.10(mean_d x_{L3,d}^{S1,*}) > 0` (`10,000` 14d block replicates). Single-use grant consumed on first read; zero reruns.
- **Phase 4 Feature Parity & auto-execution readiness (`NB-06`):** Pure-stdlib `StrategyProtocol` adapter against `packages/quant_core/src/quant_core/strategy_contracts.py`; exact clock/direction/grid parity; continuous feature tol `1e-10 + 1e-8 * |ref|`; ML tol `1e-9 R`; raise live warmups to `>= 80` bars where 60+ bar features apply. Add **`NB-04`** (`t+0` latency check) and **`NB-06`** (`qty_step`, `min_notional` tail-tranche feasibility, `reduceOnly` stop modification, partial-fill reconciliation).
- **L4 Forward Shadow:** `30` days initial (extend to `45` days only if support missing); target `>= 20` actionable signals and `>= 15` completed virtual round-trips; accept on exact signal/timing parity, average slippage shortfall `<= 4 bps` ex-fee, and funding parity `<= 0.10 bps/settlement`.

---

## Part II — Locked Strategic Expansion Roadmap (`X1 -> X2 -> X5 -> X3 -> X4`)

Under the Owner's downstream planning premise of **automated order execution + rapid human response** (eliminating manual multi-leg rebalancing and passive order-management bottlenecks), Research 2.0 adopts the jointly reconciled strategic expansion priority **`X1 -> X2 -> X5 -> X3 -> X4`**. Each expansion track requires its own separate Owner authorization; no duplicate backtest engine, parallel data system, or heavy defensive framework may be introduced.

| Priority | Track | Core Mechanism & Rationale | Data / Engineering Requirement | Governance & Validation Guardrail |
|---:|---|---|---|---|
| **1** | **`X1` — Continuous Multi-Horizon Exposure + Turnover Control** | Target volatility-scaled signed exposure `w*_i,t` across multi-day horizons (e.g., 2d/7d/28d) with `20%` no-trade turnover buffer; costs charged only on actual changed notional `|Delta w|`. Directly targets discrete turnover drag (`~0.108R` at 120 bps stop) and winner truncation. | **Low** — reuses existing L1 `DATA-03/04` and Phase 0 `DailyPanel` metrics (`NB-05`); no coarse manual bucketing required under auto-exec. | Runs in **Wave 2 in parallel with `F1–F6`** using dedicated continuous-exposure economic metrics (risk-matched net return after fees & funding, strict long-only crypto Beta stripping). |
| **2** | **`X2` — Point-in-Time 20-Perp Cross-Sectional Portfolio** | Daily/4h long top quartile / short bottom quartile (inverse-vol weighted, 15% per-asset cap, turnover buffer, beta-neutral extension) on residual momentum (`X2-A`), relative funding carry (`X2-B`), and crowding-adjusted momentum (`X2-C`). Highest long-term Alpha ceiling once auto-execution is available. | **Medium–High (`DATA-05`)** — monthly Point-in-Time reconstitution (`>= 180d` history, trailing 30d median quote volume top 20). | **Wave 3 primary strategic line.** `DATA-05` **must** enforce strict Point-in-Time universe (retain historical delistings/tradability, zero survivorship bias), record historical dynamic funding cadences (`8h/4h/1h`), and stay isolated from L2 LINK / L3 Holdout. |
| **3** | **`X5` — Maker / Post-Only Execution & Adverse-Selection Calibration** | Passive limit entry / rebalancing (`4–8.5 bps` nominal RT vs `13 bps` taker) for patient mean-reversion (`F2/F3`) and portfolio rebalances (`X1/X2`); protective stops remain aggressive. | **Medium** — live public L1/L2 order-book + `aggTrade` shadow recorder paired with automated execution sandbox. | **Wave 4 shadow calibration.** Never assume maker cost reduction or OHLC bar-touch fills in historical backtests; require empirical fill-rate `p_f`, adverse-selection (`1m/5m/30m`), and synchronized portfolio net lift over taker reference. |
| **4** | **`X3` — Volatility/Risk/Funding ML & Native ML Alpha Discovery** | `X3-A`: unconditional realized-variance (`24H/72H`), tail-risk (`MAE`), and funding-persistence forecasting on dense bar/settlement grids. `X3-B`: native cross-sectional risk-normalized residual-return ranking ML (`3–10d` horizons, date-grouped CV) and turnover-penalized sizing post-`X2`. | **Low–Medium** — reuses chronological purged CV and `DailyPanel` evaluation. | Preserves native ML Alpha discovery (not limited to deterministic overlays); strict chronological splits, deterministic comparators, and economic net-of-cost verification required. |
| **5** | **`X4` — Funding-Clock & OI/Price Microstructure Features** | Event-time features around scheduled funding settlements (`T-30m / T+5m`), causal price/OI positioning quadrants, and predetermined UTC session volatility inputs. | **Low–Medium** — derived causal features with verified historical settlement schedules. | Targeted feature upgrade reserve for `F3/F5` and `X2-B/C`; avoid exhaustive hour-by-hour calendar mining. |

### Phased Execution Waves (Planning Sequence Only — Each Wave Separately Gated)

| Wave | Scope | Prerequisite / Gate |
|---|---|---|
| **Wave 1 (Active — Phase 0)** | Lean 5-module `quant_research/v2/` + `P0-B01..B04` + `NB-01/02/05` + `T01–T12` (`PKG-R20-PHASE0-V2-ADAPTER`, `0` real trials) | Independent Neon opposite-family QA acceptance (`12/12` synthetic groups, Decimal & MTM `< 1e-12 R`) |
| **Wave 2 (Zero-New-Data Discovery)** | **Wave 2A:** Charter Phase 1 `F1–F6` (`<= 36` variants) + `C3` + L2 LINK; **Wave 2B:** Parallel `Track X1` continuous-exposure probe (existing L1 data); **Parallel Infra:** Auto-execution sandbox + public L1/L2 book recorder | Separate Owner L1/L2 grants; establishes discrete vs continuous baseline on 3+1 symbols |
| **Wave 3 (Evidence-Driven Expansion)** | `X2` (`DATA-05` strict PIT 20-perp foundation + cross-sectional signals), `X3` (risk/funding ML + native ML Alpha), targeted `X4` features if supported | Separate Owner `DATA-05` & empirical grants; strict PIT survivorship & dynamic funding cadence audit |
| **Wave 4 (Graduation & Execution Calibration)** | Power-calibrated single-use `L3` Holdout (`NB-03`) -> `Feature Parity` + `NB-04`/`NB-06` -> 30–45d `L4` Forward Shadow + `X5` empirical Maker shadow calibration | Separate Owner L3, L4, registry eligibility, and production integration grants (`TRADE_MODE` remains `DISABLED` unless explicitly changed) |
