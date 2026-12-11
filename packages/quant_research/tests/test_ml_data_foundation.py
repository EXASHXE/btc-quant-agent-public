"""Targeted unit and integration tests for the shared ML data foundation (PKG-V15-ML-DATA02)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from quant_research._common import HOUR, MINUTE, ResearchError
from quant_research.data_store import DATA_VERSION, SCHEMA, SEALED_APP_ID, SEALED_FINAL_HOLDOUT
from quant_research.ml_data import (
    CANONICAL_COLUMNS,
    FEATURE_CATEGORIES,
    FRAME_MS,
    OI_METRICS_FIELD_SEMANTICS,
    RECEIVER_OBSERVED,
    RECORDED_AVAILABILITY,
    DataCatalog,
    DuckDBMarketReader,
    DuplicateConflictError,
    FeatureSpec,
    InventoryEntry,
    MissingPartitionError,
    ParquetMarketReader,
    PartitionKey,
    SQLiteMarketReader,
    asof_join_frame,
    build_multiframe_panel,
    default_feature_registry,
    detect_epoch_unit,
    normalize_funding,
    normalize_klines,
    normalize_oi_metrics,
    normalize_timestamp_series,
    research_holdout_start_ms,
    to_utc_ms,
    verify_feature_causality,
)
from quant_research.ml_data.fixtures import (
    DEFAULT_SYNTHETIC_START_MS,
    make_synthetic_funding_df,
    make_synthetic_klines_df,
    make_synthetic_oi_metrics_df,
    make_synthetic_premium_klines_df,
    materialize_synthetic_bundle,
    write_synthetic_dev_sqlite,
)
from quant_research.records import (
    MODELED_CONSERVATIVE_LAG,
    RECORDED_EVENT_TIME,
    LookaheadError,
)
from quant_research.s02_v2_atr_floor_simulator import run_s02_v2_atr_floor_outcome_blind_audit

# ---------------------------------------------------------------------------
# 1. Partition Keys & UTC Timestamp / Unit Normalization
# ---------------------------------------------------------------------------


def test_partition_key_normalization_and_validation() -> None:
    p_perp = PartitionKey("Binance", "USD_M_PERPETUAL", "btc-usdt-swap", "bars", "4H")
    assert p_perp.venue == "binance"
    assert p_perp.market_type == "perp"
    assert p_perp.symbol == "BTCUSDT"
    assert p_perp.dataset == "klines"
    assert p_perp.frame == "4h"
    assert p_perp.canonical_id == "binance/perp/BTCUSDT/klines/4h"

    p_fund = PartitionKey("okx", "OKX_SWAP", "ETH/USDT", "funding_settlements", "8h")
    assert p_fund.dataset == "funding"
    assert p_fund.frame == "settlement"

    with pytest.raises(ResearchError, match="requires market_type='perp'"):
        PartitionKey("binance", "spot", "BTCUSDT", "funding", "settlement")

    with pytest.raises(ResearchError, match="requires a bar frame"):
        PartitionKey("binance", "perp", "BTCUSDT", "klines", "settlement")


def test_utc_timestamp_units_and_series_conversion() -> None:
    expected_ms = 1_735_689_600_000  # 2025-01-01T00:00:00Z
    assert detect_epoch_unit(expected_ms // 1000) == "s"
    assert detect_epoch_unit(expected_ms) == "ms"
    assert detect_epoch_unit(expected_ms * 1_000) == "us"
    assert detect_epoch_unit(expected_ms * 1_000_000) == "ns"

    assert to_utc_ms(expected_ms // 1000) == expected_ms
    assert to_utc_ms(expected_ms) == expected_ms
    assert to_utc_ms(expected_ms * 1_000) == expected_ms
    assert to_utc_ms(expected_ms * 1_000_000) == expected_ms
    assert to_utc_ms("2025-01-01T00:00:00Z") == expected_ms
    assert to_utc_ms("2025-01-01 00:00:00") == expected_ms
    assert to_utc_ms("2025-01-01T08:00:00+08:00") == expected_ms
    assert to_utc_ms(datetime(2025, 1, 1, 0, 0, tzinfo=UTC)) == expected_ms

    with pytest.raises(ResearchError, match="Naive timestamp"):
        to_utc_ms("2025-01-01 00:00:00", assume_utc=False)

    # Vectorized timestamp series: seconds, microseconds, and tz-aware pandas datetime.
    s_sec, u_sec = normalize_timestamp_series(pd.Series([1_735_689_600, 1_735_693_200]))
    assert u_sec == "s"
    assert s_sec.tolist() == [expected_ms, expected_ms + HOUR]

    s_us, u_us = normalize_timestamp_series(pd.Series([expected_ms * 1000, (expected_ms + HOUR) * 1000]))
    assert u_us == "us"
    assert s_us.tolist() == [expected_ms, expected_ms + HOUR]

    dt_series = pd.Series(pd.to_datetime([expected_ms, expected_ms + HOUR], unit="ms", utc=True))
    s_dt, _ = normalize_timestamp_series(dt_series)
    assert s_dt.tolist() == [expected_ms, expected_ms + HOUR]

    # Mixed epoch units fail fast.
    with pytest.raises(ResearchError, match="Mixed timestamp units"):
        normalize_timestamp_series(pd.Series([1_735_689_600, expected_ms]))


# ---------------------------------------------------------------------------
# 2. Normalization Contracts (Klines, Mark/Index/Premium, Funding, OI/Metrics)
# ---------------------------------------------------------------------------


def test_normalize_klines_inclusive_close_taker_sell_gaps_and_contract_guard() -> None:
    part = PartitionKey("binance", "perp", "BTCUSDT", "klines", "1h")
    raw = make_synthetic_klines_df(n_bars=10, frame="1h", gap_index=4)
    # Convert to Binance CSV inclusive close_time = open_ms + width - 1 and alias column names.
    raw = raw.rename(
        columns={
            "open_ms": "open_time",
            "close_ms": "close_time",
            "trade_count": "number_of_trades",
            "taker_buy_volume": "taker_buy_base_asset_volume",
            "taker_buy_quote_volume": "taker_buy_quote_asset_volume",
        }
    ).drop(columns=["available_ms"])
    raw["close_time"] = raw["close_time"] - 1

    norm = normalize_klines(raw, part)
    df = norm.data
    assert list(df.columns) == list(CANONICAL_COLUMNS["klines"])
    assert (df["close_ms"] - df["open_ms"] == FRAME_MS["1h"]).all()
    assert (df["available_ms"] == df["close_ms"]).all()
    assert np.allclose(df["volume"], df["taker_buy_volume"] + df["taker_sell_volume"])
    assert np.allclose(df["quote_volume"], df["taker_buy_quote_volume"] + df["taker_sell_quote_volume"])
    assert norm.missingness.gap_count == 1
    assert norm.missingness.missing_grid_points == 1
    assert norm.missingness.expected_grid_count == 10

    # OKX swap contract-unit volume must NOT be coerced into base volume.
    okx_part = PartitionKey("okx", "perp", "BTCUSDT", "klines", "1h")
    okx_raw = pd.DataFrame(
        {
            "interval_start_utc": [pd.Timestamp("2025-01-01T00:00:00Z")],
            "interval_end_utc": [pd.Timestamp("2025-01-01T01:00:00Z")],
            "open": [50000.0],
            "high": [50100.0],
            "low": [49900.0],
            "close": [50050.0],
            "native_volume": [1234.0],
            "native_volume_unit": ["contracts"],
        }
    )
    okx_norm = normalize_klines(okx_raw, okx_part)
    assert okx_norm.data["volume"].isna().all()
    assert "volume" in okx_norm.missingness.missing_optional_columns
    assert okx_norm.provenance.inventory_tags["volume_unit_note"] == "native_volume_in_contracts_not_converted"


def test_normalize_premium_allows_negative_while_mark_rejects_nonpositive() -> None:
    prem_part = PartitionKey("binance", "perp", "BTCUSDT", "premium_klines", "1h")
    prem_raw = make_synthetic_premium_klines_df(n_bars=24, frame="1h")
    prem_raw.loc[0, ["open", "high", "low", "close"]] = [-0.0005, -0.0002, -0.0008, -0.0004]
    prem = normalize_klines(prem_raw, prem_part)
    assert float(prem.data["close"].iloc[0]) == pytest.approx(-0.0004)

    mark_part = PartitionKey("binance", "perp", "BTCUSDT", "mark_klines", "1h")
    bad_mark = prem_raw.iloc[:2].copy()
    with pytest.raises(ResearchError, match="Non-positive prices"):
        normalize_klines(bad_mark, mark_part)


def test_normalize_funding_cadence_transition_and_gap_detection() -> None:
    part = PartitionKey("binance", "perp", "ETHUSDT", "funding", "settlement")
    # 8h -> 4h cadence transition with ZERO gaps.
    df_cont = make_synthetic_funding_df(n_8h=6, n_4h=6)
    norm_cont = normalize_funding(df_cont, part)
    rep = norm_cont.funding_continuity
    assert rep is not None
    assert rep.is_continuous is True
    assert rep.missing_settlements == 0
    assert rep.observed_intervals_hours == (4, 8)
    assert len(rep.transitions) == 1
    assert (rep.transitions[0].from_hours, rep.transitions[0].to_hours) == (8, 4)

    # 4h -> 8h reverse cadence transition (decline in frequency) also has ZERO false gaps.
    t0 = DEFAULT_SYNTHETIC_START_MS
    df_rev = pd.DataFrame(
        {
            "funding_time_ms": [t0, t0 + 4 * HOUR, t0 + 8 * HOUR, t0 + 16 * HOUR, t0 + 24 * HOUR],
            "funding_rate": [0.0001, 0.0001, 0.0001, 0.0002, 0.0002],
            "interval_hours": [4, 4, 4, 8, 8],
        }
    )
    norm_rev = normalize_funding(df_rev, part)
    assert norm_rev.funding_continuity is not None
    assert norm_rev.funding_continuity.is_continuous is True
    assert len(norm_rev.funding_continuity.transitions) == 1
    assert (
        norm_rev.funding_continuity.transitions[0].from_hours,
        norm_rev.funding_continuity.transitions[0].to_hours,
    ) == (4, 8)

    # Inject a genuine missing settlement inside the 8h region.
    df_gap = make_synthetic_funding_df(n_8h=6, n_4h=4, skip_index=3)
    norm_gap = normalize_funding(df_gap, part)
    assert norm_gap.funding_continuity is not None
    assert norm_gap.funding_continuity.is_continuous is False
    assert norm_gap.funding_continuity.missing_settlements == 1
    assert norm_gap.missingness.gap_count == 1


def test_normalize_oi_metrics_same_file_ls_ratios_lag_and_disorder() -> None:
    part = PartitionKey("binance", "perp", "ETHUSDT", "oi_metrics", "1h")
    raw = make_synthetic_oi_metrics_df(
        n_rows=12, frame="1h", include_ls_ratios=True, inject_out_of_order=True
    )
    # Duplicate one row to test deterministic dedup tracking.
    raw = pd.concat([raw, raw.iloc[[1]]], ignore_index=True)

    norm = normalize_oi_metrics(raw, part, conservative_lag_ms=5 * MINUTE)
    df = norm.data
    assert list(df.columns) == list(CANONICAL_COLUMNS["oi_metrics"])
    assert norm.provenance.availability_basis == MODELED_CONSERVATIVE_LAG
    assert (df["available_ms"] - df["create_time_ms"] == 5 * MINUTE).all()
    assert norm.missingness.out_of_order_rows_detected >= 1
    assert norm.missingness.duplicate_timestamps_dropped == 1
    assert norm.missingness.missing_optional_columns == ()
    assert df["create_time_ms"].is_monotonic_increasing
    assert set(OI_METRICS_FIELD_SEMANTICS) == {
        "sum_open_interest",
        "sum_open_interest_value",
        "count_toptrader_long_short_ratio",
        "sum_toptrader_long_short_ratio",
        "count_long_short_ratio",
        "sum_taker_long_short_vol_ratio",
    }

    # Explicit RECORDED_EVENT_TIME with zero lag is respected.
    rec_raw = raw.drop_duplicates(subset=["create_time"]).copy()
    rec_raw["available_ms"] = [to_utc_ms(x) for x in rec_raw["create_time"]]
    rec_norm = normalize_oi_metrics(rec_raw, part)
    assert rec_norm.provenance.availability_basis == RECORDED_EVENT_TIME
    assert (rec_norm.data["available_ms"] == rec_norm.data["create_time_ms"]).all()


# ---------------------------------------------------------------------------
# 3. Readers: SQLite, Parquet, DuckDB (+ Fallback), Holdout Guard, DATA-01 Catalog
# ---------------------------------------------------------------------------


def test_sqlite_reader_and_sealed_holdout_rejection(tmp_path: Path) -> None:
    db_path = write_synthetic_dev_sqlite(tmp_path / "dev_research.sqlite", n_1h_bars=48)
    reader = SQLiteMarketReader(db_path)
    parts = reader.list_partitions()
    assert PartitionKey("binance", "perp", "BTCUSDT", "klines", "1h") in parts
    assert PartitionKey("binance", "perp", "BTCUSDT", "funding", "settlement") in parts
    assert PartitionKey("binance", "perp", "BTCUSDT", "oi_metrics", "5m") in parts

    kl = reader.read(PartitionKey("binance", "perp", "BTCUSDT", "klines", "1h"))
    assert len(kl.data) == 48
    assert kl.provenance.source_backend == "sqlite"
    assert kl.provenance.inventory_tags["role"] == "DEV_ONLY"

    # Legacy SQLite oi table lacks L/S ratios -> explicit NaN + missing_optional_columns.
    oi = reader.read(PartitionKey("binance", "perp", "BTCUSDT", "oi_metrics", "5m"))
    assert oi.data["count_long_short_ratio"].isna().all()
    assert "count_long_short_ratio" in oi.missingness.missing_optional_columns
    assert "sum_toptrader_long_short_ratio" in oi.missingness.missing_optional_columns

    # Spot is absent from dev_research.sqlite -> clear MissingPartitionError.
    with pytest.raises(MissingPartitionError):
        reader.read(PartitionKey("binance", "spot", "BTCUSDT", "klines", "1h"))

    # Holdout path or post-holdout window rejected fail-closed.
    with pytest.raises(ResearchError, match="Holdout path"):
        SQLiteMarketReader(tmp_path / "final_holdout.sqlite")
    with pytest.raises(ResearchError, match="holdout"):
        reader.read(
            PartitionKey("binance", "perp", "BTCUSDT", "klines", "1h"),
            end_ms=research_holdout_start_ms() + HOUR,
        )

    # Sealed SQLite header rejected even when renamed without 'holdout' in filename.
    sealed_path = tmp_path / "renamed_store.sqlite"
    conn = sqlite3.connect(str(sealed_path))
    for stmt in SCHEMA:
        conn.execute(stmt)
    conn.execute(f"PRAGMA application_id={SEALED_APP_ID}")
    conn.execute(f"PRAGMA user_version={DATA_VERSION}")
    conn.execute("INSERT INTO store_metadata VALUES ('role', ?)", (SEALED_FINAL_HOLDOUT,))
    conn.commit()
    conn.close()
    with pytest.raises(ResearchError, match="SEALED_FINAL_HOLDOUT"):
        SQLiteMarketReader(sealed_path).list_partitions()


def test_parquet_duckdb_and_data01_catalog_roundtrip(tmp_path: Path) -> None:
    bundle = materialize_synthetic_bundle(tmp_path / "bundle", n_1h_bars=64)

    # 1. Auto-discovery from Hive Parquet tree
    pq_reader = ParquetMarketReader(bundle.parquet_root)
    discovered = pq_reader.list_partitions()
    assert len(discovered) == 16  # 8 datasets x 2 symbols
    eth_oi = pq_reader.read(PartitionKey("binance", "perp", "ETHUSDT", "oi_metrics", "1h"))
    assert eth_oi.missingness.out_of_order_rows_detected >= 1
    assert eth_oi.data["sum_toptrader_long_short_ratio"].notna().all()

    # 2. DuckDB reader with injected duck-typed connection (verifies SQL/parameter path)
    class _StubCursor:
        def __init__(self, frame: pd.DataFrame) -> None:
            self._frame = frame

        def fetchdf(self) -> pd.DataFrame:
            return self._frame

    class _StubDuckDBConn:
        def __init__(self) -> None:
            self.calls: list[tuple[str, Any]] = []

        def execute(self, sql: str, params: Any = None) -> _StubCursor:
            self.calls.append((sql, params))
            if "read_parquet" in sql:
                files = params[0]
                tbl = pa.concat_tables([pq.read_table(f) for f in files])
                return _StubCursor(tbl.to_pandas())
            return _StubCursor(make_synthetic_klines_df(n_bars=12, frame="1h"))

    stub_conn = _StubDuckDBConn()
    ddb = DuckDBMarketReader(connection=stub_conn)
    btc_part = PartitionKey("binance", "perp", "BTCUSDT", "klines", "1h")
    btc_files = pq_reader.discover()[btc_part]
    ddb_pq = ddb.read_parquet(btc_files, btc_part)
    assert ddb_pq.provenance.source_backend == "duckdb"
    assert len(ddb_pq.data) == 64

    ddb_tbl = ddb.read_table("research_klines", btc_part, symbol_col="symbol", frame_col="frame")
    assert ddb_tbl.provenance.source_backend == "duckdb"
    assert len(ddb_tbl.data) == 12
    assert "WHERE symbol = ? AND frame = ?" in stub_conn.calls[-1][0]

    with pytest.raises(ResearchError, match="Invalid DuckDB table identifier"):
        ddb.read_table("klines; DROP TABLE x", btc_part)

    # 3. DuckDB PyArrow fallback path when duckdb is absent (honest provenance label)
    ddb_fallback = DuckDBMarketReader(fallback_to_pyarrow=True)
    if not ddb_fallback.has_duckdb:
        fb_frame = ddb_fallback.read_parquet(btc_files, btc_part)
        assert fb_frame.provenance.source_backend == "duckdb_pyarrow_fallback"
        assert len(fb_frame.data) == 64

    # 4. DATA-01 manifest JSON round-trip + mixed backend + partial inventory adaptation
    reloaded = DataCatalog.from_manifest(bundle.manifest_path)
    assert reloaded.coverage_summary()["total_partitions"] == 16
    assert reloaded.read(PartitionKey("binance", "perp", "SOLUSDT", "klines", "1h"), optional=True) is None
    with pytest.raises(MissingPartitionError):
        reloaded.read(PartitionKey("binance", "perp", "SOLUSDT", "klines", "1h"), optional=False)

    # Add a SQLite-backed partition to the same catalog (hybrid inventory)
    sol_entry = InventoryEntry(
        partition=PartitionKey("binance", "perp", "BTCUSDT", "klines", "1d"),
        backend="sqlite",
        locator=str(bundle.sqlite_path),
    )
    reloaded.register(sol_entry)
    d1 = reloaded.read(PartitionKey("binance", "perp", "BTCUSDT", "klines", "1d"))
    assert d1 is not None and d1.provenance.source_backend == "sqlite"


# ---------------------------------------------------------------------------
# 4. Strictly Causal As-Of Multi-Timeframe Joins & Feature Registry
# ---------------------------------------------------------------------------


def test_asof_join_prevents_lookahead_and_enforces_staleness() -> None:
    t0 = DEFAULT_SYNTHETIC_START_MS
    anchor = pd.DataFrame({"available_ms": [t0, t0 + HOUR, t0 + 2 * HOUR, t0 + 12 * HOUR], "close": [100.0, 101.0, 102.0, 112.0]})
    aux = pd.DataFrame(
        {
            "available_ms": [t0 + 30 * MINUTE, t0 + 2 * HOUR, t0 + 13 * HOUR],
            "val": [10.0, 20.0, 999.0],
        }
    )

    joined, cov = asof_join_frame(anchor, aux, prefix="aux_", max_staleness_ms=2 * HOUR)
    # Row 0 (t0): aux at t0+30m is in the FUTURE -> must be NaN (zero lookahead!)
    assert pd.isna(joined["aux_val"].iloc[0])
    assert bool(joined["aux_is_available"].iloc[0]) is False
    # Row 1 (t0+1h): sees t0+30m (age 30m)
    assert joined["aux_val"].iloc[1] == pytest.approx(10.0)
    assert int(joined["aux_age_ms"].iloc[1]) == 30 * MINUTE
    # Row 2 (t0+2h): exact match allowed -> sees 20.0 (age 0)
    assert joined["aux_val"].iloc[2] == pytest.approx(20.0)
    assert int(joined["aux_age_ms"].iloc[2]) == 0
    # Row 3 (t0+12h): last aux was t0+2h (age 10h > 2h tolerance) & t0+13h is FUTURE -> NaN!
    assert pd.isna(joined["aux_val"].iloc[3])
    assert bool(joined["aux_is_available"].iloc[3]) is False
    assert cov.matched_rows == 2

    # Strict '<' when allow_exact_matches=False
    strict_joined, _ = asof_join_frame(anchor, aux, prefix="s_", allow_exact_matches=False)
    assert strict_joined["s_val"].iloc[2] == pytest.approx(10.0)


def test_multiframe_panel_and_feature_registry_all_six_categories(tmp_path: Path) -> None:
    bundle = materialize_synthetic_bundle(tmp_path / "ml_bundle", n_1h_bars=80)
    cat = bundle.catalog

    eth_1h = cat.read(PartitionKey("binance", "perp", "ETHUSDT", "klines", "1h"))
    eth_4h = cat.read(PartitionKey("binance", "perp", "ETHUSDT", "klines", "4h"))
    eth_spot = cat.read(PartitionKey("binance", "spot", "ETHUSDT", "klines", "1h"))
    eth_mark = cat.read(PartitionKey("binance", "perp", "ETHUSDT", "mark_klines", "1h"))
    eth_idx = cat.read(PartitionKey("binance", "perp", "ETHUSDT", "index_klines", "1h"))
    eth_prem = cat.read(PartitionKey("binance", "perp", "ETHUSDT", "premium_klines", "1h"))
    eth_fund = cat.read(PartitionKey("binance", "perp", "ETHUSDT", "funding", "settlement"))
    eth_oi = cat.read(PartitionKey("binance", "perp", "ETHUSDT", "oi_metrics", "1h"))
    btc_1h = cat.read(PartitionKey("binance", "perp", "BTCUSDT", "klines", "1h"))

    assert eth_1h is not None
    panel = build_multiframe_panel(
        eth_1h,
        higher_frames={"4h": eth_4h},
        spot=eth_spot,
        mark=eth_mark,
        index=eth_idx,
        premium=eth_prem,
        funding=eth_fund,
        oi_metrics=eth_oi,
        cross_assets={"btc": btc_1h},
    )
    assert panel.absent_sources == ()
    assert panel.join_coverage["tf_4h"].observed_max_age_ms is not None
    assert panel.join_coverage["funding"].matched_rows > 0
    assert panel.join_coverage["oi_metrics"].matched_rows > 0

    registry = default_feature_registry()
    assert registry.categories() == FEATURE_CATEGORIES

    result = registry.compute(panel.data, on_missing="raise")
    assert result.skipped_features == {}
    assert len(result.computed_features) == len(registry.names())
    # Every representative feature must produce finite values after warmup.
    for feat_name in result.computed_features:
        non_null = int(result.data[feat_name].notna().sum())
        assert non_null > 0, f"Feature {feat_name} produced all-NaN values"

    # Deterministic re-computation + strict truncated-prefix causal invariance.
    result_repeat = registry.compute(panel.data, on_missing="raise")
    pd.testing.assert_frame_equal(result.data, result_repeat.data)
    causality = verify_feature_causality(registry, panel.data, probe_indices=[45, 60, 79])
    assert causality["passed"] is True
    assert causality["mismatches"] == 0

    # Partial DATA-01 / SQLite-only panel gracefully skips missing Spot/Mark/Index/Cross-Asset features.
    partial_panel = build_multiframe_panel(eth_1h, funding=eth_fund)
    assert "spot" in partial_panel.absent_sources
    partial_res = registry.compute(partial_panel.data, on_missing="skip")
    assert "perp_spot_basis_bps" in partial_res.skipped_features
    assert "log_return_1" in partial_res.computed_features
    assert "avg_ticket_usdt_rel_20" in partial_res.computed_features
    assert "funding_skew_6_30_bps" in partial_res.computed_features

    # Inject a deliberate lookahead feature and confirm verify_feature_causality catches it!
    leaky_reg = default_feature_registry()
    leaky_reg.register(
        FeatureSpec(
            name="deliberate_lookahead",
            category="price_technical",
            version="v1",
            required_columns=("close",),
            min_warmup_bars=1,
            unit="price",
            description="Test-only leaky feature.",
            compute=lambda d: d["close"].shift(-1),
        )
    )
    with pytest.raises(LookaheadError, match="Causal invariance failed"):
        verify_feature_causality(leaky_reg, panel.data, features=["deliberate_lookahead"], probe_indices=[50])


# ---------------------------------------------------------------------------
# 5. Broken Reader Caller Fix Verification (s02_v2_atr_floor_simulator.py)
# ---------------------------------------------------------------------------


def test_fixed_s02_outcome_blind_audit_reader_caller(tmp_path: Path) -> None:
    """Verify s02_v2_atr_floor_simulator uses OutcomeBlindSQLiteGuard's self-owned connection."""
    db_path = write_synthetic_dev_sqlite(
        tmp_path / "dev_research.sqlite",
        symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        n_1h_bars=96,
    )
    result = run_s02_v2_atr_floor_outcome_blind_audit(sqlite_path=db_path)
    prov = result["sql_query_provenance"]
    assert prov["self_owned_readonly_connection"] is True
    assert prov["authorizer_installed"] is True
    assert prov["m5_bars_read"] == 0
    assert prov["oi_rows_read"] == 0
    assert prov["post_cut_rows_read"] == 0
    assert prov["blocked_attempts"] == 0


