# `quant_research.ml_data` — Shared Offline ML Data Foundation

Lightweight, reusable offline data readers, normalization contracts, strictly causal as-of joins, and a compact feature registry for QUANT research pipelines. Works across existing `dev_research.sqlite` stores, Hive/lakehouse Parquet trees, DuckDB tables/Parquet globs, and DATA-01 coverage manifests (`local_and_official_coverage.json`) without assuming missing datasets exist or performing bulk fetches.

## Modules

- `contracts.py` — `PartitionKey` (`venue/market_type/symbol/dataset/frame`), canonical column contracts (`CANONICAL_COLUMNS`), UTC epoch/ISO timestamp normalization (`s`/`ms`/`us`/`ns`/ISO/datetime -> `int64` epoch ms), `DatasetProvenance` (including `availability_basis_counts`), `MissingnessReport`, `FundingContinuityReport`, `DuplicateConflictError`, `NormalizedFrame`, and `OI_METRICS_FIELD_SEMANTICS`.
- `normalization.py` — Normalizers for `klines`, `mark_klines`, `index_klines`, `premium_klines`, `funding` (reusing `quant_research.funding.Cadence`), and `oi_metrics` (OI + same-file Long/Short ratios). Preserves valid recorded availability timestamps row-by-row, surfaces honest mixed provenance, and enforces explicit duplicate-conflict handling (`on_conflict="raise" | "quarantine" | "keep_last"`).
- `readers.py` — `SQLiteMarketReader`, `ParquetMarketReader` (with Hive `period=` boundary and window pruning), `DuckDBMarketReader` (with explicit `duckdb_pyarrow_fallback`), and `DataCatalog` / `InventoryEntry` / `InventoryLineageRecord`. Supports both `QUANT_ML_DATA_INVENTORY_V1` (`entries`) and DATA-01 `local_and_official_coverage.json` (`coverage_rows`) manifests while rejecting unsupported schemas fail-closed.
- `joins.py` — Strictly backward `asof_join_frame` (`aux.available_ms <= anchor.available_ms`, `max_staleness_ms`, `*_age_ms`, `*_is_available`, and explicit `delayed_policy`) and `build_multiframe_panel` (`PanelFrame`).
- `features.py` — Compact `FeatureRegistry` / `FeatureSpec` contract and 19 deterministic built-in features spanning all 6 categories (`price_technical`, `volatility`, `volume_liquidity`, `derivatives`, `cross_asset`, `regime`), plus `verify_feature_causality`.
- `fixtures.py` — Small deterministic synthetic fixtures for SQLite, Hive Parquet, and manifest testing.

## Quick Usage

```python
from quant_research.ml_data import (
    DataCatalog,
    PartitionKey,
    build_multiframe_panel,
    default_feature_registry,
    verify_feature_causality,
)

# Load directly from DATA-01 local_and_official_coverage.json OR canonical QUANT_ML_DATA_INVENTORY_V1
catalog = DataCatalog.from_manifest(
    "/root/workspace/quant/evidence/PKG-V15-ML-DATA01-INVENTORY-20261208/local_and_official_coverage.json"
)
print(catalog.coverage_summary())  # readable partitions + lineage counts by status

# Read a bounded pre-holdout slice (Hive period pruning opens only overlapping month files)
btc_1m = catalog.read(
    PartitionKey("binance", "perp", "BTCUSDT", "klines", "1m"),
    start_ms=1717200000000,  # 2024-06-01T00:00:00Z
    end_ms=1717286400000,    # 2024-06-02T00:00:00Z
)
```

## Semantics, Policies & Boundaries

- **DATA-01 Inventory Lineage (`DataCatalog.from_manifest`):**
  - Accepts canonical `QUANT_ML_DATA_INVENTORY_V1` (`entries`) and DATA-01 `local_and_official_coverage.json` (`coverage_rows`). Unknown or malformed manifest schemas raise `ResearchError` rather than returning an empty catalog.
  - Retains every DATA-01 coverage row in `catalog.lineage` with an explicit status (`readable`, `archive_raw`, `aggregate`, `planned_missing`, `needs_reconciliation`, `external_unavailable`, `unsupported_source`). Raw ZIP pools, aggregated multi-entity summaries, duplicate-reconciliation directories, and missing backfill targets are never misrepresented as readable normalized partitions.
- **Row-by-Row Availability & Mixed Provenance:**
  - Precedence per row: (1) explicit non-null `available_ms`, (2) non-null `receiver_first_known_at` (`RECEIVER_OBSERVED`), (3) modeled fallback (`close_ms` / `funding_time_ms` / `create_time_ms + lag`) ONLY for rows missing both (1) and (2).
  - Never overwrites valid recorded timestamps when another row is `NULL`, and never labels non-receiver rows `RECEIVER_OBSERVED`. Mixed sources produce `availability_basis = "MIXED(...)"` with exact per-basis row counts in `provenance.availability_basis_counts`. Any row with `available_ms < event/close` fails closed with `LookaheadError`.
- **Delayed / Out-of-Order Availability in As-Of Joins (`delayed_policy`):**
  - `delayed_policy="latest_event"` (default): orders auxiliary rows by `(available_ms ASC, event_ms ASC)`, resolves exact `available_ms` ties in favor of the latest `event_ms`, and drops superseded late-arriving rows whose `event_ms` is older than an already-available observation (recorded in `JoinCoverage.superseded_late_rows`). Late rows are never exposed before their `available_ms`, and stale backfills cannot regress market state backwards.
  - `delayed_policy="arrival_order"`: orders by `(available_ms ASC, event_ms ASC)` so later arrivals supersede earlier observations.
  - `delayed_policy="reject"`: fails closed on any non-monotonic or duplicate `available_ms`.
- **Duplicate Conflict Handling (`on_conflict`):**
  - Exact identical duplicate rows collapse deterministically (`identical_duplicates_dropped`).
  - Conflicting duplicate timestamps (differing values across any data column) NEVER silently collapse under the default `on_conflict="raise"` (`DuplicateConflictError`). Callers can explicitly select `on_conflict="quarantine"` (isolating all conflicting rows into `NormalizedFrame.quarantined` and recording `conflicting_duplicate_timestamps` / `quarantined_rows` pending DATA03 reconciliation) or `on_conflict="keep_last"` (still recording `conflicting_duplicate_timestamps`).
- **Research Boundary:** Paths containing `holdout`, sealed SQLite `SEALED_APP_ID` / `SEALED_FINAL_HOLDOUT` stores, Hive `period >= 2026-05`, and windows overlapping `>= 2026-05-01T00:00:00Z` are rejected by default (`enforce_research_boundary=True`).
- **Deferred Scope (DATA03/04):**
  - `funding_skew_6_30_bps` currently evaluates a bar-aligned rolling window (`6` vs `30` anchor bars) over the as-of aligned funding rate; true event-window funding features (independent of anchor bar cadence) are deferred to DATA03/04.
  - `DuckDBMarketReader` uses `duckdb_pyarrow_fallback` transparently when `duckdb` is not installed; native `duckdb` runtime verification is deferred to DATA03/04.
