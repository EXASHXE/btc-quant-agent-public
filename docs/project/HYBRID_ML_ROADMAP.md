# QUANT — Hybrid ML Research and Data Roadmap V1

**Owner direction:** 2026-12-08 (UTC+08). DATA-01/02 authorized and dispatched; later packages planned only. Product V6/V6.1 personal-use closure proceeds independently. This roadmap consolidates Sol planning, the Owner-supplied Neon cross-audit (ACCEPT_WITH_MODIFICATIONS), and Owner decisions; it is not an empirical result or a new trial grant. Current task state lives in ACTIVE_QUEUE; scientific eligibility in RESEARCH_REGISTRY.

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

## 4. Execution plan

| Phase / task | Scope | State / dependency |
|---|---|---|
| DATA-01 | Inventory current DEV and legacy local assets; exact availability, gaps, reuse and backfill budget; official source samples/metadata | Owner authorized; AGY-B Hydrogen Medium, T3 dispatched |
| DATA-02 | Shared readers, timestamp/funding/OI contracts, causal joins and representative deterministic factors; fix relevant caller incompatibility and data quality defects | Owner authorized; AGY-B Neon High, T3 dispatched; reconcile worktree base |
| DATA-03 | Recover/reuse lightweight data, incremental official archive backfill, checksums, dedup, normalize and certify PIT fields | Planned after DATA-01; coordinate DATA-02 for admission; begin bounded engineering before full backfill where appropriate |
| DATA-04 | Causal feature store, per-field quality/coverage, corrected L1 feasibility without outcomes | Planned after usable data and shared contracts |
| ML-01 | Mechanism and event feasibility, fixed label/horizon/cost, model choice, baselines, preregistration | Planned; use actual available data, event density and independent blocks |
| ML-02 | One explicitly authorized bounded hybrid empirical pilot; later exit/asset/regime research and dynamic routing | Not authorized; no new trial until Owner grant |
| Forward capture | Lightweight public quote/derivatives collection with real receiver timestamps, independent of historical recovery | Optional parallel proposal, not activated by this roadmap |

DATA-01/02 use Sol WEB independent QA, current T3 provider-supported auto-accept-edits; actual execution identity unverified at dispatch. Evidence paths by task ID: PKG-V15-ML-DATA01-INVENTORY-20261208 and PKG-V15-ML-DATA02-FOUNDATION-20261208. DATA-02 initial base mismatch is tracked in ACTIVE_QUEUE. Future tasks are not automatically dispatched. Normal inventory, cleaning, descriptive feature statistics and targeted tests should be efficient; no elaborate defensive architecture or repetitive approval for routine steps within authorized task scope. Existing sealed evaluation partition and production remain untouched.

## 5. Model and evaluation design

Start CPU-light: Elastic Net/logistic regression and simple ranking; shallow LightGBM only if incremental value and event count support it; causal PCA/GMM/HMM filtering for states if useful, not smoothed future-state estimates. Quantile/survival models and partial pooling later if justified. No deep learning/RL prerequisite. Compare unfiltered identical high-recall pool and simple ranking baselines, then price-only -> +volume/flow -> +derivatives -> +regime/cross-asset -> +optional execution. Keep same event pool, horizon, label, costs and folds within ablation. Frozen B2 is a separate portfolio comparator. Later router versus preregistered single-strategy and fixed-weight/risk baselines; account for correlation, co-drawdown, hysteresis and turnover.

Chronological purged/embargoed validation where event overlap requires it, fold-local scaling/selection, economic costs/funding and calibration; separate training, development validation and independent prospective evidence. The prior 546-day exposed walk-forward window remains exposed even if features change; no claim of fresh independent OOS. Assess effective event blocks, uncertainty and multiple testing; preserve attempt ledger, negative results and genuine out-of-sample evidence. Prior L1 feasibility is not efficacy. Trial #32 negative and #31 scoped pass remain unchanged, M_global=32; no Trial #33 or shadow activation. Existing protected evaluation partition remains locked and live trade disabled.

## 6. Completion criteria

DATA-01: actionable measured coverage and gap inventory, reuse plan and prioritized backfill. DATA-02: reusable documented data interface, correct timestamps, funding continuity, sensible OI/metrics semantics, causal joins and targeted regression tests; not an enterprise security deliverable. DATA-03/04: reproducible clean datasets and features, per-field provenance/quality, resource-conscious storage. Model research: interpretable mechanism, useful independent samples, incremental net evidence and uncertainty versus meaningful baselines. Do not invent extra gates or treat engineering acceptance as Alpha. Production integration and any live activation remain separate decisions.