# ---------------------------------------------------------------------------
# 6. Live Pre-Holdout Lakehouse Parquet Compatibility Smoke Test (Read-Only)
# ---------------------------------------------------------------------------


def test_lakehouse_pre_holdout_parquet_schema_compatibility() -> None:
    lakehouse_root = Path("/root/workspace/quant/data/active/crypto-data/lakehouse/c1/canonical_v1")
    if not lakehouse_root.exists():
        pytest.skip("Local lakehouse canonical_v1 directory not present")

    reader = ParquetMarketReader(enforce_research_boundary=True)
    # Strictly pre-holdout (2024-06 and 2026-04-01, both < 2026-05-01T00:00:00Z).
    samples = [
        (
            lakehouse_root / "table=bars/exchange=binance/asset=BTC/product=SPOT/period=2024-06",
            PartitionKey("binance", "spot", "BTCUSDT", "klines", "1m"),
        ),
        (
            lakehouse_root / "table=mark_prices/exchange=binance/asset=BTC/product=USD_M_PERPETUAL/period=2024-06",
            PartitionKey("binance", "perp", "BTCUSDT", "mark_klines", "1m"),
        ),
        (
            lakehouse_root / "table=index_prices/exchange=binance/asset=BTC/product=USD_M_PERPETUAL/period=2024-06",
            PartitionKey("binance", "perp", "BTCUSDT", "index_klines", "1m"),
        ),
        (
            lakehouse_root / "table=premium_index/exchange=binance/asset=BTC/product=USD_M_PERPETUAL/period=2024-06",
            PartitionKey("binance", "perp", "BTCUSDT", "premium_klines", "1m"),
        ),
        (
            lakehouse_root / "table=funding_settlements/exchange=binance/asset=BTC/product=USD_M_PERPETUAL/period=2024-06",
            PartitionKey("binance", "perp", "BTCUSDT", "funding", "settlement"),
        ),
        (
            lakehouse_root / "table=position_state/exchange=binance/asset=BTC/product=USD_M_PERPETUAL/period=2026-04-01",
            PartitionKey("binance", "perp", "BTCUSDT", "oi_metrics", "5m"),
        ),
    ]
    for folder, part in samples:
        if not folder.exists():
            continue
        frame = reader.read_files(folder, part)
        assert not frame.empty
        assert frame.end_ms is not None and frame.end_ms < research_holdout_start_ms()
        assert list(frame.data.columns) == list(CANONICAL_COLUMNS[part.dataset])
        if part.dataset == "oi_metrics":
            assert frame.data["sum_open_interest"].notna().all()
            assert frame.data["sum_toptrader_long_short_ratio"].notna().all()
        if part.dataset == "funding":
            assert frame.funding_continuity is not None
            assert frame.funding_continuity.is_continuous is True


