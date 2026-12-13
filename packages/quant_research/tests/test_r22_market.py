"""Synthetic unit tests for R22 S1-B causal market projection helpers."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from quant_research._common import DAY, HOUR, MINUTE, ResearchError
from quant_research.r22.market import (
    DEFAULT_PROXY_INSTRUMENT_SCHEDULES,
    DEV_CUTOFF_MS,
    DEV_START_MS,
    EffectiveInstrumentFilter,
    InstrumentFilterSchedule,
    MarketProvenance,
    MarketQuality,
    MarketRecord,
    align_causal_streams,
    audit_price_precision,
    enforce_dev_window,
    funding_known_mask,
    normalize_timestamps_checked,
    project_data03_stream,
    project_data04_stream,
    project_memory_stream,
    resolve_data03_partitions,
    validate_partition_path,
)
from quant_research.records import (
    ARCHIVE_FINAL_BAR,
    MODELED_CONSERVATIVE_LAG,
    LookaheadError,
)

M5 = 5 * MINUTE
START_2024_01 = 1_704_067_200_000  # 2024-01-01T00:00:00Z
APR_2026_START = 1_774_915_200_000  # 2026-04-01T00:00:00Z (wait: verify exact UTC below)
# Exact 2026-04-01T00:00:00Z = DEV_CUTOFF_MS - 30 * DAY
APR_2026_EXACT = DEV_CUTOFF_MS - 30 * DAY


def _write_parquet(path: Path, df: pd.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pandas(df, preserve_index=False), path)


def test_market_record_contract_and_causality_guards() -> None:
    prov = MarketProvenance(
        source_backend="memory",
        source_paths=(),
        availability_basis=ARCHIVE_FINAL_BAR,
        source_time_unit="ms",
        cutoff_ms=DEV_CUTOFF_MS,
    )
    qual = MarketQuality(is_complete=True, release_lag_ms=0, filter_status="UNVERIFIED_PROXY")
    rec = MarketRecord(
        instrument="ETHUSDT",
        source="binance/perp/ETHUSDT/klines/5m",
        event_time_ms=START_2024_01 + M5,
        interval_open_ms=START_2024_01,
        interval_close_ms=START_2024_01 + M5,
        available_ms=START_2024_01 + M5,
        time_unit="ms",
        value={"close": 2300.5},
        quality=qual,
        provenance=prov,
    )
    payload = rec.as_dict()
    assert payload["instrument"] == "ETHUSDT"
    assert payload["source"] == "binance/perp/ETHUSDT/klines/5m"
    assert payload["event_time_ms"] == START_2024_01 + M5
    assert payload["interval_open_ms"] == START_2024_01
    assert payload["interval_close_ms"] == START_2024_01 + M5
    assert payload["available_ms"] == START_2024_01 + M5
    assert payload["time_unit"] == "ms"
    assert payload["value"]["close"] == 2300.5
    assert payload["quality"]["is_complete"] is True
    assert payload["provenance"]["availability_basis"] == ARCHIVE_FINAL_BAR

    # Lookahead: available_ms before event_time_ms must fail closed.
    with pytest.raises(LookaheadError):
        MarketRecord(
            instrument="ETHUSDT",
            source="binance/perp/ETHUSDT/klines/5m",
            event_time_ms=START_2024_01 + M5,
            interval_open_ms=START_2024_01,
            interval_close_ms=START_2024_01 + M5,
            available_ms=START_2024_01 + M5 - 1,
            time_unit="ms",
            value={"close": 2300.5},
            quality=qual,
            provenance=prov,
        )

    # Cutoff violation must fail closed.
    with pytest.raises(LookaheadError):
        MarketRecord(
            instrument="ETHUSDT",
            source="binance/perp/ETHUSDT/klines/5m",
            event_time_ms=DEV_CUTOFF_MS,
            available_ms=DEV_CUTOFF_MS,
            time_unit="ms",
            value={"close": 2300.5},
            quality=qual,
            provenance=prov,
        )


def test_missing_buckets_and_contiguous_warmup_reset() -> None:
    # 10 expected 5m buckets, dropping buckets 3, 4 (interior 2-bar gap) and 9 (trailing).
    present_idx = [0, 1, 2, 5, 6, 7, 8]
    opens = [START_2024_01 + i * M5 for i in present_idx]
    df = pd.DataFrame(
        {
            "open_ms": opens,
            "close_ms": [t + M5 for t in opens],
            "available_ms": [t + M5 for t in opens],
            "open": [100.0 + i for i in present_idx],
            "high": [101.0 + i for i in present_idx],
            "low": [99.0 + i for i in present_idx],
            "close": [100.5 + i for i in present_idx],
        }
    )
    stream = project_memory_stream(
        df,
        instrument="ETHUSDT",
        dataset="klines",
        frame="5m",
        start_ms=START_2024_01,
        end_ms=START_2024_01 + 10 * M5,
        warmup_bars=2,
    )
    diag = stream.diagnostics
    assert diag.expected_grid_count == 10
    assert diag.row_count == 7
    assert diag.missing_buckets == 3
    assert len(diag.gaps) == 2
    assert diag.gaps[0].missing_count == 2
    assert diag.gaps[1].missing_count == 1

    # Warm-up requires 2 prior contiguous bars (so 3rd contiguous bar is first ready).
    # Before gap: idx 0, 1 warmup -> idx 2 ready.
    # After gap at bucket 5: run resets -> buckets 5, 6 warmup -> buckets 7, 8 ready!
    assert stream.data["quality_gap_before"].tolist() == [
        False,
        False,
        False,
        True,
        False,
        False,
        False,
    ]
    assert stream.data["quality_is_warmup"].tolist() == [
        True,
        True,
        False,
        True,
        True,
        False,
        False,
    ]
    assert diag.warmup_rows == 4

    records = stream.to_records()
    assert len(records) == 7
    assert records[3].quality.gap_before is True
    assert records[3].quality.is_warmup is True
    assert records[5].quality.is_warmup is False


def test_mixed_time_units_reject_by_default_and_audit_when_explicit() -> None:
    # Numeric ms (2024-12-31) mixed with us (2025-01-01) as in raw Binance Spot archives.
    ts_ms_2024 = 1_735_689_300_000  # 2024-12-31T23:55:00Z in ms
    ts_us_2025 = 1_735_689_600_000_000  # 2025-01-01T00:00:00Z in us
    numeric_mixed = pd.Series([ts_ms_2024, ts_us_2025], dtype="int64")

    with pytest.raises(ResearchError, match="Mixed timestamp units"):
        normalize_timestamps_checked(numeric_mixed, allow_mixed_units=False)

    norm_num, units_num, mixed_num = normalize_timestamps_checked(
        numeric_mixed, allow_mixed_units=True
    )
    assert mixed_num is True
    assert units_num == ("ms", "us")
    assert norm_num.tolist() == [1_735_689_300_000, 1_735_689_600_000]

    # Object/string mixed units (seconds + ms + ISO) must also be caught.
    str_mixed = pd.Series(["1735689300", "1735689600000", "2025-01-01T00:05:00Z"])
    with pytest.raises(ResearchError, match="Mixed timestamp units"):
        normalize_timestamps_checked(str_mixed, allow_mixed_units=False)

    norm_str, units_str, mixed_str = normalize_timestamps_checked(str_mixed, allow_mixed_units=True)
    assert mixed_str is True
    assert units_str == ("iso", "ms", "s")
    assert norm_str.tolist() == [1_735_689_300_000, 1_735_689_600_000, 1_735_689_900_000]

    # Memory stream propagates mixed-unit rejection & audit provenance cleanly.
    raw_mixed_df = pd.DataFrame(
        {
            "open_ms": [ts_ms_2024, ts_us_2025],
            "close": [93000.0, 93100.0],
        }
    )
    with pytest.raises(ResearchError, match="Mixed timestamp units"):
        project_memory_stream(
            raw_mixed_df,
            instrument="BTCUSDT",
            dataset="klines",
            frame="5m",
            market_type="spot",
            start_ms=ts_ms_2024,
            end_ms=ts_ms_2024 + 2 * M5,
            allow_mixed_units=False,
        )
    audited = project_memory_stream(
        raw_mixed_df,
        instrument="BTCUSDT",
        dataset="klines",
        frame="5m",
        market_type="spot",
        start_ms=ts_ms_2024,
        end_ms=ts_ms_2024 + 2 * M5,
        allow_mixed_units=True,
    )
    assert audited.diagnostics.mixed_time_units_detected is True
    assert audited.diagnostics.detected_time_units == ("ms", "us")
    assert audited.provenance.source_time_unit == "mixed(ms,us)"


def test_delayed_availability_and_out_of_order_causal_join() -> None:
    # Anchor: 6 consecutive 5m perp bars.
    opens = [START_2024_01 + i * M5 for i in range(6)]
    anchor_df = pd.DataFrame(
        {
            "open_ms": opens,
            "close_ms": [t + M5 for t in opens],
            "available_ms": [t + M5 for t in opens],
            "close": [42000.0 + i * 10.0 for i in range(6)],
        }
    )
    anchor = project_memory_stream(
        anchor_df,
        instrument="BTCUSDT",
        dataset="klines",
        frame="5m",
        start_ms=START_2024_01,
        end_ms=START_2024_01 + 6 * M5,
    )

    # OI stream with conservative +5m lag PLUS one delayed out-of-order row:
    # - event t=0 -> available at t+5m (normal 5m lag)
    # - event t=5m -> delayed! arrives at t+20m (after event t=10m already arrived at t+15m)
    # - event t=10m -> available at t+15m
    # - event t=15m -> available at t+25m (10m release lag)
    oi_df = pd.DataFrame(
        {
            "create_time_ms": [
                START_2024_01,
                START_2024_01 + M5,
                START_2024_01 + 2 * M5,
                START_2024_01 + 3 * M5,
            ],
            "available_ms": [
                START_2024_01 + M5,
                START_2024_01 + 4 * M5,  # out-of-order late backfill!
                START_2024_01 + 3 * M5,
                START_2024_01 + 5 * M5,
            ],
            "sum_open_interest": [100.0, 999.0, 120.0, 130.0],
            "count_toptrader_long_short_ratio": [np.nan, 1.1, 1.2, 1.3],
        }
    )
    oi_stream = project_memory_stream(
        oi_df,
        instrument="BTCUSDT",
        dataset="oi_metrics",
        frame="5m",
        start_ms=START_2024_01,
        end_ms=START_2024_01 + 4 * M5,
        availability_basis=MODELED_CONSERVATIVE_LAG,
    )
    assert oi_stream.diagnostics.delayed_rows == 4
    assert oi_stream.diagnostics.release_lag_min_ms == M5
    assert oi_stream.diagnostics.release_lag_max_ms == 3 * M5
    assert oi_stream.diagnostics.field_null_counts["count_toptrader_long_short_ratio"] == 1

    # Under latest_event watermark: late event t=5m (value=999.0) arriving at t+20m
    # must NEVER regress state backwards past event t=10m (value=120.0) already seen at t+15m!
    aligned = align_causal_streams(
        anchor,
        {"oi": oi_stream},
        max_staleness_ms={"oi": HOUR},
        delayed_policy="latest_event",
    )
    assert aligned.join_coverage["oi_"].superseded_late_rows == 1
    assert aligned.data["oi_sum_open_interest"].tolist() == [
        100.0,  # anchor available t+5m -> sees t=0 (avail t+5m)
        100.0,  # anchor available t+10m -> still t=0 (t=5m not yet available!)
        120.0,  # anchor available t+15m -> sees t=10m (avail t+15m)
        120.0,  # anchor available t+20m -> late t=5m suppressed by watermark!
        130.0,  # anchor available t+25m -> sees t=15m (avail t+25m)
        130.0,  # anchor available t+30m -> carries t=15m within staleness
    ]
    # Lookahead check: negative age is impossible.
    assert (aligned.data["oi_age_ms"] >= 0).all()

    # delayed_policy="reject" fails closed on availability inversion.
    with pytest.raises(ResearchError, match="out-of-order"):
        align_causal_streams(anchor, {"oi": oi_stream}, delayed_policy="reject")


def test_funding_off_grid_jitter_and_cadence_grace_no_snapping() -> None:
    # Off-grid settlement +27ms after 08:00 UTC and cadence transitions 8h -> 4h -> 2h -> 8h
    # matching Binance SOLUSDT Nov 2022 semantics (0 missing settlements) + true gap check.
    t0 = START_2024_01
    t1 = t0 + 8 * HOUR + 27  # +27 ms off-grid (8h)
    t2 = t0 + 12 * HOUR + 5  # +5 ms off-grid (switch 8h -> 4h; elapsed=4h == new)
    t3 = t0 + 16 * HOUR + 11  # switch 4h -> 2h; elapsed=4h == prev -> 0 missing!
    t4 = t0 + 18 * HOUR + 3  # 2h cadence
    f_df = pd.DataFrame(
        {
            "funding_time_ms": [t0, t1, t2, t3, t4],
            "available_ms": [t0, t1, t2, t3, t4],
            "funding_rate": [0.0001, 0.0002, -0.0003, -0.0004, -0.0002],
            "interval_hours": [8, 8, 4, 2, 2],
            "mark_price": [np.nan, np.nan, np.nan, np.nan, np.nan],
        }
    )
    f_stream = project_memory_stream(
        f_df,
        instrument="SOLUSDT",
        dataset="funding",
        frame="settlement",
        start_ms=t0,
        end_ms=t0 + DAY,
    )
    assert f_stream.diagnostics.off_grid_event_count == 4
    assert f_stream.diagnostics.off_grid_max_ms == 27
    assert f_stream.diagnostics.missing_buckets == 0
    assert f_stream.diagnostics.field_null_rates["mark_price"] == 1.0
    assert f_stream.diagnostics.funding_continuity is not None
    assert f_stream.diagnostics.funding_continuity["observed_intervals_hours"] == [2, 4, 8]
    assert len(f_stream.diagnostics.funding_continuity["transitions"]) == 2

    # Decision at exact nominal 08:00:00.000Z MUST NOT see the +27ms future settlement!
    decisions = pd.Series(
        [
            t0 + 8 * HOUR,  # 27ms before t1 -> must still see t0 (within 8h+grace)
            t1,  # exact tie -> sees t1
            t2
            + 4 * HOUR
            + 2 * MINUTE,  # beyond 4h + 1m grace (using t2's cadence) -> wait t3 is at t0+16h+11ms
        ]
    )
    known = funding_known_mask(decisions, f_stream)
    assert known["funding_funding_time_ms"].tolist() == [t0, t1, t3]
    assert known["funding_within_cadence"].tolist() == [True, True, True]

    # Explicit stale decision beyond 2h + 1m grace after t4 -> within_cadence=False.
    stale_check = funding_known_mask(pd.Series([t4 + 2 * HOUR + 2 * MINUTE]), f_stream)
    assert stale_check["funding_within_cadence"].tolist() == [False]

    # Genuine missing settlement (16h jump under 8h cadence) must still be caught!
    gap_df = pd.DataFrame(
        {
            "funding_time_ms": [t0, t0 + 16 * HOUR],
            "available_ms": [t0, t0 + 16 * HOUR],
            "funding_rate": [0.0001, 0.0002],
            "interval_hours": [8, 8],
            "mark_price": [np.nan, np.nan],
        }
    )
    gap_stream = project_memory_stream(
        gap_df,
        instrument="BTCUSDT",
        dataset="funding",
        frame="settlement",
        start_ms=t0,
        end_ms=t0 + DAY,
    )
    assert gap_stream.diagnostics.missing_buckets == 1
    assert gap_stream.data["quality_gap_before"].tolist() == [False, True]


def test_cutoff_rejection_before_forbidden_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = False

    def _boom(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("Parquet reader must not be invoked on rejected cutoff/path")

    monkeypatch.setattr(pq, "read_table", _boom)

    # 1. Window exceeding DEV_CUTOFF_MS rejected before reading anything.
    with pytest.raises(LookaheadError):
        enforce_dev_window(DEV_CUTOFF_MS - DAY, DEV_CUTOFF_MS + M5)
    with pytest.raises(LookaheadError):
        enforce_dev_window(DEV_CUTOFF_MS, DEV_CUTOFF_MS + DAY)

    # 2. Holdout / L3 / post-cutoff period paths rejected before file open.
    with pytest.raises(LookaheadError):
        validate_partition_path(tmp_path / "holdout" / "part-000.parquet")
    with pytest.raises(LookaheadError):
        validate_partition_path(tmp_path / "l3_sealed" / "part-000.parquet")
    with pytest.raises(LookaheadError):
        validate_partition_path(tmp_path / "period=2026-05" / "part-000.parquet")

    # 3. Manifest with post-cutoff period rejected before pq.read_table is ever called.
    bad_part = (
        tmp_path
        / "normalized/venue=binance/market_type=perp/symbol=BTCUSDT/dataset=klines/frame=5m/period=2026-05/part-000.parquet"
    )
    bad_part.parent.mkdir(parents=True, exist_ok=True)
    bad_part.write_bytes(b"not-even-parquet")
    manifest = {
        "entries": [
            {
                "partition": {
                    "venue": "binance",
                    "market_type": "perp",
                    "symbol": "BTCUSDT",
                    "dataset": "klines",
                    "frame": "5m",
                },
                "locator": [str(bad_part)],
            }
        ]
    }
    mpath = tmp_path / "inventory_v1.json"
    mpath.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(LookaheadError):
        project_data03_stream(
            mpath,
            symbol="BTCUSDT",
            dataset="klines",
            frame="5m",
            start_ms=DEV_CUTOFF_MS,
            end_ms=DEV_CUTOFF_MS + DAY,
        )
    with pytest.raises(LookaheadError):
        resolve_data03_partitions(
            mpath,
            symbol="BTCUSDT",
            dataset="klines",
            frame="5m",
            start_ms=APR_2026_EXACT,
            end_ms=DEV_CUTOFF_MS + DAY,
        )
    # Forbidden outcome column rejected before read.
    with pytest.raises(ResearchError, match="Non-market / outcome column"):
        project_data03_stream(
            mpath,
            symbol="BTCUSDT",
            dataset="klines",
            frame="5m",
            start_ms=APR_2026_EXACT,
            end_ms=DEV_CUTOFF_MS,
            columns=("close", "forward_return_1h"),
        )
    assert called is False


def test_effective_instrument_filter_and_price_precision_audit() -> None:
    # BTC reference proxy tick=0.10 flags 0.05 prices without mutating values.
    proxy = DEFAULT_PROXY_INSTRUMENT_SCHEDULES["BTCUSDT"]
    df = pd.DataFrame(
        {
            "open_ms": [DEV_START_MS, DEV_START_MS + M5],
            "close_ms": [DEV_START_MS + M5, DEV_START_MS + 2 * M5],
            "available_ms": [DEV_START_MS + M5, DEV_START_MS + 2 * M5],
            "open": [57000.05, 57010.10],
            "high": [57020.00, 57020.20],
            "low": [56990.00, 57000.00],
            "close": [57010.10, 57015.00],
        }
    )
    audit, statuses = audit_price_precision(df, proxy)
    assert audit.off_tick_rows == 1
    assert audit.off_tick_cells == 1
    assert audit.off_tick_months == ("2021-12",)
    assert audit.term_bases_observed == ("PROXY_ASSUMPTION",)
    assert statuses.tolist() == ["OFF_REFERENCE_TICK", "UNVERIFIED_PROXY"]
    # Original prices are never rounded/mutated.
    assert df["open"].iloc[0] == 57000.05

    # Effective-dated verified schedule handles historical tick transition cleanly.
    t_switch = DEV_START_MS + M5
    verified_sched = InstrumentFilterSchedule(
        "BTCUSDT",
        (
            EffectiveInstrumentFilter(
                instrument="BTCUSDT",
                effective_from_ms=DEV_START_MS,
                effective_to_ms=t_switch,
                tick_size=Decimal("0.01"),
                lot_step=Decimal("0.001"),
                min_qty=Decimal("0.001"),
                min_notional=Decimal("5"),
                maker_fee_bps=Decimal("2.0"),
                taker_fee_bps=Decimal("4.0"),
                funding_interval_hours=8,
                term_basis="VERIFIED_EXCHANGE_SPEC",
                source_note="Synthetic historical spec before tick change",
            ),
            EffectiveInstrumentFilter(
                instrument="BTCUSDT",
                effective_from_ms=t_switch,
                effective_to_ms=None,
                tick_size=Decimal("0.10"),
                lot_step=Decimal("0.001"),
                min_qty=Decimal("0.001"),
                min_notional=Decimal("50"),
                maker_fee_bps=Decimal("2.0"),
                taker_fee_bps=Decimal("5.0"),
                funding_interval_hours=8,
                term_basis="VERIFIED_EXCHANGE_SPEC",
                source_note="Synthetic spec after tick change",
            ),
        ),
    )
    audit_v, statuses_v = audit_price_precision(df, verified_sched)
    assert audit_v.off_tick_rows == 0
    assert audit_v.term_bases_observed == ("VERIFIED_EXCHANGE_SPEC",)
    assert statuses_v.tolist() == ["WITHIN_REFERENCE_FILTER", "WITHIN_REFERENCE_FILTER"]


def test_parquet_data03_and_data04_roundtrip_and_terminal_cutoff_exclusion(tmp_path: Path) -> None:
    # Build synthetic 2026-04 partition including the terminal bar closing AT DEV_CUTOFF_MS!
    last_valid_open = DEV_CUTOFF_MS - 2 * M5  # 2026-04-30T23:50:00Z -> closes 23:55
    terminal_open = DEV_CUTOFF_MS - M5  # 2026-04-30T23:55:00Z -> closes 2026-05-01T00:00 (EXCLUDED)

    kline_path = (
        tmp_path
        / "normalized/venue=binance/market_type=perp/symbol=ETHUSDT/dataset=klines/frame=5m/period=2026-04/part-000.parquet"
    )
    kline_df = pd.DataFrame(
        {
            "open_ms": [last_valid_open - M5, last_valid_open, terminal_open],
            "close_ms": [last_valid_open, last_valid_open + M5, DEV_CUTOFF_MS],
            "available_ms": [last_valid_open, last_valid_open + M5, DEV_CUTOFF_MS],
            "open": [3000.0, 3001.0, 3002.0],
            "high": [3005.0, 3006.0, 3007.0],
            "low": [2995.0, 2996.0, 2997.0],
            "close": [3001.0, 3002.0, 3003.0],
            "volume": [10.0, 11.0, 12.0],
            "quote_volume": [30000.0, 33000.0, 36000.0],
            "trade_count": [100, 110, 120],
            "taker_buy_volume": [5.0, 6.0, 7.0],
            "taker_buy_quote_volume": [15000.0, 18000.0, 21000.0],
            "taker_sell_volume": [5.0, 5.0, 5.0],
            "taker_sell_quote_volume": [15000.0, 15000.0, 15000.0],
        }
    )
    _write_parquet(kline_path, kline_df)

    oi_path = (
        tmp_path
        / "normalized/venue=binance/market_type=perp/symbol=ETHUSDT/dataset=oi_metrics/frame=5m/period=2026-04/part-000.parquet"
    )
    oi_df = pd.DataFrame(
        {
            "create_time_ms": [last_valid_open - M5, last_valid_open, terminal_open],
            "available_ms": [last_valid_open, last_valid_open + M5, DEV_CUTOFF_MS],
            "sum_open_interest": [50000.0, 50100.0, 50200.0],
            "sum_open_interest_value": [1.5e8, 1.503e8, 1.506e8],
            "count_toptrader_long_short_ratio": [np.nan, 1.25, 1.30],
            "sum_toptrader_long_short_ratio": [np.nan, 1.15, 1.20],
            "count_long_short_ratio": [1.4, 1.42, 1.45],
            "sum_taker_long_short_vol_ratio": [0.95, 1.05, 1.10],
        }
    )
    _write_parquet(oi_path, oi_df)

    manifest_path = tmp_path / "inventory_v1.json"
    manifest_payload = {
        "entries": [
            {
                "partition": {
                    "venue": "binance",
                    "market_type": "perp",
                    "symbol": "ETHUSDT",
                    "dataset": "klines",
                    "frame": "5m",
                },
                "locator": [str(kline_path)],
            },
            {
                "partition": {
                    "venue": "binance",
                    "market_type": "perp",
                    "symbol": "ETHUSDT",
                    "dataset": "oi_metrics",
                    "frame": "5m",
                },
                "locator": [str(oi_path)],
            },
        ]
    }
    manifest_path.write_text(json.dumps(manifest_payload), encoding="utf-8")
    m_sha = hashlib.sha256(manifest_path.read_bytes()).hexdigest()

    # Wrong manifest SHA-256 must fail closed.
    with pytest.raises(ResearchError, match="SHA-256 mismatch"):
        project_data03_stream(
            manifest_path,
            symbol="ETHUSDT",
            dataset="klines",
            frame="5m",
            start_ms=last_valid_open - M5,
            end_ms=DEV_CUTOFF_MS,
            expected_manifest_sha256="0" * 64,
        )

    k_stream = project_data03_stream(
        manifest_path,
        symbol="ETHUSDT",
        dataset="klines",
        frame="5m",
        start_ms=last_valid_open - M5,
        end_ms=DEV_CUTOFF_MS,
        columns=("open", "high", "low", "close"),
        expected_manifest_sha256=m_sha,
    )
    # Terminal bar closing AT DEV_CUTOFF_MS must be excluded!
    assert len(k_stream.data) == 2
    assert (k_stream.data["close_ms"] < DEV_CUTOFF_MS).all()
    assert k_stream.diagnostics.missing_buckets == 0

    # OI stream retains field-specific ratio nulls and supports release-lag override.
    oi_base = project_data03_stream(
        manifest_path,
        symbol="ETHUSDT",
        dataset="oi_metrics",
        frame="5m",
        start_ms=last_valid_open - M5,
        end_ms=DEV_CUTOFF_MS,
        expected_manifest_sha256=m_sha,
    )
    assert len(oi_base.data) == 2
    assert oi_base.diagnostics.release_lag_min_ms == M5
    assert oi_base.diagnostics.field_null_counts["count_toptrader_long_short_ratio"] == 1
    assert oi_base.provenance.notes["publication_time_status"] == "UNOBSERVED_MODELED_LAG_ONLY"

    oi_lag10 = project_data03_stream(
        manifest_path,
        symbol="ETHUSDT",
        dataset="oi_metrics",
        frame="5m",
        start_ms=last_valid_open - M5,
        end_ms=DEV_CUTOFF_MS,
        oi_lag_override_ms=10 * MINUTE,
        expected_manifest_sha256=m_sha,
    )
    # With +10m lag, last_valid_open (23:50) becomes available at 00:00 = cutoff -> excluded!
    assert len(oi_lag10.data) == 1
    assert oi_lag10.diagnostics.release_lag_min_ms == 10 * MINUTE

    # DATA-04 feature store mini round-trip.
    fs_root = tmp_path / "fs_v2"
    fs_rel = "partitions/venue=binance/market_type=perp/symbol=ETHUSDT/frame=5m/period=2026-04/features.parquet"
    fs_df = pd.DataFrame(
        {
            "symbol": ["ETHUSDT", "ETHUSDT"],
            "frame": ["5m", "5m"],
            "open_ms": [last_valid_open - M5, last_valid_open],
            "close_ms": [last_valid_open, last_valid_open + M5],
            "available_ms": [last_valid_open, last_valid_open + M5],
            "atr_pct_14": [0.005, 0.006],
            "oi_age_ms": [0, 0],
        }
    )
    _write_parquet(fs_root / fs_rel, fs_df)
    fs_manifest = {
        "registry_version": "v1.1.0",
        "registry_hash": "synthetic",
        "reproducible_content_hash": "synthetic",
        "partitions": [
            {
                "venue": "binance",
                "market_type": "perp",
                "symbol": "ETHUSDT",
                "frame": "5m",
                "period": "2026-04",
                "period_start_ms": APR_2026_EXACT,
                "period_end_ms": DEV_CUTOFF_MS,
                "relative_path": fs_rel,
                "rows": 2,
            }
        ],
    }
    fs_manifest_path = fs_root / "feature_store_manifest.json"
    fs_manifest_path.write_text(json.dumps(fs_manifest), encoding="utf-8")
    fs_sha = hashlib.sha256(fs_manifest_path.read_bytes()).hexdigest()

    fs_stream = project_data04_stream(
        fs_root,
        symbol="ETHUSDT",
        frame="5m",
        start_ms=last_valid_open - M5,
        end_ms=DEV_CUTOFF_MS,
        columns=("atr_pct_14", "oi_age_ms"),
        expected_store_manifest_sha256=fs_sha,
    )
    assert len(fs_stream.data) == 2
    assert fs_stream.provenance.source_backend == "data04_v2_feature_store"
    recs = fs_stream.to_records()
    assert len(recs) == 2
    assert recs[0].value["atr_pct_14"] == 0.005
