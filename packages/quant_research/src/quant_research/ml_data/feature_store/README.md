# `quant_research.ml_data.feature_store` — Causal Hybrid ML Feature Store (DATA04)

Lean, reusable, strictly causal offline feature store built directly on top of the accepted DATA02 R2 foundation (`DataCatalog`, `NormalizedFrame`, `asof_join_frame`, `build_multiframe_panel`, and `FeatureRegistry`).

> **Scope & Boundaries:** Offline feature engineering only. Zero model training, zero labels/targets, zero outcome statistics, zero strategy promotion, zero Holdout (`>= 2026-05-01T00:00:00Z`) access, and zero live API calls or downloads. Multi-year pre-holdout materialization (`v2`, `2021-12..2026-04`, BTC/ETH/SOL core + LINK/HYPE extensions within listing spans) is built from the accepted DATA03 R2 immutable manifest (`/root/workspace/quant/data/active/hybrid_ml/v1/manifests/inventory_v1.json`).

## Modules

- `derivation.py` — Native kline resolution and strictly causal higher-timeframe bar derivation (`1m/5m -> 5m/15m/1h/4h/1d`). Requires complete closed buckets, preserves delayed `available_ms = max(bucket_close_ms, max(constituent available_ms))`, and never zero-fills missing optional columns.
- `panel.py` — `build_feature_panel(...)` assembling multi-source causal panels grouped by `(venue, market_type, symbol, frame)` with pre-boundary warm-up, F04 distinct-settlement funding event features, dynamic cadence staleness enforcement, and BTC cross-asset benchmark context (skipped for self-benchmark BTC).
- `runtime.py` — DATA04 R2 runtime controls: streaming `verify_source_manifest_integrity(...)` over active/sealed source manifests and `locator_sha256s`, inode-level `exclusive_heavy_lock(...)` (`fcntl.flock`), and live R5 Ordinary memory/swap/PSI admission (`check_r5_resource_admission(...)`).
- `writer.py` — `FeatureStoreBuilder` writing atomic, byte-deterministic monthly Parquet partitions under `partitions/venue=.../market_type=.../symbol=.../frame=.../period=YYYY-MM/features.parquet`, resumable idempotent staging sidecars under `_staging/records/...`, logical UTC time-grid reconciliation (including prelisting & gap accounting), atomic `feature_registry_manifest.json` & `feature_store_manifest.json` publication on completion only, per-field coverage/missingness reports, descriptive asset profiles, and `build_readiness_matrix(...)`.
- `reader.py` — `FeatureStoreReader` with holdout-cutoff enforcement and `run_duckdb_f05_smoke(...)` (native DuckDB SQL check when installed; honest `pyarrow_fallback` verification when absent).
- `cli.py` — Standalone CLI (`python3 -m quant_research.ml_data.feature_store.cli`) supporting `build`, `readiness`, `registry`, `smoke-read`, and `verify-source`.

## Feature Categories (`feature_store_registry()`, `QUANT_ML_FEATURE_STORE_V1`)