# ---------------------------------------------------------------------------
# 7. R2 Remediation Tests — F01 (DATA-01 Adapter), F02 (Availability), F03 (Conflicts)
# ---------------------------------------------------------------------------


def test_f01_manifest_rejects_unsupported_schemas() -> None:
    for bad_payload in (
        {"unexpected_key": 123},
        {"schema_version": "UNKNOWN_SCHEMA_V9", "entries": []},
        {"entries": "not-a-list"},
        {"coverage_rows": "not-a-list"},
        ["not", "a", "mapping"],
    ):
        with pytest.raises(ResearchError, match="Unsupported|must be a list"):
            DataCatalog.from_manifest(bad_payload)  # type: ignore[arg-type]


def test_f01_data01_coverage_manifest_synthetic_statuses_and_sqlite(tmp_path: Path) -> None:
    bundle = materialize_synthetic_bundle(tmp_path / "syn_data01", n_1h_bars=24)
    btc_1h_dir = (
        bundle.parquet_root
        / "venue=binance/market_type=perp/symbol=BTCUSDT/dataset=klines/frame=1h"
    )
    eth_oi_dir = (
        bundle.parquet_root
        / "venue=binance/market_type=perp/symbol=ETHUSDT/dataset=oi_metrics/frame=1h"
    )
    manifest = {
        "task_id": "SYNTHETIC-DATA01-TEST",
        "as_of_utc": "2026-12-08T13:00:00Z",
        "coverage_rows": [
            {
                "layer": "LOCAL_LAKEHOUSE_C1",
                "symbol": "BTCUSDT",
                "venue": "binance",
                "market": "USD_M_PERPETUAL",
                "family": "klines",
                "granularity": "1h",
                "path": str(btc_1h_dir),
                "start_utc": "2025-01-01T00:00:00Z",
                "end_utc": "2025-01-02T00:00:00Z",
                "row_count": 24,
                "duplicates": 0,
                "reuse_status": "REUSE_CORE_OHLCV_ONLY",
            },
            {
                "layer": "LOCAL_DEV_STORE_EXTERNAL",
                "symbol": "BTCUSDT + ETHUSDT",
                "venue": "binance",
                "market": "USD_M_PERPETUAL",
                "family": "klines (1h/4h/1d) + funding + oi",
                "granularity": "1h..1d / 8h / 5m",
                "path": f"{bundle.sqlite_path} (accessible local dev store)",
                "start_utc": "2025-01-01T00:00:00Z",
                "end_utc": "2025-01-05T00:00:00Z",
                "row_count": 200,
                "duplicates": 0,
                "reuse_status": "INHERITED_BASELINE",
            },
            {
                "layer": "LOCAL_DEV_STORE_EXTERNAL",
                "symbol": "BTCUSDT + ETHUSDT + SOLUSDT",
                "venue": "binance",
                "market": "USD_M_PERPETUAL",
                "family": "klines + funding + oi",
                "granularity": "5m..1d / 8h / 5m",
                "path": str(tmp_path / "missing_external_dev.sqlite") + " (outside workspace sandbox)",
                "row_count": 2060398,
                "duplicates": 0,
                "reuse_status": "INHERITED_BASELINE_NOT_ACCESSIBLE_IN_SANDBOX",
            },
            {
                "layer": "LOCAL_BLINE_R2_RAW_ZIPS",
                "symbol": "BTCUSDT + ETHUSDT",
                "venue": "binance",
                "market": "USD_M_PERPETUAL + SPOT",
                "family": "klines, spot_klines, funding, metrics",
                "granularity": "1m / 5m / EVENT",
                "path": str(tmp_path / "raw_zips"),
                "row_count": 3996,
                "duplicates": 0,
                "reuse_status": "REUSE_GOLDMINE",
            },
            {
                "layer": "LOCAL_LAKEHOUSE_C1",
                "symbol": "BTC/ETH (OKX)",
                "venue": "okx",
                "market": "SPOT + OKX_SWAP",
                "family": "candlesticks + funding_rates",
                "granularity": "1m / 8h",
                "path": str(bundle.parquet_root),
                "row_count": 1000,
                "duplicates": 0,
                "reuse_status": "REUSE_CROSS_VENUE",
            },
            {
                "layer": "LOCAL_BLINE_R2_METRICS",
                "symbol": "ETHUSDT",
                "venue": "binance",
                "market": "USD_M_PERPETUAL",
                "family": "metrics (OI + ratios)",
                "granularity": "1h",
                "path": str(eth_oi_dir),
                "row_count": 24,
                "duplicates": 40152,
                "reuse_status": "REUSE_AFTER_DEDUP",
            },
            {
                "layer": "LOCAL_QUANT_AGENT_FORWARD",
                "symbol": "BTCUSDT",
                "venue": "binance",
                "market": "USD_M_PERPETUAL",
                "family": "derivative_snapshots",
                "granularity": "~20m irregular forward",
                "path": str(tmp_path / "derivatives.sqlite3"),
                "row_count": 100,
                "duplicates": 0,
                "reuse_status": "REUSE_FORWARD_CALIBRATION_ONLY",
            },
            {
                "layer": "MISSING_CORE_TARGET",
                "symbol": "SOLUSDT",
                "venue": "binance",
                "market": "USD_M_PERPETUAL + SPOT",
                "family": "klines, funding, metrics",
                "granularity": "5m / 8h / 5m",
                "path": "NONE_LOCAL",
                "row_count": 0,
                "duplicates": 0,
                "reuse_status": "BACKFILL_REQUIRED_P0",
            },
        ],
    }

    catalog = DataCatalog.from_manifest(manifest)
    assert len(catalog.lineage) == 8
    by_status = catalog.lineage_by_status()
    assert set(by_status) == {
        "readable",
        "external_unavailable",
        "archive_raw",
        "aggregate",
        "needs_reconciliation",
        "unsupported_source",
        "planned_missing",
    }
    assert len(by_status["readable"]) == 2
    assert catalog.has(PartitionKey("binance", "perp", "BTCUSDT", "klines", "1h"))
    assert catalog.has(PartitionKey("binance", "perp", "ETHUSDT", "funding", "settlement"))
    # ZIPs, aggregates, duplicates-needing-reconciliation, and missing targets are NOT registered.
    assert not catalog.has(PartitionKey("binance", "perp", "SOLUSDT", "klines", "5m"))
    assert not catalog.has(PartitionKey("binance", "perp", "ETHUSDT", "oi_metrics", "1h"))

    btc_frame = catalog.read(PartitionKey("binance", "perp", "BTCUSDT", "klines", "1h"))
    assert btc_frame is not None and len(btc_frame.data) == 24


