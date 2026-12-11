# QUANT Strategy Research 2.0 Charter (Final)

**Document ID:** `CHARTER-QUANT-RESEARCH-2.0-FINAL`  
**Status:** `FINALIZED_FOR_ARCHIVE` (Owner final approval 2026-12-11; reconciled with independent Sol review `QA-SOL-RESEARCH-2-0-CHARTER-20261211` and Option B research slimming anchor)  
**Baseline Date:** 2026-12-11 (UTC+08)  
**Code Baseline:** Production Core `main` & `origin/main` at `f0e8e9e` (`v1.3.0-runtime-f0e8e9e`, R5 minimal 4-package core + P0 fixes + 9-domain SQLite consolidation); Research 1.0 immutable archive at Git tag `archive/research-1.0-v1.5-final` (`2c370ae`); Research 2.0 slimming candidate `refactor/research-v2-slim` (`ceb4b9d`, Worker delivered, pending independent Neon QA).  
**Boundary Declaration:** `NO_TASK_DISPATCH` | `NO_NEW_TRIAL_APPLIED` | `HOLDOUT=LOCKED (>= 2026-05-01 UTC)` | `B2=FROZEN` | `ML-04..ML-06=PROPOSED_PLANNING_ID (NOT IN ACTIVE_QUEUE)`.

## 1. Purpose and Four Top-Level Rules

Leveraging the R5 physical separation between production Core (`main`) and offline research (`research/foundation`) plus the 53-month standardized causal feature store (`hybrid_ml_features/v2`), Strategy Research 2.0 rebuilds a unified, lightweight, statistically consistent strategy and Hybrid ML research workflow on top of existing research primitives. The planning objective is to test mechanism validity across full multi-regime market cycles, reduce false negatives, and graduate 3–5 low-correlation base Alpha strategies plus empirically proven low-dimensional Hybrid ML overlays (3–5 is a planning target, not a quota).

