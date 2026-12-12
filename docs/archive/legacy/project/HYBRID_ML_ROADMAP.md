> ARCHIVED HISTORICAL DOCUMENT — Retained for provenance and durable technical context only. It is not current project status, policy, task ownership, dispatch authority, or execution authorization. Use the canonical documents under `docs/` for current decisions.

# QUANT — Hybrid ML Research and Data Roadmap

**Current direction (2026-12-11):** The four-package Core Base and offline research/foundation are separated. The [Research 2.0 proposed charter and independent Sol review](https://github.com/EXASHXE/btc-quant-agent-public/blob/f5f79dfd984e88fb3035360c9da31e4480639e02/docs/project/STRATEGY_RESEARCH_2_0_CHARTER.md) defines the proposed transition and required corrections. The V1 sections below retain the prior roadmap and evidence; new ML-04–06 planning IDs and Phase 0–4 are not admitted tasks. No historical result, registry eligibility or cumulative trial accounting is reset.

**Owner direction:** 2026-12-08 (UTC+08); refreshed 2026-12-09 09:00. V6.11 deterministic UI accepted live; AI V3 separate. DATA-04 R2 accepted offline; two outcome-blind research lanes explicitly authorized. This roadmap is not an empirical result or trial grant.

## 1. Objective and scientific scope

Hybrid ML means combining deterministic domain logic with machine learning, not just Meta-Labeling and not just trend trading. Frozen B2 remains the production engineering baseline and compulsory portfolio comparator, not a sole training pool or proven Alpha. Study conditional Asset x Regime x Entry x Exit x Execution x Portfolio interactions rather than exhaustive Cartesian search. Mechanism families: trend pullback/continuation, breakout/retest/volatility expansion, range reversal/failed breakout, derivatives crowding/funding/OI dislocation, cross-asset relative strength and flow divergence. Distinguish universal, asset-specialist and regime-conditional behavior. Partial pooling where useful; no forced cross-symbol universality. Primary regimes TREND/RANGE/TRANSITION plus overlapping volatility, liquidity and crowding overlays. Entry and exit are paired; compare hard stop, target, horizon and adaptive exits without weakening risk ceilings.

Start with a simple setup-quality ranking or meta-label pilot only if event density and effective independent blocks support it. B2 blind feasibility previously reported 57 DEV/58 WF events; these are not verified training labels. Consider a preregistered high-recall deterministic pool or corrected orthogonal candidates if too sparse. No rigid 100-200 event gate; use power, event overlap, class balance and effect-size feasibility. Separate mechanisms and preserve economic interpretability. Broader ML applications: causal regime classification, event ranking, cost-aware return/quantile estimates, exit modeling and later portfolio/router evaluation.

## 2. Data priorities

Focus BTCUSDT/ETHUSDT/SOLUSDT first; keep HYPE/LINK extensible. Proposed 3-5 years of lightweight public history subject to real availability, local reuse and listing dates. No guarantee of coverage before inventory.

| Priority | Data | Use |
|---|---|---|
| P0 | Perpetual and spot OHLCV, native 5m/15m/1h/4h/1d where available; quote volume, exchange trade count, taker-buy base/quote volume | Price structure, multi-timeframe trends, volatility, bar-level order flow and liquidity proxies |
| P0 | Mark, index, premium index history; funding settlements and actual intervals; OI and metrics archives | Basis/premium, carry, positioning, crowding, cross-asset |
| P0 | Same-file top-trader account/position, global long-short and taker long-short ratios | Preserve per-column missingness, units and source; no substitution between fields |
| P1 | Forward best bid/ask, spread, optionally coarse/shallow depth; OI, mark/index, funding snapshots | Observed receiver timestamps, data availability and execution calibration; parallel only with separate grant |
| P2 | Selective aggTrades if a concrete mechanism needs intrabar sequence or volume-at-price | Stream aggregate bounded windows; not mandatory for first models |
| P3 | Full historical L2 snapshots/diffs, paid archives, high-frequency reconstruction | Defer; no current requirement |

Bar-level signed flow = 2*taker_buy_volume - volume (same for quote units); cumulative at valid bar boundaries with continuity. Average trade notional = quote_volume/trade_count; not proof of large trader activity or true trade-size distribution. Spread/depth cannot be reconstructed from candles. Basis requires synchronized genuine spot/perp prices; mark/index/premium definitions differ. Historical modeled availability does not become receiver-observed through current latency calibration. Current OI archive availability modeled, not certified; funding gaps/intervals need verification. Retain raw metrics fields even when not admitted. Prefer local recovery then free exchange archives; no paid data before specific value/gap justification.

## 3. Lean data architecture and candidate features

RAW_IMMUTABLE -> PIT_CERTIFIED -> FEATURE_STORE. Parquet partitions by venue/market/symbol/frequency/date, DuckDB analytical queries, SQLite for existing data and catalog/manifest where useful. No mandatory extra physical normalization layer or production migration. Preserve source, schema/version, exchange timestamp, available timestamp/basis, missingness, and actual receiver time when observed (NULL for historical sources). Check milliseconds/microseconds, close semantics, duplicates, gaps, funding schedule and OI units. Use closed bars and causal as-of multi-timeframe joins; compare native higher-timeframe bars with derived 5m aggregation. Feature admission per field, not all-or-nothing.

| Domain | Candidate factors |
|---|---|
| Price / technical | log returns, momentum/reversal, EMA slope, conventional BIAS, separate ATR-normalized EMA deviation, swing/Donchian/ADX, RSI and normalized MACD; KDJ/CCI optional |
| Volatility | ATR/NATR, realized volatility with comparable horizons, high-low ratio, Bollinger width, causal percentile, vol term structure/compression |
| Volume / liquidity | relative volume, quote turnover, trade count, average notional, taker imbalance, bar CVD, OBV slope, Amihud proxy; volume/OI where meaningful |
| Derivatives | OI change, price/OI/funding interactions, carry, genuine basis, mark/index premium, ratio fields with missingness |
| Cross-asset / regime | relative strength, beta residual, correlations, trend/range/transition, volatility/liquidity/crowding |
| Execution | true quotes/spread, coarse depth, freshness, observed friction; optional where available |

Use a compact versioned feature registry, causal definitions and fold-local transformations. Do not stack redundant indicators indiscriminately. Core OHLCV features can be researched without waiting for all derivatives fields; P0 priority is not a mandatory feature set. No raw L2 requirement.

## 4. Execution plan and current data asset

| Phase / task | Scope | State / dependency |
|---|---|---|
| DATA-01 | Inventory legacy/local and official history | COMPLETE; final handoff inspected, replacement T3 thread completed |
| DATA-02 R2 | Shared readers, row-wise availability, funding/OI semantics, causal joins and duplicate conflicts | COMPLETE 8daa587; reconcile exact QA; 49 Worker tests |
| DATA-03 R2 | Backfill, independent time-grid audit, repaired gaps and active inventory | COMPLETE bff3d95; downstream cites ACCEPTED_OFFLINE, 27 tests |
| DATA-04 R2 | Full causal v2 feature store, source integrity and streaming materialization | fc1db68 ACCEPTED_OFFLINE by Sol; pinned input for the two research lanes. |
| ML-01 | Mechanism design and preregistration draft | Architecture accepted offline; draft partial, M01-M04 tracked in ML-02A. |
| ML-02A | Mechanism-driven blind feasibility, candidate pool and effective blocks | Sol ACCEPTED_OFFLINE for cross-block sensitivity; original protocol unchanged. No pilot authorization. |
| ML-03A | Independent ML-native opportunity design and canonical Gate 2 protocol | R1.2 blocked; R1.2.1 input-integrity repair accepted within scoped Sol ML-03B review. No empirical result. |
| ML-02B | Bounded empirical pilot with fixed preregistered comparators | R6 accepted offline; Trial #33 completed with FAIL_NO_STRATEGY_CHANGE. Candidate-pool diagnosis is distinct from retuning the closed pilot. |
| ML-03B / ML-03C | Native offline implementation and empirical pilot | ML-03B R3 accepted offline; completed Trial #34 failed incremental value and robustness. Preserve exit-identity caveat and close the tested mechanism. |
| Forward capture | Lightweight observed public quote/derivatives collection | Optional parallel proposal; no activation implied |

Actual v2 store: 1,119 monthly partitions, 2,815,152 rows, 65 features (90 columns including metadata), five frames (5m/15m/1h/4h/1d), five symbols, listing-aware 2021-12 through April 2026. Manifest bc2a3cc48ed30a8350dce35889cf995f87978bc1ad509b5bc3d90577692dad44. DATA03 R2 active inventory 904f968d90e9ab4fa2a836cc2d504c5e55bda5e4c1032d155dd52ffd6afcb4fe, 44 logical entries. Both local hashes verified. Preserve genuine missing values, listing restrictions and sparse early ratio fields. Native DuckDB unavailable, streaming PyArrow fallback reported verified. Full materialization completed after DATA03 R2 gap repair (Wave 1 DATA03 R2 + ML01, Wave 2 DATA04 R2); no premature repeat materialization.

ML-01 proposes ML-PILOT-01 / VOL_COMPRESSION_RELEASE_POOL_V1, distinct from the closed VOL_COMP_FLOW_RELEASE_V1 variant only if independent design/feasibility evidence supports the distinction. Draft uses A1-A4 ablation, EXIT_A_FIXED_TB_24H, S1-S7 friction/funding stress, C0-C3 comparators. Review exact mechanism and dependence before adoption, not authorization to relabel an already falsified strategy. That draft was pre-outcome; the subsequent limited pilot is recorded as Trial #33. See PROJECT_STATE for evidence and ACTIVE_QUEUE for next actions.

## 5. Model and evaluation design

Start CPU-light: Elastic Net/logistic regression and simple ranking; shallow LightGBM only if incremental value and event count support it; causal PCA/GMM/HMM filtering for states if useful, not smoothed future-state estimates. Quantile/survival models and partial pooling later if justified. No deep learning/RL prerequisite. Compare unfiltered identical high-recall pool and simple ranking baselines, then price-only -> +volume/flow -> +derivatives -> +regime/cross-asset -> +optional execution. Keep same event pool, horizon, label, costs and folds within ablation. Frozen B2 is a separate portfolio comparator. Later router versus preregistered single-strategy and fixed-weight/risk baselines; account for correlation, co-drawdown, hysteresis and turnover.

Chronological purged/embargoed validation where event overlap requires it, fold-local scaling/selection, economic costs/funding and calibration; separate training, development validation and independent prospective evidence. The prior 546-day exposed walk-forward window remains exposed even if features change; no claim of fresh independent OOS. Assess effective event blocks, uncertainty and multiple testing; preserve attempt ledger, negative results and genuine out-of-sample evidence. Prior L1 feasibility is not efficacy. Trials #33 and #34 are counted negative results (M_global=34); Trial #31 remains prospective only, and no shadow activation is implied. Development reference for the recent deterministic trials was 2023-11-01 to 2024-11-01 UTC; contiguous validation was 2024-11-01 to 2026-05-01 UTC. The two ML pilots used chronological purged validation within already exposed development data, not the final locked Holdout. The audited feature-store materialization ends before 2026-05-01 00:00 UTC, and no formal locked-Holdout backtest was identified. This does not establish historical zero file reads for every run.

Sol's Dec 11 review recommends measuring Frozen B2 signal counts, effective event blocks and label coverage before considering a new low-dimensional ML experiment. Feature rows are not independent opportunity samples. A B2 census and prospective Crowding validation are proposals, not authorization; defer broader routing claims until evidence supports them. Holdout remains locked and live trade disabled.

## 6. Completion criteria

DATA-01: actionable measured coverage and gap inventory, reuse plan and prioritized backfill. DATA-02: reusable documented data interface, correct timestamps, funding continuity, sensible OI/metrics semantics, causal joins and targeted regression tests; not an enterprise security deliverable. DATA-03/04: reproducible clean datasets and features, per-field provenance/quality, resource-conscious storage. Model research: interpretable mechanism, useful independent samples, incremental net evidence and uncertainty versus meaningful baselines. Do not invent extra gates or treat engineering acceptance as Alpha. Production integration and any live activation remain separate decisions.