def test_f01_actual_data01_local_and_official_coverage_manifest_readonly() -> None:
    manifest_path = Path(
        "/root/workspace/quant/evidence/PKG-V15-ML-DATA01-INVENTORY-20261208/"
        "local_and_official_coverage.json"
    )
    if not manifest_path.exists():
        pytest.skip("Actual DATA-01 manifest not present on host")

    catalog = DataCatalog.from_manifest(manifest_path, enforce_research_boundary=True)
    summary = catalog.coverage_summary()
    assert summary["lineage_total"] == 21
    assert summary["total_partitions"] >= 11
    by_status = catalog.lineage_by_status()
    assert len(by_status["archive_raw"]) == 1
    assert len(by_status["aggregate"]) == 3
    assert len(by_status["planned_missing"]) == 3
    assert len(by_status["needs_reconciliation"]) == 2
    assert len(by_status["unsupported_source"]) == 1

    # Read bounded 1-day pre-holdout slices (2024-06-01..2024-06-02 < 2026-05-01) with period pruning.
    day_start = to_utc_ms("2024-06-01T00:00:00Z")
    day_end = to_utc_ms("2024-06-02T00:00:00Z")

    btc_1m = catalog.read(
        PartitionKey("binance", "perp", "BTCUSDT", "klines", "1m"),
        start_ms=day_start,
        end_ms=day_end,
    )
    assert btc_1m is not None
    # Half-open [00:00, 24:00) on available_ms (bar close) yields bars closing 00:01..23:59 (1439).
    assert len(btc_1m.data) == 1439
    assert btc_1m.missingness.gap_count == 0
    assert "trade_count" in btc_1m.missingness.missing_optional_columns
    assert len(btc_1m.provenance.source_paths) == 1  # Hive period pruning opened only 2024-06
    assert "period=2024-06" in btc_1m.provenance.source_paths[0]
    assert btc_1m.end_ms is not None and btc_1m.end_ms < research_holdout_start_ms()

    btc_fund = catalog.read(
        PartitionKey("binance", "perp", "BTCUSDT", "funding", "settlement"),
        start_ms=day_start,
        end_ms=day_end,
    )
    assert btc_fund is not None
    assert len(btc_fund.data) == 3
    assert len(btc_fund.provenance.source_paths) == 1
    assert btc_fund.funding_continuity is not None
    assert btc_fund.funding_continuity.is_continuous is True