1. **`price_technical` (12):** `log_return_{1,4,12,24}`, `reversal_1_vs_12`, `ema_slope_20_atr`, conventional `ema_bias_20_pct` (explicitly separate from ATR-normalized `ema_stretch_atr_20`), `donchian_pos_20`, `swing_{high,low}_dist_20_atr`, `rsi_14`.
2. **`volatility` (9):** `atr_pct_14` (NATR), `realized_vol_{6,20,60}`, comparable-horizon `realized_vol_20_daily_equiv` and physical 24h `realized_vol_24h_equiv`, `bb_width_20`, `vol_compression_ratio_6_60`, `bb_width_pct_rank_60`.
3. **`volume_liquidity` (8):** `rel_quote_volume_20`, `rel_trade_count_20`, `avg_ticket_usdt` & `avg_ticket_usdt_rel_20` (bar-average proxies only), `taker_buy_imbalance`, `bar_signed_quote_flow`, gap-aware causal `cvd_quote_norm_20`, `amihud_illiquidity_20`.
4. **`derivatives` (21):** genuine synchronized `perp_spot_basis_bps` & 6-bar change, `mark_index_basis_bps`, `premium_index_bps`, F04 event-based funding (`funding_event_rate_bps`, `funding_event_interval_hours`, `funding_event_carry_bps_day`, `funding_event_skew_6_30_bps`, `funding_event_carry_skew_6_30_bps_day`, `funding_value_available`, `funding_event_window_ready`), retained compatibility `funding_skew_bar_6_30_bps`, OI changes & interactions (`oi_log_change_{1,6}`, `oi_to_quote_vol_20`, `price_oi_interaction_6`, `funding_oi_crowding_6`), and exact same-file ratio fields (`top_trader_ls_log_ratio`, `top_trader_acct_ls_log_ratio`, `global_ls_log_ratio`, `taker_ls_vol_log_ratio` — never substituted).
5. **`cross_asset` (7):** `rel_return_vs_btc_{6,24}`, `rolling_corr_btc_24`, `rolling_beta_btc_24`, lagged-beta `btc_residual_return_24`, `btc_context_{ret_6,vol_24}` (populated for non-BTC symbols; explicitly `null` / `not_applicable:self_benchmark` on BTCUSDT).
6. **`regime` (8 + 2 string labels):** `vol_regime_pct_rank_30`, `trend_efficiency_20`, candidate descriptive `regime_state_code` / `regime_state` (`TREND`/`RANGE`/`TRANSITION`), `vol_overlay_code` / `vol_overlay` (`LOW_VOL`/`NORMAL_VOL`/`HIGH_VOL`), `liquidity_overlay_pct_rank_30`, `crowding_overlay_score`, and asset-aware causal baselines `asset_scale_log_qvol_30` & `asset_vol_baseline_60` (descriptive only, never fitted classifiers).

## Prior Findings Closed (F04 & F05)

- **F04 (Event-based vs bar-based funding):**
  - `compute_funding_event_features(...)` evaluates 6- vs 30-event windows over **distinct settled funding events** using `quant_research.funding.Cadence` before causal as-of alignment onto anchor bars.
  - Properly tracks `8h <-> 4h <-> 1h` interval changes via cadence-normalized daily carry (`funding_event_carry_skew_6_30_bps_day`), gates event windows on zero missing settlements, enforces dynamic cadence staleness (`age_ms <= interval_hours * HOUR + FUNDING_GRACE`), and distinguishes `funding_value_available` (single settled value non-stale) from `funding_event_window_ready` (30 contiguous distinct events).
  - Existing `funding_skew_6_30_bps` in `default_feature_registry()` is retained unchanged for backward compatibility and also exposed as `funding_skew_bar_6_30_bps` in `feature_store_registry()` with explicit documentation that bar-window rolling repeats identical funding values across multiple anchor bars per settlement.
- **F05 (DuckDB smoke vs PyArrow fallback):**
  - `run_duckdb_f05_smoke(...)` runs a native DuckDB SQL check whenever `duckdb` is installed, and otherwise verifies row-count and schema parity honestly via `pyarrow_fallback` without installing global dependencies.

## CLI Usage

### 1. Stream-verify DATA03 R2 source manifest & all `locator_sha256s`
```bash
PYTHONPATH=.:packages/quant_transport/src:packages/quant_core/src:packages/quant_research/src \
  /usr/bin/python3 -m quant_research.ml_data.feature_store.cli verify-source \
  --manifest /root/workspace/quant/data/active/hybrid_ml/v1/manifests/inventory_v1.json \
  --sealed-manifest /root/workspace/quant/evidence/PKG-V15-ML-DATA03-BACKFILL-R2-20261208/inventory_v1.json \
  --expected-manifest-sha256 904f968d90e9ab4fa2a836cc2d504c5e55bda5e4c1032d155dd52ffd6afcb4fe
```

### 2. Multi-year pre-holdout `v2` materialization (resumable, idempotent, R5-locked)