| Rule | Finalized Standard |
|---|---|
| 1. Silent 1.0 Archive, Zero-Debt 2.0 Start | Research 1.0 ledgers (v0.31 and Trials #30–#34) and legacy 32-month SQLite (`dev_research.sqlite`) exit active default workflows and remain read-only/archived. Research 1.0 code is permanently sealed at immutable Git tag `archive/research-1.0-v1.5-final` (`2c370ae`). Research 2.0 uses a fresh JSONL ledger starting at `M_2.0 = 0` without mechanically attaching a 34-trial penalty, while recording a read-only pointer `legacy_research_1_0_ref: {m_global: 34, status: "ARCHIVED_READ_ONLY"}` and honestly disclosing that the L1 development window has prior exposure (never claimed as unseen blind data). |
| 2. Unload Heavy Defense Shells, Audit by Process | For this personal research system, remove 1.0 runtime defense shells (Ed25519 capability signing, hardlink TOCTOU locks, dual-slot SQLite transactions) from active 2.0 workflows. Development conflict isolation, data-pool boundaries, and Holdout opening grants are enforced via Owner/Controller process audit and fail-closed timestamp cutoff guards. |
| 3. Reuse First, Never Build a Second Engine | Do not rewrite a second simulator, feature store, or trainer inside `research/foundation`. Phase 0 builds only a thin adapter layer (`packages/quant_research/src/quant_research/v2/`) over proven R5 modules (`ml_data`, `interfaces.py`, `exit_contract.py`, `simulator.py`, `costs.py`, `funding.py`, `ml_research/empirical/{models,evaluation,replay}.py`) and closes minimal gaps. |
| 4. Minimal Isolated Production Core | Zero changes to production `main` during research; never restore the heavy S9 experimental runtime. Graduating strategies integrate only via a thin `StrategyProtocol` adapter after passing Feature Parity verification and Shadow observation. |

## 2. Four-Layer Data Pools and Exposure Governance

| Pool | Symbols & Span (UTC) | Macro Regimes Covered | Sole 2.0 Role | Audit & Exposure Red Line |
|---|---|---|---|---|
| **L1 — DEV & Primary CV** | `BTCUSDT`, `ETHUSDT`, `SOLUSDT` (`2021-12-01` to `2026-04-30`, 53 months) | 2022 deep bear (LUNA/FTX), 2023 ultra-low-vol range, 2024 bull ignition, 2025–2026 high-vol rotation | Base strategy design, parameter formulation, 4-regime attribution, ML-04/ML-05 primary CV | 53 months is the panel span, not guaranteed 100% per-feature coverage; every report must print effective coverage spans for used features. |
| **L2 — Cross-Asset Generalization** | `LINKUSDT` (`2021-12-01` to `2026-04-30`, 53 months) | Same macro calendar as L1, excluded from strategy tuning | Zero-tuning cross-asset generalization check after parameter freeze | Cross-asset transfer check, not independent temporal OOS. Never inspect LINK outcome labels prior to freeze. Ledger must distinguish `L2_FIRST_EXPOSURE` from `L2_RECHECK` (ML stage); second use cannot claim unseen blindness. |
| **L3 — Sealed Temporal Holdout (`LOCKED`)** | `BTC / ETH / SOL / LINK` (`>= 2026-05-01 UTC` to frozen preregistered end date) | 100% unexposed post-cutoff market history (7+ months accumulated by 2026-12) | Single-use final closed-book audit after all strategies + ML are frozen | Requires explicit one-time Owner freeze of candidate portfolio, exact end timestamp, primary metric, friction model, and protocol. First outcome read consumes the grant (including failed runs with partial reads). |
| **L4 — Live Microstructure Shadow** | Production public market Forward Shadow | Live order books, spreads, and real-time mark/funding | Calibrate historical backtest microstructure gaps (`spread_bps`, slippage, real funding, execution stability) | Execution/microstructure verification only; short-window trade counts never substitute for long-horizon statistical validation. |

*Panel notes:* `HYPEUSDT` (11 months listed, zero spot basis) stays excluded from L1–L3 and reserved for future expansion. The 65-feature store (`hybrid_ml_features/v2`, 1,119 partitions, 2,815,152 rows) separates cleanly into **58 universal features** and **7 non-BTC cross-asset features** (99.74%–99.996% coverage on ETH/SOL/LINK; 100% structural `not_applicable:self_benchmark` on BTCUSDT).

## 3. R5 Reuse Architecture & Thin `quant_research/v2/` Layer

Research 1.0 legacy runners, S9 `strategy_lab`, legacy `track_a/b/c`, and 1.0 crypto/TOCTOU defense shells are permanently archived at `archive/research-1.0-v1.5-final` (`2c370ae`) and removed from the active worktree (Option B slimming). Research 2.0 schedules the surviving R5 math/data core via `packages/quant_research/src/quant_research/v2/`:

| Layer | Reused R5 Modules (Zero Rewrite) | Thin `quant_research/v2/` Responsibility |
|---|---|---|
| Data & Features | `ml_data/feature_store/{reader,panel}.py`, `ml_data/features.py`, `ml_data/readers.py` | `v2/feed.py`: dual-source causal slicer binding `FeatureStoreReader` (65 features) + `DataCatalog` (5m OHLCV, mark klines, funding settlements) with L1/L2/L3 role guards and effective coverage summary. |
| Signal & Exit | `interfaces.py`, `exit_contract.py`, `causal.py` | `v2/alphas/` (F1–F6): uniform `EntrySignal` output with <= 3–4 structural parameters per strategy. `v2/exits/`: reuse `ExitContract`, closing minimal gaps for staged targets, ATR trailing, adverse-only funding, daily MTM, and fixed checkpoint exits. |
| Replay & Metrics | `simulator.py`, `costs.py`, `funding.py`, `ml_research/empirical/{replay,evaluation}.py` | `v2/runner.py` & `v2/metrics.py`: unified `+5m` execution delay, event-crossing funding, 3-tier friction batching (Base `13.0 bps` / 1.5x `19.5 bps` / Adverse-Only Funding), Daily MTM conservation (`< 1e-12 R`), 4-regime slicing, 48H/72H/120H cluster deduplication, and automated Track A/B gating. |
| ML & Ledger | `ml_research/empirical/models.py` (Ridge, Elastic-Net Logistic, fold-local transformer, C1 ranking) | `v2/ml_lab.py`: Purged Walk-Forward CV (primary) + Purged Block K-Fold/CPCV (diagnostic) with C0/C1 comparators. `v2/ledger.py`: lightweight JSONL ledger (`M_2.0 = 0`). |

## 4. Statistical Standards, Dual-Track Gates & Zero-Debt Ledger

Research 2.0 retires the 1.0 short-window veto (`>= 4/6` positive quarters over 18 months) prospectively only (never retroactively modifying closed 1.0 trials) and adopts 53-month multi-regime evaluation plus Dual-Track gates (exact numeric constants frozen in Phase 0 synthetic verification):

| Track | Role | Mandatory Gates | Anti-Arbitrage & Statistical Robustness |
|---|---|---|---|
| **Track A — Standalone Core** | Independent primary Alpha carrier | Base (`13.0 bps` RT) net expectancy `>= +0.05 R/trade`; 1.5x friction (`19.5 bps`) net `> 0`; Adverse-Only Funding net `> 0`; Leave-2-Out (`L2WO`) net `> 0`; LOSO `>= 2/3` positive; consistent direction across target regimes | Attach Block Bootstrap confidence intervals (primary 80% CI lower bound check + 95% CI reported); lock `Marked MaxDD (R)` ceiling and `N_eff` floor; define L2WO over 48H clusters (plus trade-level companion); LOSO is a stability check, not three independent markets. |
| **Track B — Portfolio Complement** | Lower standalone Sharpe that materially smooths portfolio drawdown | Base & 1.5x friction strictly `> 0`; synchronized daily net MTM correlation `< 0.30` vs qualified primary comparator; positive marginal return during primary drawdown; pass L2 (`LINKUSDT`) generalization | Prevent weak-strategy arbitrage: positive daily MTM expectancy during primary `equity < running_peak` episodes AND strictly higher equal-risk portfolio Calmar ratio. |

*Effective sample size & correlation:* Multi-symbol simultaneous triggers are never independent samples. Every strategy/ML report must state 48H cross-symbol cluster-deduplicated `N_eff`, actual holding-interval overlap, and 72H/120H sensitivity. Inter-strategy orthogonality is judged strictly by measured 53-month daily MTM correlation and co-drawdown matrices.

*Ledger 2.0 JSONL schema:* Starts at `M_2.0 = 0` with header reference `legacy_research_1_0_ref: {m_global: 34, status: "ARCHIVED_READ_ONLY"}`. Every entry tags `record_type` (`EXPLORATION`, `PARAM_COMPARE`, or `FROZEN_VERIFY` — only `FROZEN_VERIFY` increments `M_2.0`), `data_pool` (`L1`, `L2_FIRST_EXPOSURE`, `L2_RECHECK`, `L3`), `exposed_at_utc`, `frozen_spec_hash`, and feature coverage summary.

## 5. F1–F6 Base Alpha Mechanism Families

F1–F6 are behavioral mechanism categories (empirical orthogonality verified on 53-month daily MTM). Each candidate is built cleanly from scratch with <= 3–4 core structural parameters:

| Family | Mechanism | Target Regime | Core Feature Inputs | Failure-Mode Red Line |
|---|---|---|---|---|
| **F1** | Trend Pullback & Continuation (`TREND_CONTINUATION`) | 2022 bear legs, 2024–2026 directional swings | `ema_slope_20_atr`, `swing_*_dist_20_atr`, `trend_efficiency_20` | Control choppy stop frequency and ATR stop floor. |
| **F2** | Range Mean Reversion (`RANGE_MEAN_REVERSION`) | 2023 low-vol range, wide consolidation boxes | `donchian_pos_20`, `ema_stretch_atr_20`, `rsi_14`, `trend_efficiency_20` | Never fit thresholds solely to 2023; enforce causal breakout invalidation. |
| **F3** | Crowding Exhaustion Reversal (`CROWDING_EXHAUSTION`) | High-vol whipsaw, late-trend leverage flush | `funding_event_skew_6_30_bps`, `funding_oi_crowding_6`, `taker_buy_imbalance` | Audit signal overlap vs F2 to prevent double counting. |
| **F4** | Volatility Compression & Term-Structure Release (`VOL_SPREAD_RELEASE`) | Low-to-high vol inflections, impulse overshoot | `vol_compression_ratio_6_60`, `bb_width_pct_rank_60`, `realized_vol_6/20/60` | Short/long realized vol only (no options IV-RV); verify differentiation vs F1. |
| **F5** | Derivatives Regime & Basis (`DERIV_BASIS_REGIME`) | Leverage regime flips, extreme basis dislocation | `mark_index_basis_bps`, `premium_index_bps`, `funding_event_carry_bps_day` (`perp_spot_basis_*` B2 only if justified) | Verify settlement timing/sign; strip passive long-carry tailwinds. |
| **F6** | Cross-Asset Relative Strength & BTC Residual (`CROSS_ASSET_RESIDUAL`) | Sector rotation, BTC sideways / alt divergence | `rel_return_vs_btc_6/24`, `rolling_beta_btc_24`, `btc_residual_return_24` | Prefer single-leg directional trades (avoid 2x pair fees); causal rolling BTC beta only. |

## 6. Hybrid ML 2.0 Planning Boundaries (`PROPOSED_PLANNING_ID`)

`ML-04`, `ML-05`, and `ML-06` are reserved charter planning IDs, not active queue grants.

- **Admission & Dual CV:** No ML project without a base strategy certified on L1 + L2 with sufficient `N_eff`. Primary deployment validation is strictly chronological Purged Expanding/Rolling Walk-Forward CV; Purged Block K-Fold/CPCV is auxiliary path-stability diagnostics only. Every ML module must beat both `C0` (base strategy) and `C1` (simple deterministic rule on the same 3–5 features) on one locked scalar primary objective; if it beats `C0` only, adopt `C1`.
- **ML-04 (Per-Mechanism Conditional Meta-Labeling):** Independent per certified base strategy (never pooled across mechanisms); 3–5 strong causal features + strongly regularized Ridge/Elastic-Net outputting Accept/Reject or `0.5R / 1.0R` sizing.
- **ML-05 (Adaptive Exit Optimization):** Stage 1 builds deterministic zero-ML `Exit-C1` (staged targets, ATR trail, time decay); Stage 2 builds discrete checkpoint `Exit-ML` selecting exit templates at entry or fixed checkpoints (no per-5m-bar RL/prediction).
- **ML-06 (Portfolio Intelligence — Locked until `>= 2` low-correlation certified strategies):** Stage 1 builds deterministic zero-ML portfolio risk (rolling correlation monitor, inverse-vol/risk-parity weights, drawdown de-risking, net directional cap); Stage 2 evaluates low-dimensional macro routing only if proven superior to static diversification.

## 7. Production Graduation Contract & Feature Parity Pre-Audit

Production Core (`quant_core/strategy_contracts.py`) exposes pure-stdlib `StrategySpec`, `DataRequirements`, `StrategyIdentity`, `StrategyEvaluationInput/Output`, and `StrategyProtocol`. Graduating strategies must pass **Feature Parity** (proving every relied feature is causally computable in live production with numerical parity) and run **L4 Forward Shadow** before Owner promotion.

### 65-Feature Production Parity Pre-Audit (`DIRECTLY_INSPECTED` against `main @ f0e8e9e`)

| Tier | Count | Live Production Readiness (`quant_transport/routes.py` & `plan_manifest.py`) | Feature Scope | Research 2.0 Rule |
|---|---:|---|---|---|
| **Tier A** | 47 | Ready now on existing `fapi.binance.com` public klines (12-col including `quote_volume`, `trade_count`, `taker_buy_quote_volume`), BTC cross-asset alignment, and 3-day funding | Price Technical (12), Volatility (9; note `realized_vol_24h_equiv` 100% null on `1d`), Volume/Liquidity (8), Regime (7), Cross-Asset non-BTC (7), Short-window Funding (4) | **Primary preferred feature set** (note: `60+` bar windows on `5m/15m/1d` require raising `RESEARCH_WARMUP_BARS` from 64 to 80+ at graduation). |
| **Tier A-Snap / B1-Series** | 2 | Live `/fapi/v1/premiumIndex` provides point-in-time snapshot; rolling history requires adding `mark/index/premium` kline routes | `mark_index_basis_bps`, `premium_index_bps` | Point-in-time snapshot = Tier A; rolling series = Tier B1. |
| **Tier B1** | 10 | Route already allowlisted (`FUNDING`, `OI_HISTORY`), but current live pull window is shorter than 30 settlements / 6-bar OI history | Long-window Funding skew (4), OI changes & interactions (5), `crowding_overlay_score` (1) | Permitted for F3/F5; graduation requires bounded window/local-cache extension on same `fapi` host. |
| **Tier B2** | 2 | Requires adding Spot host `api.binance.com` (currently locked to `fapi.binance.com`) | `perp_spot_basis_bps`, `perp_spot_basis_change_6_bps` | Use in F5 only if empirically superior to Tier A/B1 `mark_index_basis_bps` / `premium_index_bps`. |
| **Tier C** | 4 | No live production route; ~20% historical missingness on `top_trader_*` (`~80.1%` coverage) | `top_trader_ls_log_ratio`, `top_trader_acct_ls_log_ratio`, `global_ls_log_ratio`, `taker_ls_vol_log_ratio` | **Prohibited** as core dependency for graduating F1–F6 base strategies; diagnostic or missingness-flagged auxiliary ML input only. |

### Verified Binance USD-M Perpetual Precision (`DIRECTLY_INSPECTED` live `exchangeInfo`)

| Symbol | `tickSize` | `stepSize` / `minQty` | `minNotional` | Pool Role |
|---|---|---|---|---|
| `BTCUSDT` | `0.10` | `0.001` | `50 USDT` | L1 / L3 |
| `ETHUSDT` | `0.01` | `0.001` | `20 USDT` | L1 / L3 |
| `SOLUSDT` | `0.0100` | `0.01` | `5 USDT` | L1 / L3 (corrected from legacy `0.001`) |
| `LINKUSDT` | `0.001` | `0.01` | `20 USDT` | L2 / L3 |
| `HYPEUSDT` | `0.00100` | `0.01` | `5 USDT` | Reserved (excluded L1–L3) |

## 8. Phase 0 – Phase 4 Roadmap

| Stage | Core Deliverables | Exit Gate |
|---|---|---|
| **Pre-Phase-0 Anchor** | R5 + 9-domain DB consolidation landed on `main` (`f0e8e9e`); 1.0 research archived at `archive/research-1.0-v1.5-final`; Option B slimming (`PKG-R20-PRE0-SLIM-RESEARCH`) QA-accepted; master planning blueprint completed. | Clean slimmed `research/foundation`, accepted master design contract. |
| **Phase 0** | Thin `quant_research/v2/` adapter + Ledger 2.0; locked Track A/B constants; full synthetic parity test matrix (costs, adverse-only funding, staged/trailing exits, Daily MTM `< 1e-12 R`, holdout cutoff guard). | Synthetic matrix 100% PASS; zero real-outcome strategy trials. |
| **Phase 1** | L1 (53m BTC/ETH/SOL) base Alpha discovery across F1–F6 + Frozen B2 reference anchor; 4-regime attribution, `N_eff` audit, daily MTM correlation matrix. | Dual-track pruning to frozen candidate cohort (target 3–5). |
| **Phase 2** | Zero-tuning L2 (`LINKUSDT`) generalization (`L2_FIRST_EXPOSURE`, `FROZEN_VERIFY`, increments `M_2.0`). | Directionally consistent net-positive expectancy -> certified 2.0 base strategies. |
| **Phase 3** | Per-certified-strategy `ML-04` meta-labeling & `ML-05` (`Exit-C1` then discrete `Exit-ML`) via Walk-Forward + CPCV + C0/C1 + `L2_RECHECK`. | Strictly beat C0 & C1 with no material negative transfer on L2. |
| **Phase 4** | Deterministic `ML-06` portfolio layer (`>= 2` low-corr strategies) -> single-use Owner-frozen `L3 Holdout` audit -> `Feature Parity` + thin `StrategyProtocol` adapter -> `L4 Forward Shadow`. | L3 pass + Feature Parity pass + L4 microstructure consistency. |