def test_f02_rowwise_availability_preservation_across_all_three_normalizers() -> None:
    # 1. Klines — exact QA counterexample + receiver_first_known_at + NULL fallback
    k_part = PartitionKey("binance", "perp", "BTCUSDT", "klines", "5m")
    k_raw = pd.DataFrame(
        {
            "open_ms": [1_704_067_200_000, 1_704_067_500_000, 1_704_067_800_000],
            "close_ms": [1_704_067_500_000, 1_704_067_800_000, 1_704_068_100_000],
            "available_ms": [1_704_067_800_000, None, None],
            "receiver_first_known_at": [None, 1_704_067_860_000, None],
            "open": [42_000.0, 42_100.0, 42_200.0],
            "high": [42_150.0, 42_250.0, 42_300.0],
            "low": [41_950.0, 42_050.0, 42_150.0],
            "close": [42_100.0, 42_200.0, 42_250.0],
            "volume": [10.0, 11.0, 12.0],
        }
    )
    k_norm = normalize_klines(k_raw, k_part)
    # Row 0 MUST preserve real recorded availability 1704067800000 (not clobbered to 1704067500000!).
    assert k_norm.data["available_ms"].tolist() == [
        1_704_067_800_000,
        1_704_067_860_000,
        1_704_068_100_000,
    ]
    assert k_norm.provenance.availability_basis == (
        f"MIXED(ARCHIVE_FINAL_BAR,{RECEIVER_OBSERVED},{RECORDED_AVAILABILITY})"
    )
    assert dict(k_norm.provenance.availability_basis_counts) == {
        "ARCHIVE_FINAL_BAR": 1,
        RECEIVER_OBSERVED: 1,
        RECORDED_AVAILABILITY: 1,
    }
    assert k_norm.missingness.delayed_availability_rows == 2

    # When receiver_first_known_at is absent, NEVER claim RECEIVER_OBSERVED.
    k_no_recv = normalize_klines(k_raw.iloc[:2].drop(columns=["receiver_first_known_at"]), k_part)
    assert k_no_recv.data["available_ms"].tolist() == [1_704_067_800_000, 1_704_067_800_000]
    assert RECEIVER_OBSERVED not in k_no_recv.provenance.availability_basis
    assert dict(k_no_recv.provenance.availability_basis_counts) == {
        "ARCHIVE_FINAL_BAR": 1,
        RECORDED_AVAILABILITY: 1,
    }

    # Reject available_ms < close_ms even on a single row.
    k_bad = k_raw.copy()
    k_bad.loc[0, "available_ms"] = 1_704_067_499_999
    with pytest.raises(LookaheadError, match="precedes event/close"):
        normalize_klines(k_bad, k_part)

    # 2. Funding — mixed explicit available_ms, receiver timestamp, and NULL fallback
    f_part = PartitionKey("binance", "perp", "BTCUSDT", "funding", "settlement")
    t0 = 1_704_067_200_000
    f_raw = pd.DataFrame(
        {
            "funding_time_ms": [t0, t0 + 8 * HOUR, t0 + 16 * HOUR],
            "available_ms": [t0 + 60_000, None, None],
            "receiver_first_known_at": [None, t0 + 8 * HOUR + 5_000, None],
            "funding_rate": [0.0001, 0.00015, 0.00012],
            "interval_hours": [8, 8, 8],
        }
    )
    f_norm = normalize_funding(f_raw, f_part)
    assert f_norm.data["available_ms"].tolist() == [
        t0 + 60_000,
        t0 + 8 * HOUR + 5_000,
        t0 + 16 * HOUR,
    ]
    assert dict(f_norm.provenance.availability_basis_counts) == {
        "ARCHIVE_SETTLEMENT_EVENT": 1,
        RECEIVER_OBSERVED: 1,
        RECORDED_AVAILABILITY: 1,
    }
    f_bad = f_raw.copy()
    f_bad.loc[1, "receiver_first_known_at"] = t0 + 8 * HOUR - 1
    with pytest.raises(LookaheadError, match="precedes event/close"):
        normalize_funding(f_bad, f_part)

    # 3. OI / Metrics — mixed explicit available_ms, receiver timestamp, and modeled +5m fallback
    oi_part = PartitionKey("binance", "perp", "BTCUSDT", "oi_metrics", "5m")
    oi_raw = pd.DataFrame(
        {
            "create_time_ms": [t0, t0 + 5 * MINUTE, t0 + 10 * MINUTE],
            "available_ms": [t0 + 7 * MINUTE, None, None],
            "receiver_first_known_at": [None, t0 + 6 * MINUTE, None],
            "sum_open_interest": [80_000.0, 80_100.0, 80_200.0],
        }
    )
    oi_norm = normalize_oi_metrics(oi_raw, oi_part, conservative_lag_ms=5 * MINUTE)
    assert oi_norm.data["available_ms"].tolist() == [
        t0 + 7 * MINUTE,
        t0 + 6 * MINUTE,
        t0 + 15 * MINUTE,
    ]
    assert dict(oi_norm.provenance.availability_basis_counts) == {
        MODELED_CONSERVATIVE_LAG: 1,
        RECEIVER_OBSERVED: 1,
        RECORDED_AVAILABILITY: 1,
    }
    assert oi_norm.missingness.availability_inversions == 1  # Row 0 (t0+7m) > Row 1 (t0+6m)
    oi_bad = oi_raw.copy()
    oi_bad.loc[0, "available_ms"] = t0 - 1
    with pytest.raises(LookaheadError, match="precedes event/close"):
        normalize_oi_metrics(oi_bad, oi_part)


