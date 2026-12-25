"""Bounded local DEV projection checks for R22 S1-B data qualification.

Strictly non-outcome, read-only, pre-cutoff ([2021-12-01, 2026-05-01) UTC).
Automatically skipped if the pinned local DEV manifests are absent.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest
from quant_research._common import DAY, HOUR, MINUTE
from quant_research.r22.market import (
    DEFAULT_PROXY_INSTRUMENT_SCHEDULES,
    DEV_CUTOFF_MS,
    align_causal_streams,
    project_data03_stream,
    project_data04_stream,
)
from quant_research.records import MODELED_CONSERVATIVE_LAG, LookaheadError

DATA03_MANIFEST = Path("/root/workspace/quant/data/active/hybrid_ml/v1/manifests/inventory_v1.json")
DATA03_SHA256 = "904f968d90e9ab4fa2a836cc2d504c5e55bda5e4c1032d155dd52ffd6afcb4fe"
DATA04_ROOT = Path("/root/workspace/quant/data/active/hybrid_ml_features/v2")
DATA04_SHA256 = "bc2a3cc48ed30a8350dce35889cf995f87978bc1ad509b5bc3d90577692dad44"

requires_local_dev = pytest.mark.skipif(
    not (DATA03_MANIFEST.is_file() and (DATA04_ROOT / "feature_store_manifest.json").is_file()),
    reason="Pinned local DEV manifests not available in this environment",
)


def _utc_ms(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=UTC).timestamp() * 1000)


@requires_local_dev
def test_dev_eth_spot_halt_alignment_and_gap_reporting() -> None:
    # 2023-03-24 12:00..15:00 UTC spans the Binance Spot matching-engine halt (12:40..13:55Z).
    start = _utc_ms(2023, 3, 24, 12, 0)
    end = _utc_ms(2023, 3, 24, 15, 0)
    perp = project_data03_stream(
        DATA03_MANIFEST,
        symbol="ETHUSDT",
        dataset="klines",
        frame="5m",
        market_type="perp",
        start_ms=start,
        end_ms=end,
        columns=("open", "high", "low", "close", "quote_volume", "taker_buy_quote_volume"),
        expected_manifest_sha256=DATA03_SHA256,
    )
    spot = project_data03_stream(
        DATA03_MANIFEST,
        symbol="ETHUSDT",
        dataset="klines",
        frame="5m",
        market_type="spot",
        start_ms=start,
        end_ms=end,
        columns=("open", "high", "low", "close", "quote_volume"),
        expected_manifest_sha256=DATA03_SHA256,
    )
    assert perp.diagnostics.row_count == 36
    assert perp.diagnostics.missing_buckets == 0
    assert spot.diagnostics.expected_grid_count == 36
    assert spot.diagnostics.missing_buckets == 16
    assert spot.diagnostics.row_count == 20

    # Strict 0-staleness alignment must surface all 16 halt bars as spot unavailable.
    aligned = align_causal_streams(
        perp,
        {"spot": spot},
        max_staleness_ms={"spot": 0},
    )
    assert aligned.join_coverage["spot_"].matched_rows == 20
    assert aligned.join_coverage["spot_"].total_anchor_rows == 36
    assert int((~aligned.data["spot_is_available"]).sum()) == 16


@requires_local_dev
def test_dev_btc_1m_5m_reconciliation_and_spot_2025_unit_normalization() -> None:
    # 2025-01-01 00:00..01:00 UTC: post Binance Spot us transition; DATA-03 must be clean ms.
    start = _utc_ms(2025, 1, 1, 0, 0)
    end = _utc_ms(2025, 1, 1, 1, 0)
    p1m = project_data03_stream(
        DATA03_MANIFEST,
        symbol="BTCUSDT",
        dataset="klines",
        frame="1m",
        market_type="perp",
        start_ms=start,
        end_ms=end,
        columns=("open", "high", "low", "close", "volume", "quote_volume", "trade_count"),
        expected_manifest_sha256=DATA03_SHA256,
    )
    p5m = project_data03_stream(
        DATA03_MANIFEST,
        symbol="BTCUSDT",
        dataset="klines",
        frame="5m",
        market_type="perp",
        start_ms=start,
        end_ms=end,
        columns=("open", "high", "low", "close", "volume", "quote_volume", "trade_count"),
        expected_manifest_sha256=DATA03_SHA256,
    )
    s1m = project_data03_stream(
        DATA03_MANIFEST,
        symbol="BTCUSDT",
        dataset="klines",
        frame="1m",
        market_type="spot",
        start_ms=start,
        end_ms=end,
        columns=("open", "high", "low", "close", "volume"),
        expected_manifest_sha256=DATA03_SHA256,
    )
    assert p1m.diagnostics.row_count == 60
    assert p5m.diagnostics.row_count == 12
    assert s1m.diagnostics.row_count == 60
    assert s1m.diagnostics.mixed_time_units_detected is False
    assert s1m.diagnostics.missing_buckets == 0

    # Aggregate 1m perp to 5m and verify exact OHLCV & trade_count agreement.
    df1 = p1m.data.copy()
    df1["bucket"] = (df1["open_ms"] // (5 * MINUTE)) * (5 * MINUTE)
    agg = df1.groupby("bucket", sort=True).agg(
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
        trade_count=("trade_count", "sum"),
    )
    assert np.allclose(agg["open"].to_numpy(), p5m.data["open"].to_numpy(), rtol=0, atol=1e-8)
    assert np.allclose(agg["high"].to_numpy(), p5m.data["high"].to_numpy(), rtol=0, atol=1e-8)
    assert np.allclose(agg["low"].to_numpy(), p5m.data["low"].to_numpy(), rtol=0, atol=1e-8)
    assert np.allclose(agg["close"].to_numpy(), p5m.data["close"].to_numpy(), rtol=0, atol=1e-8)
    assert np.allclose(
        agg["volume"].to_numpy(), p5m.data["volume"].to_numpy(), rtol=1e-9, atol=1e-6
    )
    assert agg["trade_count"].tolist() == p5m.data["trade_count"].tolist()


@requires_local_dev
def test_dev_sol_funding_cadence_transitions_and_index_mark_gap() -> None:
    # SOL Nov 2022 funding cadence transitions (8h -> 4h -> 2h -> 8h) with 0 missing settlements.
    f_sol = project_data03_stream(
        DATA03_MANIFEST,
        symbol="SOLUSDT",
        dataset="funding",
        frame="settlement",
        start_ms=_utc_ms(2022, 11, 1),
        end_ms=_utc_ms(2022, 12, 1),
        expected_manifest_sha256=DATA03_SHA256,
    )
    cont = f_sol.diagnostics.funding_continuity
    assert cont is not None
    assert cont["missing_settlements"] == 0
    assert set(cont["observed_intervals_hours"]) == {2, 4, 8}
    assert len(cont["transitions"]) >= 3
    assert f_sol.diagnostics.field_null_rates["mark_price"] == 1.0

    # SOL 2023-11-10 03:00..05:00 UTC: verified 4-bar index gap & 5-bar mark gap.
    start = _utc_ms(2023, 11, 10, 3, 0)
    end = _utc_ms(2023, 11, 10, 5, 0)
    idx_sol = project_data03_stream(
        DATA03_MANIFEST,
        symbol="SOLUSDT",
        dataset="index_klines",
        frame="5m",
        start_ms=start,
        end_ms=end,
        expected_manifest_sha256=DATA03_SHA256,
    )
    mrk_sol = project_data03_stream(
        DATA03_MANIFEST,
        symbol="SOLUSDT",
        dataset="mark_klines",
        frame="5m",
        start_ms=start,
        end_ms=end,
        expected_manifest_sha256=DATA03_SHA256,
    )
    assert idx_sol.diagnostics.missing_buckets == 4
    assert mrk_sol.diagnostics.missing_buckets == 5


@requires_local_dev
def test_dev_oi_modeled_lag_ratio_nulls_and_feb2024_gap() -> None:
    # 2022-01-01 lies inside the 2021-12-30..2022-12-14 Binance top-trader ratio outage
    # while sum_open_interest remains 100% populated.
    oi_outage = project_data03_stream(
        DATA03_MANIFEST,
        symbol="BTCUSDT",
        dataset="oi_metrics",
        frame="5m",
        start_ms=_utc_ms(2022, 1, 1, 0, 0),
        end_ms=_utc_ms(2022, 1, 2, 0, 0),
        expected_manifest_sha256=DATA03_SHA256,
    )
    assert oi_outage.provenance.availability_basis == MODELED_CONSERVATIVE_LAG
    assert oi_outage.diagnostics.release_lag_min_ms == 5 * MINUTE
    assert oi_outage.diagnostics.release_lag_max_ms == 5 * MINUTE
    assert oi_outage.diagnostics.field_null_rates["sum_open_interest"] == 0.0
    assert oi_outage.diagnostics.field_null_rates["count_toptrader_long_short_ratio"] == 1.0

    # 2024-02-16 daily metrics upstream gap (125 missing 5m rows: 13:35..23:55 UTC).
    oi_gap = project_data03_stream(
        DATA03_MANIFEST,
        symbol="ETHUSDT",
        dataset="oi_metrics",
        frame="5m",
        start_ms=_utc_ms(2024, 2, 16, 0, 0),
        end_ms=_utc_ms(2024, 2, 17, 0, 0),
        expected_manifest_sha256=DATA03_SHA256,
    )
    assert oi_gap.diagnostics.expected_grid_count == 288
    assert oi_gap.diagnostics.missing_buckets == 125
    assert oi_gap.diagnostics.row_count == 163


@requires_local_dev
def test_dev_terminal_cutoff_boundary_and_btc_early_precision() -> None:
    # Terminal hour before 2026-05-01T00:00:00Z across DATA-03 1m/5m/OI and DATA-04 5m.
    start = DEV_CUTOFF_MS - HOUR
    k1m = project_data03_stream(
        DATA03_MANIFEST,
        symbol="BTCUSDT",
        dataset="klines",
        frame="1m",
        start_ms=start,
        end_ms=DEV_CUTOFF_MS,
        columns=("open", "high", "low", "close"),
        expected_manifest_sha256=DATA03_SHA256,
    )
    assert k1m.diagnostics.row_count == 59  # 23:00..23:58; 23:59 closes AT cutoff -> excluded
    assert k1m.diagnostics.missing_buckets == 0
    assert (k1m.data["close_ms"] < DEV_CUTOFF_MS).all()

    fs5m = project_data04_stream(
        DATA04_ROOT,
        symbol="ETHUSDT",
        frame="5m",
        start_ms=start,
        end_ms=DEV_CUTOFF_MS,
        columns=("atr_pct_14", "oi_age_ms", "spot_age_ms"),
        expected_store_manifest_sha256=DATA04_SHA256,
    )
    assert fs5m.diagnostics.row_count == 12  # 23:00..23:55 closed strictly before 2026-05-01T00:00Z
    assert (fs5m.data["available_ms"] < DEV_CUTOFF_MS).all()

    # Crossing cutoff must reject before read.
    with pytest.raises(LookaheadError):
        project_data04_stream(
            DATA04_ROOT,
            symbol="ETHUSDT",
            frame="5m",
            start_ms=start,
            end_ms=DEV_CUTOFF_MS + DAY,
            columns=("atr_pct_14",),
            expected_store_manifest_sha256=DATA04_SHA256,
        )

    # BTC 2021-12-01 observed precision audit flags off-reference-tick prices (< 0.10) honestly.
    btc_early = project_data03_stream(
        DATA03_MANIFEST,
        symbol="BTCUSDT",
        dataset="klines",
        frame="5m",
        start_ms=_utc_ms(2021, 12, 1, 0, 0),
        end_ms=_utc_ms(2021, 12, 2, 0, 0),
        columns=("open", "high", "low", "close"),
        instrument_schedule=DEFAULT_PROXY_INSTRUMENT_SCHEDULES["BTCUSDT"],
        expected_manifest_sha256=DATA03_SHA256,
    )
    assert btc_early.diagnostics.precision_audit is not None
    assert btc_early.diagnostics.precision_audit.off_tick_rows > 0
    assert btc_early.diagnostics.precision_audit.term_bases_observed == ("PROXY_ASSUMPTION",)