**Stage 1 — Core assets (`BTCUSDT`, `ETHUSDT`, `SOLUSDT`, `2021-12..2026-04`, staged without premature manifest publish):**
```bash
PYTHONPATH=.:packages/quant_transport/src:packages/quant_core/src:packages/quant_research/src \
  /usr/bin/python3 -m quant_research.ml_data.feature_store.cli build \
  --manifest /root/workspace/quant/data/active/hybrid_ml/v1/manifests/inventory_v1.json \
  --sealed-manifest /root/workspace/quant/evidence/PKG-V15-ML-DATA03-BACKFILL-R2-20261208/inventory_v1.json \
  --expected-manifest-sha256 904f968d90e9ab4fa2a836cc2d504c5e55bda5e4c1032d155dd52ffd6afcb4fe \
  --verify-source-checksums \
  --output-root /root/workspace/quant/data/active/hybrid_ml_features/v2 \
  --symbols BTCUSDT,ETHUSDT,SOLUSDT \
  --frames 5m,15m,1h,4h,1d \
  --start-period 2021-12 \
  --end-period 2026-04 \
  --warmup-bars 300 \
  --funding-warmup-events 45 \
  --data03-status completed_pre_holdout_materialization \
  --use-staging --resume --no-publish-manifest \
  --heavy-lock /tmp/quant-wave-d-heavy.lock \
  --r5-admission
```

**Stage 2 — Extension (`LINKUSDT` `2021-12..2026-04`, `HYPEUSDT` `2025-05..2026-04`) + Resume Core + Atomic Final Publish:**
```bash
PYTHONPATH=.:packages/quant_transport/src:packages/quant_core/src:packages/quant_research/src \
  /usr/bin/python3 -m quant_research.ml_data.feature_store.cli build \
  --manifest /root/workspace/quant/data/active/hybrid_ml/v1/manifests/inventory_v1.json \
  --sealed-manifest /root/workspace/quant/evidence/PKG-V15-ML-DATA03-BACKFILL-R2-20261208/inventory_v1.json \
  --expected-manifest-sha256 904f968d90e9ab4fa2a836cc2d504c5e55bda5e4c1032d155dd52ffd6afcb4fe \
  --verify-source-checksums \
  --output-root /root/workspace/quant/data/active/hybrid_ml_features/v2 \
  --symbols BTCUSDT,ETHUSDT,SOLUSDT,LINKUSDT,HYPEUSDT \
  --frames 5m,15m,1h,4h,1d \
  --start-period 2021-12 \
  --end-period 2026-04 \
  --symbol-period-span HYPEUSDT=2025-05..2026-04 \
  --warmup-bars 300 \
  --funding-warmup-events 45 \
  --data03-status completed_pre_holdout_materialization \
  --use-staging --resume \
  --heavy-lock /tmp/quant-wave-d-heavy.lock \
  --r5-admission
```

**Resume & Idempotency Semantics:**
- Per-partition staging sidecars are persisted atomically under `<output_root>/_staging/records/.../period=YYYY-MM.json`, pinned to a deterministic `staging_fingerprint` covering `schema_version`, `registry_version`, `registry_hash`, `source_manifest_sha256`, warm-up parameters, and join policies.
- Re-running with `--use-staging --resume` verifies the sidecar fingerprint AND re-hashes each staged Parquet file on disk (`SHA-256` + byte length); valid completed partitions are reused without recomputing, while missing, corrupted, or configuration-mismatched partitions are recomputed atomically.
- Under `--r5-admission`, each batch checks `MemAvailable >= 640 MiB`, and when `< 1200 MiB` requires `SwapFree >= 512 MiB` with low memory PSI (`some avg10 <= 20`, `full avg10 <= 5`). If admission blocks mid-run, `_staging/interrupted_checkpoint.json` is recorded, the heavy flock is released safely, and final `feature_store_manifest.json` is **not** published until all requested batches complete.
- Never consume periods `>= 2026-05` (`available_ms >= 1777593600000`) or overwrite immutable `v1` sample outputs.

### 3. Readiness matrix, registry manifest, and F05 smoke check
```bash
# Readiness matrix against DATA03 active manifest
PYTHONPATH=.:packages/quant_transport/src:packages/quant_core/src:packages/quant_research/src \
  /usr/bin/python3 -m quant_research.ml_data.feature_store.cli readiness \
  --manifest /root/workspace/quant/data/active/hybrid_ml/v1/manifests/inventory_v1.json

# F05 DuckDB / PyArrow fallback smoke verification on v2 store
PYTHONPATH=.:packages/quant_transport/src:packages/quant_core/src:packages/quant_research/src \
  /usr/bin/python3 -m quant_research.ml_data.feature_store.cli smoke-read \
  --store-root /root/workspace/quant/data/active/hybrid_ml_features/v2
```