def test_f02_delayed_and_out_of_order_availability_asof_join() -> None:
    # Case A: QA counterexample — delayed Row 0 shares available_ms with on-time Row 1.
    # Late Row 0 (close=1704067500000, avail=1704067800000) MUST NOT leak at anchor 1704067500000.
    anchor = pd.DataFrame(
        {"available_ms": [1_704_067_500_000, 1_704_067_800_000], "px": [1.0, 2.0]}
    )
    aux_tied = pd.DataFrame(
        {
            "close_ms": [1_704_067_500_000, 1_704_067_800_000],
            "available_ms": [1_704_067_800_000, 1_704_067_800_000],
            "val": [100.0, 105.0],
        }
    )
    joined_tied, cov_tied = asof_join_frame(anchor, aux_tied, prefix="k_")
    assert pd.isna(joined_tied["k_val"].iloc[0])  # Late row 0 NOT exposed early!
    assert joined_tied["k_val"].iloc[1] == pytest.approx(105.0)  # Latest event wins tie
    assert cov_tied.superseded_late_rows == 1

    # Case B: Strict availability inversion — Row 0 (close=t1, avail=t3) arrives AFTER Row 1 (close=t2, avail=t2).
    t1 = 1_704_067_500_000
    t2 = t1 + 5 * MINUTE
    t3 = t2 + 5 * MINUTE
    anchor3 = pd.DataFrame({"available_ms": [t1, t2, t3]})
    aux_inv = pd.DataFrame(
        {
            "close_ms": [t1, t2],
            "available_ms": [t3, t2],
            "val": [100.0, 200.0],
        }
    )
    # Default delayed_policy="latest_event": no early exposure at t1, sees 200 at t2, does NOT regress to 100 at t3!
    j_latest, cov_latest = asof_join_frame(
        anchor3, aux_inv, prefix="x_", delayed_policy="latest_event"
    )
    assert pd.isna(j_latest["x_val"].iloc[0])
    assert j_latest["x_val"].iloc[1] == pytest.approx(200.0)
    assert j_latest["x_val"].iloc[2] == pytest.approx(200.0)
    assert int(j_latest["x_age_ms"].iloc[2]) == 5 * MINUTE
    assert cov_latest.superseded_late_rows == 1

    # Explicit delayed_policy="arrival_order": late arrival overwrites at t3 (still never leaks at t1!).
    j_arr, _ = asof_join_frame(anchor3, aux_inv, prefix="x_", delayed_policy="arrival_order")
    assert pd.isna(j_arr["x_val"].iloc[0])
    assert j_arr["x_val"].iloc[1] == pytest.approx(200.0)
    assert j_arr["x_val"].iloc[2] == pytest.approx(100.0)

    # Explicit delayed_policy="reject": fails closed on availability inversion.
    with pytest.raises(ResearchError, match="out-of-order"):
        asof_join_frame(anchor3, aux_inv, prefix="x_", delayed_policy="reject")

    # Case C: Isolated delayed row (close=t1, avail=t3, no t2 row): hidden at t1 & t2, visible at t3.
    aux_solo = pd.DataFrame({"close_ms": [t1], "available_ms": [t3], "val": [300.0]})
    j_solo, _ = asof_join_frame(anchor3, aux_solo, prefix="s_")
    assert pd.isna(j_solo["s_val"].iloc[0])
    assert pd.isna(j_solo["s_val"].iloc[1])
    assert j_solo["s_val"].iloc[2] == pytest.approx(300.0)
    assert int(j_solo["s_age_ms"].iloc[2]) == 0


