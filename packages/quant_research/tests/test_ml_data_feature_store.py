"""Tests for DATA04 causal Hybrid ML feature store, F04 event funding, F05 DuckDB/PyArrow smoke, and bounded pre-holdout samples."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import pytest

from quant_research._common import HOUR, MINUTE, ResearchError
from quant_research.ml_data import (
    FEATURE_CATEGORIES,
    DataCatalog,
    FeatureSpec,
    InventoryEntry,
    PartitionKey,
    default_feature_registry,
    normalize_funding,
    normalize_klines,
    research_holdout_start_ms,
    to_utc_ms,
    verify_feature_causality,
)
from quant_research.ml_data.feature_store import (
    FEATURE_STORE_SCHEMA_VERSION,
    FeatureStoreBuilder,
    FeatureStoreConfig,
    FeatureStoreReader,
    build_feature_panel,
    build_readiness_matrix,
    compute_funding_event_features,
    derive_ohlcv_bars,
    export_feature_registry_manifest,
    feature_store_registry,
    run_duckdb_f05_smoke,
    verify_append_future_invariance,
)
from quant_research.ml_data.feature_store.cli import main as cli_main
from quant_research.ml_data.fixtures import (
    DEFAULT_SYNTHETIC_START_MS,
    make_synthetic_funding_df,
    make_synthetic_klines_df,
    make_synthetic_oi_metrics_df,
    materialize_synthetic_bundle,
)
from quant_research.records import LookaheadError

# ---------------------------------------------------------------------------
# Helpers for deterministic synthetic multi-month catalogs
# ---------------------------------------------------------------------------


def _write_parquet_partition(
    root: Path,
    part: PartitionKey,
    df: pd.DataFrame,
    period_label: str = "2025-01..2025-02",
) -> InventoryEntry:
    out_dir = (
        root
        / f"venue={part.venue}"
        / f"market_type={part.market_type}"
        / f"symbol={part.symbol}"
        / f"dataset={part.dataset}"
        / f"frame={part.frame}"
        / f"period={period_label}"
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    fp = out_dir / "part-00000.parquet"
    df.to_parquet(fp, index=False)
    return InventoryEntry(partition=part, backend="parquet", locator=str(fp))


def _build_two_month_synthetic_catalog(
    root: Path,
    *,
    symbols: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT"),
    sol_price_multiplier: float = 1.0,
) -> DataCatalog:
    """Build deterministic 2024-12 .. 2025-02 (90 days, 1h bars) catalog for warm-up & multi-symbol tests."""
    start_ms = to_utc_ms("2024-12-01T00:00:00Z")
    n_1h = 90 * 24  # 2024-12-01 .. 2025-03-01 (2,160 1h bars)
    base_prices = {"BTCUSDT": 60_000.0, "ETHUSDT": 3_200.0, "SOLUSDT": 180.0 * sol_price_multiplier}
    entries: list[InventoryEntry] = []

    for idx, sym in enumerate(symbols):
        base_px = base_prices[sym]
        perp_1h = make_synthetic_klines_df(
            n_bars=n_1h,
            frame="1h",
            start_ms=start_ms,
            base_price=base_px,
            seed=100 + idx,
        )
        entries.append(
            _write_parquet_partition(
                root, PartitionKey("binance", "perp", sym, "klines", "1h"), perp_1h, "2024-12..2025-02"
            )
        )

        spot_1h = perp_1h[["open_ms", "close_ms", "available_ms", "open", "high", "low", "close", "volume", "quote_volume", "trade_count"]].copy()
        for col in ("open", "high", "low", "close"):
            spot_1h[col] = spot_1h[col] * (0.9994 + 0.0001 * idx)
        entries.append(
            _write_parquet_partition(
                root, PartitionKey("binance", "spot", sym, "klines", "1h"), spot_1h, "2024-12..2025-02"
            )
        )

        mark_1h = perp_1h[["open_ms", "close_ms", "available_ms", "open", "high", "low", "close"]].copy()
        for col in ("open", "high", "low", "close"):
            mark_1h[col] = mark_1h[col] * 0.9998
        entries.append(
            _write_parquet_partition(
                root, PartitionKey("binance", "perp", sym, "mark_klines", "1h"), mark_1h, "2024-12..2025-02"
            )
        )

        idx_1h = perp_1h[["open_ms", "close_ms", "available_ms", "open", "high", "low", "close"]].copy()
        for col in ("open", "high", "low", "close"):
            idx_1h[col] = idx_1h[col] * 0.9995
        entries.append(
            _write_parquet_partition(
                root, PartitionKey("binance", "perp", sym, "index_klines", "1h"), idx_1h, "2024-12..2025-02"
            )
        )

        prem_1h = perp_1h[["open_ms", "close_ms", "available_ms"]].copy()
        t_arr = np.arange(n_1h, dtype="float64")
        p_close = 0.0003 * np.sin(t_arr / 12.0 + idx)
        prem_1h["open"] = p_close - 0.00005
        prem_1h["high"] = p_close + 0.0001
        prem_1h["low"] = p_close - 0.0001
        prem_1h["close"] = p_close
        entries.append(
            _write_parquet_partition(
                root, PartitionKey("binance", "perp", sym, "premium_klines", "1h"), prem_1h, "2024-12..2025-02"
            )
        )

        fund = make_synthetic_funding_df(
            start_ms=start_ms,
            n_8h=90 * 3 + 2,
            n_4h=0,
            base_mark_price=base_px,
        )
        entries.append(
            _write_parquet_partition(
                root, PartitionKey("binance", "perp", sym, "funding", "settlement"), fund, "2024-12..2025-02"
            )
        )

        oi = make_synthetic_oi_metrics_df(
            n_rows=n_1h,
            frame="1h",
            start_ms=start_ms,
            base_oi=120_000.0 / (idx + 1),
            base_price=base_px,
            seed=300 + idx,
        )
        entries.append(
            _write_parquet_partition(
                root, PartitionKey("binance", "perp", sym, "oi_metrics", "1h"), oi, "2024-12..2025-02"
            )
        )

    return DataCatalog(entries, enforce_research_boundary=True)


# ---------------------------------------------------------------------------
# 1. Registry Metadata, Compatibility, and All Six Priority Categories
# ---------------------------------------------------------------------------


def test_feature_store_registry_metadata_compatibility_and_all_six_categories() -> None:
    legacy = default_feature_registry()
    assert "funding_skew_6_30_bps" in legacy.names()
    legacy_spec = legacy.get("funding_skew_6_30_bps")
    assert "bar-window" in legacy_spec.description.lower()

    reg = feature_store_registry()
    assert reg.categories() == FEATURE_CATEGORIES
    assert len(reg.names()) >= 60

    # Conventional BIAS and ATR-normalized EMA deviation must both exist and remain distinct.
    assert "ema_bias_20_pct" in reg.names()
    assert "ema_stretch_atr_20" in reg.names()
    # Both F04 event-based funding and compatibility bar-based funding must exist.
    assert "funding_event_skew_6_30_bps" in reg.names()
    assert "funding_event_carry_skew_6_30_bps_day" in reg.names()
    assert "funding_value_available" in reg.names()
    assert "funding_event_window_ready" in reg.names()
    assert "funding_skew_bar_6_30_bps" in reg.names()

    manifest = export_feature_registry_manifest(reg)
    assert manifest["schema_version"] == FEATURE_STORE_SCHEMA_VERSION
    assert manifest["feature_count"] == len(reg.names())
    assert manifest["registry_hash"] == reg.registry_hash
    for item in manifest["features"]:
        assert item["causal"] is True
        assert item["unit"]
        assert item["required_columns"]
        assert item["required_sources"]
        assert item["min_warmup_bars"] >= 1


# ---------------------------------------------------------------------------
# 2. Synthetic Append-Future Invariance & Truncated Causality
# ---------------------------------------------------------------------------


def test_synthetic_append_future_invariance_and_truncated_causality(tmp_path: Path) -> None:
    cat = _build_two_month_synthetic_catalog(tmp_path / "cat", symbols=("BTCUSDT", "ETHUSDT"))
    bundle = build_feature_panel(
        cat,
        venue="binance",
        market_type="perp",
        symbol="ETHUSDT",
        frame="1h",
        start_ms=to_utc_ms("2025-01-10T00:00:00Z"),
        end_ms=to_utc_ms("2025-01-20T00:00:00Z"),
        warmup_bars=120,
    )
    reg = feature_store_registry()
    panel_df = bundle.panel.data

    # Every single registered feature must compute cleanly with finite post-warmup values.
    res = reg.compute(panel_df, on_missing="raise")
    assert res.skipped_features == {}
    assert len(res.computed_features) == len(reg.names())
    for fname in res.computed_features:
        assert int(res.data[fname].notna().sum()) > 0, f"Feature {fname} was all-NaN"

    # Truncated-prefix causal invariance
    trunc = verify_feature_causality(reg, panel_df, probe_indices=[120, 200, len(panel_df) - 1])
    assert trunc["passed"] is True
    assert trunc["mismatches"] == 0

    # Append-future invariance with extreme future shocks appended
    split = len(panel_df) - 48
    base_df = panel_df.iloc[:split].reset_index(drop=True)
    future_df = panel_df.iloc[split:].reset_index(drop=True).copy()
    for price_col in ("open", "high", "low", "close", "spot_close", "xasset_btc_close"):
        future_df[price_col] = future_df[price_col] * 9.5
    future_df["quote_volume"] = future_df["quote_volume"] * 50.0
    future_df["oi_sum_open_interest"] = future_df["oi_sum_open_interest"] * 6.0
    future_df["funding_evt_carry_bps_day"] = -450.0

    inv = verify_append_future_invariance(reg, base_df, future_df)
    assert inv["passed"] is True
    assert inv["features_checked"] == len(reg.names())
    assert inv["mismatches"] == 0

    # Deliberate lookahead feature must be rejected by verify_append_future_invariance
    leaky_reg = feature_store_registry()
    leaky_reg.register(
        FeatureSpec(
            name="illegal_future_close",
            category="price_technical",
            version="v1",
            required_columns=("close",),
            min_warmup_bars=1,
            unit="price",
            description="Deliberate forward leak.",
            compute=lambda d: d["close"].shift(-1),
        )
    )
    with pytest.raises(LookaheadError, match="Append-future causal invariance failed"):
        verify_append_future_invariance(leaky_reg, base_df, future_df, features=("illegal_future_close",))


# ---------------------------------------------------------------------------
# 3. Prior F04: Event-Based Funding (Interval Changes, Gaps, Multi-Bar)
# ---------------------------------------------------------------------------


def test_f04_event_based_funding_interval_changes_missing_settlements_and_multi_bar(
    tmp_path: Path,
) -> None:
    t0 = to_utc_ms("2025-01-01T00:00:00Z")
    # Build 45 funding events:
    # - Events 0..29 (30 events): 8h cadence, linear ramp so 6-event mean != 30-event median
    # - Events 30..35 (6 events): legitimate cadence transition 8h -> 4h (half per-settlement rate, same daily carry!)
    # - Event 36: MISSING ONE 4h settlement (8h jump while interval_hours=4!)
    # - Events 37..44 (8 events): resume normal 4h cadence after the gap
    rows: list[dict[str, Any]] = []
    cur_ms = t0
    for i in range(30):
        rate = 0.0001 + i * 0.00001  # 1.0 bps .. 3.9 bps
        rows.append(
            {
                "funding_time_ms": cur_ms,
                "available_ms": cur_ms,
                "funding_rate": rate,
                "interval_hours": 8,
            }
        )
        cur_ms += 8 * HOUR

    # Legitimate 8h -> 4h transition (first 4h settlement arrives 4h after event 29)
    cur_ms = rows[-1]["funding_time_ms"] + 4 * HOUR
    for i in range(6):
        # Equivalent daily carry to ~4.0 bps/8h = 12 bps/day -> 2.0 bps per 4h event
        rate = 0.0002 + i * 0.00002
        rows.append(
            {
                "funding_time_ms": cur_ms,
                "available_ms": cur_ms,
                "funding_rate": rate,
                "interval_hours": 4,
            }
        )
        cur_ms += 4 * HOUR

    # Missing settlement: skip 1 x 4h settlement -> jump 8h instead of 4h!
    gap_start_ms = rows[-1]["funding_time_ms"]
    cur_ms = gap_start_ms + 8 * HOUR
    gap_resume_ms = cur_ms
    for i in range(9):
        rows.append(
            {
                "funding_time_ms": cur_ms,
                "available_ms": cur_ms,
                "funding_rate": 0.0003,
                "interval_hours": 4,
            }
        )
        cur_ms += 4 * HOUR

    raw_funding = pd.DataFrame(rows)
    fund_part = PartitionKey("binance", "perp", "BTCUSDT", "funding", "settlement")
    norm_fund = normalize_funding(raw_funding, fund_part)
    evt = compute_funding_event_features(norm_fund.data)

    # 1. Warmup check: events 0..28 have value available (finite rate_bps) but window_ready == 0.0
    assert np.isfinite(evt["rate_bps"].iloc[10])
    assert evt["window_ready"].iloc[10] == 0.0
    assert pd.isna(evt["skew_6_30_bps"].iloc[10])

    # 2. Event 29 (30th contiguous 8h settlement): window_ready == 1.0 and exact skew!
    assert evt["window_ready"].iloc[29] == 1.0
    assert evt["window_gap_count_30"].iloc[29] == 0.0
    assert evt["cadence_changed_30"].iloc[29] == 0.0
    expected_skew_29 = float(np.mean(evt["rate_bps"].iloc[24:30]) - np.median(evt["rate_bps"].iloc[0:30]))
    assert evt["skew_6_30_bps"].iloc[29] == pytest.approx(expected_skew_29, abs=1e-12)

    # 3. Legitimate 8h -> 4h transition (event 30..35): still continuous (0 gaps), cadence_changed_30 == 1.0!
    assert evt["interval_hours"].iloc[30] == 4.0
    assert evt["window_gap_count_30"].iloc[30] == 0.0
    assert evt["window_continuous_30"].iloc[30] == 1.0
    assert evt["cadence_changed_30"].iloc[30] == 1.0
    assert evt["window_ready"].iloc[35] == 1.0
    # Daily carry at event 30 (rate=0.0002 at 4h) = 0.0002 * (24/4) * 10000 = 12.0 bps/day
    assert evt["carry_bps_day"].iloc[30] == pytest.approx(12.0, abs=1e-12)

    # 4. Missing settlement at event 36: gap detected, window_ready resets to 0.0, skew becomes NaN,
    #    while rate_bps (single settlement value) remains finite!
    assert evt["window_gap_count_30"].iloc[36] >= 1.0
    assert evt["window_continuous_30"].iloc[36] == 0.0
    assert evt["window_ready"].iloc[36] == 0.0
    assert pd.isna(evt["skew_6_30_bps"].iloc[36])
    assert evt["rate_bps"].iloc[36] == pytest.approx(3.0, abs=1e-12)

    # 5. Multiple anchor bars per settlement (15m bars -> 32 bars per 8h settlement, 16 bars per 4h):
    #    Show bar-based funding_skew_bar_6_30_bps collapses to 0.0 while event-based skew stays accurate,
    #    AND show dynamic cadence staleness marks bars inside the 4h gap as funding_value_available=0.0!
    total_hours = int((rows[-1]["funding_time_ms"] - t0) // HOUR) + 4
    k15 = make_synthetic_klines_df(n_bars=total_hours * 4, frame="15m", start_ms=t0, base_price=50_000.0, seed=7)
    cat = DataCatalog(
        [
            _write_parquet_partition(
                tmp_path, PartitionKey("binance", "perp", "BTCUSDT", "klines", "15m"), k15, "2025-01"
            ),
            _write_parquet_partition(tmp_path, fund_part, raw_funding, "2025-01"),
        ],
        enforce_research_boundary=True,
    )
    panel_bundle = build_feature_panel(
        cat,
        venue="binance",
        market_type="perp",
        symbol="BTCUSDT",
        frame="15m",
        start_ms=t0,
        end_ms=rows[-1]["funding_time_ms"] + HOUR,
        warmup_bars=0,
    )
    reg = feature_store_registry()
    feat_res = reg.compute(
        panel_bundle.panel.data,
        features=(
            "funding_event_rate_bps",
            "funding_event_interval_hours",
            "funding_event_skew_6_30_bps",
            "funding_event_carry_skew_6_30_bps_day",
            "funding_value_available",
            "funding_event_window_ready",
            "funding_skew_bar_6_30_bps",
        ),
        on_missing="raise",
    )
    fdf = feat_res.data

    # At a 15m bar 3h45m after event 29: event-based skew equals exact 6-vs-30 distinct-settlement skew,
    # whereas bar-based skew over 30 x 15m bars only observes 2 settlements (event 28 & 29)!
    bar_after_29 = fdf.loc[fdf["available_ms"] == rows[29]["funding_time_ms"] + 3 * HOUR + 45 * MINUTE].iloc[0]
    assert bar_after_29["funding_value_available"] == 1.0
    assert bar_after_29["funding_event_window_ready"] == 1.0
    assert bar_after_29["funding_event_skew_6_30_bps"] == pytest.approx(expected_skew_29, abs=1e-12)
    # Bar-based skew over 6 vs 30 15m bars only sees 2 distinct settlements (event 28 & 29), NOT 30!
    assert abs(bar_after_29["funding_skew_bar_6_30_bps"] - expected_skew_29) > 0.5

    # Inside the missed 4h settlement gap (6 hours after gap_start_ms > 4h + grace):
    # Dynamic cadence staleness must set BOTH funding_value_available=0 and funding_event_window_ready=0!
    bar_in_gap = fdf.loc[fdf["available_ms"] == gap_start_ms + 6 * HOUR].iloc[0]
    assert bar_in_gap["funding_value_available"] == 0.0
    assert bar_in_gap["funding_event_window_ready"] == 0.0
    assert pd.isna(bar_in_gap["funding_event_rate_bps"])
    assert pd.isna(bar_in_gap["funding_event_skew_6_30_bps"])

    # Immediately after gap resumes (at gap_resume_ms + 1h):
    # Funding VALUE is available (1.0), while funding EVENT WINDOW is NOT ready (0.0) due to missing settlement!
    bar_after_gap = fdf.loc[fdf["available_ms"] == gap_resume_ms + HOUR].iloc[0]
    assert bar_after_gap["funding_value_available"] == 1.0
    assert bar_after_gap["funding_event_rate_bps"] == pytest.approx(3.0, abs=1e-12)
    assert bar_after_gap["funding_event_window_ready"] == 0.0
    assert pd.isna(bar_after_gap["funding_event_skew_6_30_bps"])


def test_f04_bar_based_degenerates_to_zero_on_5m_while_event_based_tracks_distinct_settlements(
    tmp_path: Path,
) -> None:
    """Explicit demonstration: on 5m bars (96 bars per 8h settlement), 6 vs 30 bar skew == 0.0."""
    t0 = to_utc_ms("2025-01-01T00:00:00Z")
    fund_rows = [
        {
            "funding_time_ms": t0 + i * 8 * HOUR,
            "available_ms": t0 + i * 8 * HOUR,
            "funding_rate": 0.0001 + (0.0004 if i >= 26 else 0.0),
            "interval_hours": 8,
        }
        for i in range(32)
    ]
    raw_fund = pd.DataFrame(fund_rows)
    # 5m anchor bars covering last 2 days (event 29..31)
    k5 = make_synthetic_klines_df(
        n_bars=2 * 288,
        frame="5m",
        start_ms=t0 + 29 * 8 * HOUR,
        base_price=60_000.0,
        seed=11,
    )
    cat = DataCatalog(
        [
            _write_parquet_partition(
                tmp_path, PartitionKey("binance", "perp", "BTCUSDT", "klines", "5m"), k5, "2025-01"
            ),
            _write_parquet_partition(
                tmp_path,
                PartitionKey("binance", "perp", "BTCUSDT", "funding", "settlement"),
                raw_fund,
                "2025-01",
            ),
        ],
        enforce_research_boundary=True,
    )
    bundle = build_feature_panel(
        cat,
        venue="binance",
        market_type="perp",
        symbol="BTCUSDT",
        frame="5m",
        start_ms=t0 + 30 * 8 * HOUR,
        end_ms=t0 + 31 * 8 * HOUR,
        warmup_bars=40,
    )
    res = feature_store_registry().compute(
        bundle.panel.data,
        features=("funding_skew_bar_6_30_bps", "funding_event_skew_6_30_bps"),
        on_missing="raise",
    )
    # 3 hours after settlement 30 (36 x 5m bars after settlement -> all 30 trailing bars identical!)
    probe = res.data.loc[res.data["available_ms"] == t0 + 30 * 8 * HOUR + 3 * HOUR].iloc[0]
    assert probe["funding_skew_bar_6_30_bps"] == pytest.approx(0.0, abs=1e-12)
    assert probe["funding_event_skew_6_30_bps"] > 2.5  # True +4 bps jump reflected!


# ---------------------------------------------------------------------------
# 4. Causal Bar Derivation & Completeness / Delayed Availability / No Invented Data
# ---------------------------------------------------------------------------


def test_causal_bar_derivation_completeness_delayed_availability_and_no_invented_data() -> None:
    t0 = DEFAULT_SYNTHETIC_START_MS
    raw_5m = make_synthetic_klines_df(n_bars=36, frame="5m", start_ms=t0, base_price=100.0, seed=5)
    # Delay availability of one 5m bar in hour 0 by +10 minutes past its close
    raw_5m.loc[11, "available_ms"] = int(raw_5m.loc[11, "close_ms"]) + 10 * MINUTE
    # Drop one 5m bar from hour 1 (incomplete bucket -> must be dropped, never invented!)
    raw_5m_gap = raw_5m.drop(index=[15]).reset_index(drop=True)
    # Remove optional trade_count to verify no zero-filling!
    raw_5m_gap = raw_5m_gap.drop(columns=["trade_count"])

    p5 = PartitionKey("binance", "perp", "BTCUSDT", "klines", "5m")
    norm_5m = normalize_klines(raw_5m_gap, p5)
    derived_1h = derive_ohlcv_bars(norm_5m, "1h", require_complete_buckets=True)

    # 3 hours of 5m input minus 1 incomplete hour -> exactly 2 derived 1h bars (hour 0 and hour 2)!
    assert len(derived_1h.data) == 2
    assert derived_1h.provenance.inventory_tags["bar_source"] == "derived_from_5m"
    assert derived_1h.provenance.inventory_tags["incomplete_buckets_dropped"] == "1"
    assert "trade_count" in derived_1h.missingness.missing_optional_columns
    assert derived_1h.data["trade_count"].isna().all()

    # Hour 0 OHLCV must match constituent 5m bars exactly, and available_ms must preserve +10m delay!
    h0 = derived_1h.data.iloc[0]
    src_h0 = raw_5m.iloc[:12]
    assert int(h0["open_ms"]) == t0
    assert int(h0["close_ms"]) == t0 + HOUR
    assert int(h0["available_ms"]) == t0 + HOUR + 10 * MINUTE
    assert h0["open"] == pytest.approx(src_h0["open"].iloc[0])
    assert h0["high"] == pytest.approx(src_h0["high"].max())
    assert h0["low"] == pytest.approx(src_h0["low"].min())
    assert h0["close"] == pytest.approx(src_h0["close"].iloc[-1])
    assert h0["quote_volume"] == pytest.approx(src_h0["quote_volume"].sum())


# ---------------------------------------------------------------------------
# 5. Missing Gaps, Stale Joins, Row-Time Availability, and No Invented Data
# ---------------------------------------------------------------------------


def test_missing_gaps_stale_joins_row_time_availability_and_no_invented_data(
    tmp_path: Path,
) -> None:
    t0 = to_utc_ms("2025-01-01T00:00:00Z")
    # Anchor 1h klines with a missing bar gap at index 25 and missing trade_count
    k1h = make_synthetic_klines_df(n_bars=60, frame="1h", start_ms=t0, base_price=2000.0, seed=19)
    k1h_gap = k1h.drop(index=[25]).reset_index(drop=True)
    # Delayed spot bar at index 10: closes at t0+11h, but available only at t0+13h!
    spot = k1h[["open_ms", "close_ms", "available_ms", "open", "high", "low", "close", "volume", "quote_volume"]].copy()
    spot.loc[10, "available_ms"] = int(spot.loc[10, "close_ms"]) + 2 * HOUR
    spot.loc[10, "close"] = 1900.0
    spot.loc[10, "low"] = min(float(spot.loc[10, "low"]), 1900.0)
    spot.loc[10, "high"] = max(float(spot.loc[10, "high"]), 1900.0)
    # Drop spot completely after index 20 so bars >= 23 become stale (> 1h tolerance)!
    spot = spot.iloc[:20].reset_index(drop=True)

    # OI with ONLY base/quote OI (no ratio columns — verify ratios stay NaN, zero substitution!)
    oi = make_synthetic_oi_metrics_df(n_rows=60, frame="1h", start_ms=t0, base_oi=50_000.0, base_price=2000.0, include_ls_ratios=False, seed=21)
    oi_no_ratios = oi.copy()

    cat = DataCatalog(
        [
            _write_parquet_partition(
                tmp_path, PartitionKey("binance", "perp", "ETHUSDT", "klines", "1h"), k1h_gap, "2025-01"
            ),
            _write_parquet_partition(
                tmp_path, PartitionKey("binance", "spot", "ETHUSDT", "klines", "1h"), spot, "2025-01"
            ),
            _write_parquet_partition(
                tmp_path, PartitionKey("binance", "perp", "ETHUSDT", "oi_metrics", "1h"), oi_no_ratios, "2025-01"
            ),
        ],
        enforce_research_boundary=True,
    )
    bundle = build_feature_panel(
        cat,
        venue="binance",
        market_type="perp",
        symbol="ETHUSDT",
        frame="1h",
        start_ms=t0,
        end_ms=t0 + 60 * HOUR,
        warmup_bars=0,
    )
    res = feature_store_registry().compute(bundle.panel.data, on_missing="nan")
    df = res.data

    # 1. CVD must be NaN for bars whose trailing 20-bar window spans the missing bar gap at index 25!
    assert pd.isna(df["cvd_quote_norm_20"].iloc[26])
    assert pd.isna(df["cvd_quote_norm_20"].iloc[43])
    # Once 20 contiguous bars accumulate after the gap (index >= 45), CVD resumes finite values!
    assert math.isfinite(float(df["cvd_quote_norm_20"].iloc[50]))

    # 2. Delayed spot bar (row 10, close=1900 available at t0+13h) MUST NOT leak at t0+11h!
    at_11h = bundle.panel.data.loc[bundle.panel.data["available_ms"] == t0 + 11 * HOUR].iloc[0]
    assert at_11h["spot_close"] != pytest.approx(1900.0)

    # 3. Stale spot past tolerance -> spot_is_available=False and perp_spot_basis_bps is NaN!
    stale_mask = bundle.panel.data["available_ms"] >= t0 + 25 * HOUR
    assert (~bundle.panel.data.loc[stale_mask, "spot_is_available"]).all()
    assert df.loc[stale_mask, "perp_spot_basis_bps"].isna().all()

    # 4. Missing OI ratio columns stay NaN (zero substitution, zero-filling prohibited)
    for ratio_feat in (
        "top_trader_ls_log_ratio",
        "top_trader_acct_ls_log_ratio",
        "global_ls_log_ratio",
        "taker_ls_vol_log_ratio",
    ):
        assert df[ratio_feat].isna().all()
        assert res.missingness_rates[ratio_feat] == 1.0


# ---------------------------------------------------------------------------
# 6. Partition-Boundary Warm-Up & Idempotent Reproducibility
# ---------------------------------------------------------------------------


def test_partition_boundary_warmup_and_idempotent_monthly_writer(tmp_path: Path) -> None:
    cat = _build_two_month_synthetic_catalog(tmp_path / "cat", symbols=("BTCUSDT", "ETHUSDT"))
    store_root = tmp_path / "feature_store"
    cfg = FeatureStoreConfig(
        output_root=store_root,
        symbols=("ETHUSDT",),
        frames=("1h",),
        periods=("2025-01", "2025-02"),
        warmup_bars=300,
    )
    builder = FeatureStoreBuilder(cat, cfg)
    manifest_1 = builder.build_all()
    assert manifest_1["partition_count"] == 2
    assert manifest_1["total_rows"] == (31 + 28) * 24

    # Idempotency check: re-running build_all must produce byte-identical Parquet SHA-256 & content hash!
    manifest_2 = builder.build_all()
    assert manifest_2["reproducible_content_hash"] == manifest_1["reproducible_content_hash"]
    for p1, p2 in zip(manifest_1["partitions"], manifest_2["partitions"], strict=True):
        assert p1["sha256"] == p2["sha256"]

    # Boundary warm-up check: Month 2 (2025-02) built independently must match continuous 2-month computation
    # with ZERO NaN cold-start cliff at 2025-02-01T00:00:00Z!
    reader = FeatureStoreReader(store_root)
    feb_partition = reader.read(
        symbol="ETHUSDT",
        frame="1h",
        start_ms=to_utc_ms("2025-02-01T00:00:00Z"),
        end_ms=to_utc_ms("2025-03-01T00:00:00Z"),
    )
    assert len(feb_partition) == 28 * 24

    # Continuous full-history panel (2024-12-01 .. 2025-03-01)
    full_bundle = build_feature_panel(
        cat,
        venue="binance",
        market_type="perp",
        symbol="ETHUSDT",
        frame="1h",
        start_ms=to_utc_ms("2024-12-01T00:00:00Z"),
        end_ms=to_utc_ms("2025-03-01T00:00:00Z"),
        warmup_bars=0,
    )
    reg = feature_store_registry()
    full_feats = reg.compute(full_bundle.panel.data, on_missing="nan").data
    feb_full = full_feats.loc[
        (full_feats["available_ms"] >= to_utc_ms("2025-02-01T00:00:00Z"))
        & (full_feats["available_ms"] < to_utc_ms("2025-03-01T00:00:00Z"))
    ].reset_index(drop=True)

    # First row of Feb must be fully warmed up across ALL 65 features (no boundary NaN cliff)!
    for fname in reg.names():
        assert pd.notna(feb_partition[fname].iloc[0]), f"Cold-start NaN at Feb boundary for {fname}"
        max_diff = float(np.nanmax(np.abs(feb_partition[fname].to_numpy() - feb_full[fname].to_numpy())))
        # Recursive Wilder/EMA decay at 300 bars is < 1e-8; finite windows are bit-exact (~1e-15).
        assert max_diff < 1e-7, f"Boundary warmup mismatch for {fname}: max_diff={max_diff}"


# ---------------------------------------------------------------------------
# 7. Mixed-Symbol Grouping & Zero Cross-Symbol Leakage
# ---------------------------------------------------------------------------


def test_mixed_symbol_grouping_and_zero_cross_symbol_leakage(tmp_path: Path) -> None:
    cat_a = _build_two_month_synthetic_catalog(tmp_path / "cat_a", sol_price_multiplier=1.0)
    cat_b = _build_two_month_synthetic_catalog(tmp_path / "cat_b", sol_price_multiplier=7.5)

    store_a = tmp_path / "store_a"
    store_b = tmp_path / "store_b"

    for cat, root in ((cat_a, store_a), (cat_b, store_b)):
        cfg = FeatureStoreConfig(
            output_root=root,
            symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
            frames=("1h",),
            periods=("2025-01",),
            warmup_bars=120,
        )
        FeatureStoreBuilder(cat, cfg).build_all()

    man_a = FeatureStoreReader(store_a).load_manifest()
    man_b = FeatureStoreReader(store_b).load_manifest()

    sha_a = {p["symbol"]: p["sha256"] for p in man_a["partitions"]}
    sha_b = {p["symbol"]: p["sha256"] for p in man_b["partitions"]}

    # Mutating SOLUSDT must NOT change BTCUSDT or ETHUSDT feature files by a single bit!
    assert sha_a["BTCUSDT"] == sha_b["BTCUSDT"]
    assert sha_a["ETHUSDT"] == sha_b["ETHUSDT"]
    assert sha_a["SOLUSDT"] != sha_b["SOLUSDT"]

    # BTCUSDT cross-asset features stay explicitly null (self-benchmark), while ETH/SOL are populated!
    reader_a = FeatureStoreReader(store_a)
    btc_df = reader_a.read(symbol="BTCUSDT", frame="1h")
    eth_df = reader_a.read(symbol="ETHUSDT", frame="1h")
    sol_df = reader_a.read(symbol="SOLUSDT", frame="1h")
    assert btc_df["rel_return_vs_btc_6"].isna().all()
    assert btc_df["rolling_beta_btc_24"].isna().all()
    assert eth_df["rel_return_vs_btc_6"].notna().all()
    assert sol_df["rolling_beta_btc_24"].notna().all()


# ---------------------------------------------------------------------------
# 8. Prior F05: DuckDB Smoke / PyArrow Fallback, Holdout Guard, and CLI
# ---------------------------------------------------------------------------


def test_f05_duckdb_smoke_pyarrow_fallback_holdout_guard_and_cli(tmp_path: Path) -> None:
    bundle = materialize_synthetic_bundle(tmp_path / "synth", n_1h_bars=80)
    store_root = tmp_path / "cli_store"

    # CLI registry & readiness commands
    reg_out = tmp_path / "reg.json"
    assert cli_main(["registry", "--output", str(reg_out)]) == 0
    assert json.loads(reg_out.read_text(encoding="utf-8"))["schema_version"] == FEATURE_STORE_SCHEMA_VERSION

    ready_out = tmp_path / "ready.json"
    assert cli_main(["readiness", "--manifest", str(bundle.manifest_path), "--output", str(ready_out)]) == 0
    ready_payload = json.loads(ready_out.read_text(encoding="utf-8"))
    assert ready_payload["readiness_by_symbol_frame"]["SOLUSDT"]["1h"]["anchor_bar_status"] == "PENDING_DATA03"

    # CLI build command
    assert (
        cli_main(
            [
                "build",
                "--manifest",
                str(bundle.manifest_path),
                "--output-root",
                str(store_root),
                "--symbols",
                "BTCUSDT,ETHUSDT",
                "--frames",
                "1h",
                "--periods",
                "2025-01",
                "--warmup-bars",
                "0",
            ]
        )
        == 0
    )

    # F05 smoke check (PyArrow fallback when native duckdb is absent, or native if installed)
    smoke_out = tmp_path / "smoke.json"
    assert cli_main(["smoke-read", "--store-root", str(store_root), "--output", str(smoke_out)]) == 0
    smoke = json.loads(smoke_out.read_text(encoding="utf-8"))
    assert smoke["row_count_parity"] is True
    assert smoke["partition_files_checked"] == 2
    assert smoke["pyarrow_total_rows"] == 160

    # Also test injected DuckDB-compatible connection path directly
    class _StubCursor:
        def __init__(self, df: pd.DataFrame) -> None:
            self._df = df

        def fetchdf(self) -> pd.DataFrame:
            return self._df

    class _StubDuckDBConn:
        def __init__(self) -> None:
            self.executed_sql: list[str] = []

        def execute(self, sql: str, params: list[Any]) -> _StubCursor:
            self.executed_sql.append(sql)
            files = params[0]
            rows = []
            for fp in files:
                df = pq.read_table(fp).to_pandas()
                rows.append(
                    {
                        "symbol": str(df["symbol"].iloc[0]),
                        "frame": str(df["frame"].iloc[0]),
                        "row_count": len(df),
                        "min_available_ms": int(df["available_ms"].min()),
                        "max_available_ms": int(df["available_ms"].max()),
                    }
                )
            return _StubCursor(pd.DataFrame(rows))

    stub = _StubDuckDBConn()
    injected_smoke = run_duckdb_f05_smoke(store_root, duckdb_connection=stub)
    assert injected_smoke["row_count_parity"] is True
    assert injected_smoke["duckdb_total_rows"] == 160
    assert "read_parquet" in stub.executed_sql[0]

    # Holdout boundary enforcement (2026-05 and holdout paths must fail closed!)
    with pytest.raises(ResearchError, match="holdout"):
        FeatureStoreConfig(output_root=tmp_path / "final_holdout_features", periods=("2025-01",))

    bad_cfg = FeatureStoreConfig(
        output_root=tmp_path / "safe_store",
        symbols=("BTCUSDT",),
        frames=("1h",),
        periods=("2026-05",),
    )
    with pytest.raises(ResearchError, match="holdout"):
        FeatureStoreBuilder(bundle.catalog, bad_cfg).build_all()


# ---------------------------------------------------------------------------
# 9. Actual Bounded Pre-Holdout Samples (BTCUSDT, ETHUSDT, SOLUSDT if DEV accessible)
# ---------------------------------------------------------------------------


def test_actual_dev_btc_eth_sol_bounded_samples(tmp_path: Path) -> None:
    manifest_path = Path(
        "/root/workspace/quant/evidence/PKG-V15-ML-DATA01-INVENTORY-20261208/"
        "local_and_official_coverage.json"
    )
    if not manifest_path.exists():
        pytest.skip("Actual DATA01 manifest not present on host")

    catalog = DataCatalog.from_manifest(manifest_path, enforce_research_boundary=True)
    readiness = build_readiness_matrix(catalog)
    assert readiness["readiness_by_symbol_frame"]["LINKUSDT"]["1h"]["anchor_bar_status"] == "PENDING_DATA03"
    assert readiness["readiness_by_symbol_frame"]["HYPEUSDT"]["1h"]["anchor_bar_status"] == "PENDING_DATA03"

    has_sol_dev = catalog.has(PartitionKey("binance", "perp", "SOLUSDT", "klines", "1h"))
    symbols = ("BTCUSDT", "ETHUSDT", "SOLUSDT") if has_sol_dev else ("BTCUSDT", "ETHUSDT")

    store_root = tmp_path / "actual_sample_store"
    cfg = FeatureStoreConfig(
        output_root=store_root,
        symbols=symbols,
        frames=("1h",),
        periods=("2026-01",),
        warmup_bars=120,
    )
    manifest = FeatureStoreBuilder(catalog, cfg).build_all()
    assert manifest["partition_count"] == len(symbols)

    reader = FeatureStoreReader(store_root)
    cutoff = research_holdout_start_ms()

    btc_1h = reader.read(symbol="BTCUSDT", frame="1h")
    assert len(btc_1h) == 31 * 24
    assert int(btc_1h["available_ms"].max()) < cutoff
    assert (btc_1h["available_ms"] >= btc_1h["close_ms"]).all()
    # BTC 2026-01 has real spot/mark/index/premium (derived from 1m C1) and funding;
    # OI is populated when DEV SQLite is accessible, and strictly null when outside sandbox.
    has_btc_oi = catalog.has(PartitionKey("binance", "perp", "BTCUSDT", "oi_metrics", "5m"))
    assert btc_1h["perp_spot_basis_bps"].notna().mean() > 0.95
    assert btc_1h["mark_index_basis_bps"].notna().mean() > 0.95
    assert btc_1h["premium_index_bps"].notna().mean() > 0.95
    assert btc_1h["funding_event_skew_6_30_bps"].notna().mean() > 0.95
    if has_btc_oi:
        assert btc_1h["oi_log_change_1"].notna().mean() > 0.95
    else:
        assert btc_1h["oi_log_change_1"].isna().all()
    assert btc_1h["regime_state"].dropna().isin({"TREND", "RANGE", "TRANSITION"}).all()
    # OI ratio columns absent in DEV SQLite must remain strictly null (no fabrication!)
    assert btc_1h["top_trader_ls_log_ratio"].isna().all()

    eth_1h = reader.read(symbol="ETHUSDT", frame="1h")
    assert len(eth_1h) == 31 * 24
    assert eth_1h["rel_return_vs_btc_6"].notna().mean() > 0.95
    assert eth_1h["rolling_beta_btc_24"].notna().mean() > 0.95
    if catalog.has(PartitionKey("binance", "perp", "ETHUSDT", "funding", "settlement")):
        eth_fund_cov = eth_1h["funding_event_skew_6_30_bps"].notna().mean()
        if has_sol_dev:
            assert eth_fund_cov > 0.95

    if has_sol_dev:
        sol_1h = reader.read(symbol="SOLUSDT", frame="1h")
        assert len(sol_1h) == 31 * 24
        assert sol_1h["rel_return_vs_btc_6"].notna().mean() > 0.95
        assert sol_1h["funding_event_skew_6_30_bps"].notna().mean() > 0.95
        assert sol_1h["oi_log_change_1"].notna().mean() > 0.95
        # SOL has no local spot/mark/index/premium -> strictly null!
        assert sol_1h["perp_spot_basis_bps"].isna().all()