def test_f03_conflicting_duplicate_handling_raise_quarantine_and_keep_last() -> None:
    part = PartitionKey("binance", "perp", "BTCUSDT", "oi_metrics", "5m")
    t0 = DEFAULT_SYNTHETIC_START_MS
    raw = pd.DataFrame(
        {
            "create_time_ms": [
                t0,
                t0,  # exact identical duplicate
                t0 + 5 * MINUTE,
                t0 + 5 * MINUTE,  # CONFLICTING duplicate value!
                t0 + 10 * MINUTE,
            ],
            "sum_open_interest": [90_000.0, 90_000.0, 90_500.0, 91_200.0, 90_800.0],
            "sum_open_interest_value": [4.5e9, 4.5e9, 4.52e9, 4.56e9, 4.54e9],
        }
    )

    # 1. Default on_conflict="raise" fails closed rather than silently distorting metrics.
    with pytest.raises(DuplicateConflictError) as exc_info:
        normalize_oi_metrics(raw, part)
    assert exc_info.value.conflict_count == 1
    assert exc_info.value.conflicting_timestamps == (t0 + 5 * MINUTE,)

    # 2. Explicit on_conflict="quarantine" isolates conflicting rows cleanly pending DATA03.
    q_norm = normalize_oi_metrics(raw, part, on_conflict="quarantine")
    assert q_norm.data["create_time_ms"].tolist() == [t0, t0 + 10 * MINUTE]
    assert q_norm.quarantined is not None
    assert len(q_norm.quarantined) == 2
    assert set(q_norm.quarantined["sum_open_interest"].tolist()) == {90_500.0, 91_200.0}
    assert q_norm.missingness.identical_duplicates_dropped == 1
    assert q_norm.missingness.conflicting_duplicate_timestamps == 1
    assert q_norm.missingness.quarantined_rows == 2
    assert q_norm.provenance.inventory_tags["conflict_policy"] == "quarantine"

    # 3. Explicit on_conflict="keep_last" opts in while STILL reporting the conflict count.
    kl_norm = normalize_oi_metrics(raw, part, on_conflict="keep_last")
    assert kl_norm.data["create_time_ms"].tolist() == [t0, t0 + 5 * MINUTE, t0 + 10 * MINUTE]
    assert kl_norm.data["sum_open_interest"].iloc[1] == pytest.approx(91_200.0)
    assert kl_norm.missingness.identical_duplicates_dropped == 1
    assert kl_norm.missingness.conflicting_duplicate_timestamps == 1
    assert kl_norm.provenance.inventory_tags["conflict_policy"] == "keep_last"

    # Also verify klines & funding fail closed on conflicting duplicates.
    k_part = PartitionKey("binance", "perp", "BTCUSDT", "klines", "1h")
    k_raw = make_synthetic_klines_df(n_bars=3, frame="1h")
    k_dup = pd.concat([k_raw, k_raw.iloc[[1]].assign(close=k_raw["close"].iloc[1] + 10.0)], ignore_index=True)
    with pytest.raises(DuplicateConflictError):
        normalize_klines(k_dup, k_part)

    f_part = PartitionKey("binance", "perp", "BTCUSDT", "funding", "settlement")
    f_raw = make_synthetic_funding_df(n_8h=3, n_4h=0)
    f_dup = pd.concat([f_raw, f_raw.iloc[[1]].assign(funding_rate=0.0099)], ignore_index=True)
    with pytest.raises(DuplicateConflictError):
        normalize_funding(f_dup, f_part)
