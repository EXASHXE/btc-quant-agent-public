"""Dedicated synthetic fixture and bounded local DEV tests for R22 S2-C event data pilot.

Covers:
  - Header / no-header detection (7-col perp & 8-col spot) and ms / us precision retention
  - Cutoff-before-read and pre-DEV / holdout path rejection prior to opening any file
  - Output isolation guards (never writes into source dir or git checkout)
  - Duplicate (exact vs conflicting, adjacent & cross-chunk), out-of-order ID/timestamp,
    missing agg_trade_id / trade_id gap, silence gap, and cross-file boundary diagnostics
  - 1s summary derivation (half-open UTC buckets, active-seconds-only grid, aggressor side
    semantics, chunk-split equivalence, non-outcome column guard)
  - 1s -> 1m/5m rollup, bar reconciliation, selective read row-group pruning, and funding
    window ordering diagnostics
  - Bounded local DEV verification (auto-skipped if local archives or DATA-03 manifest absent)
"""

from __future__ import annotations

import hashlib
import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from quant_research._common import ResearchError
from quant_research.r22.market import DEV_CUTOFF_MS
from quant_research.r22.s2_event_aggregate import (
    aggregate_events_to_1s,
    analyze_funding_window_ordering,
    merge_1s_partials,
    read_pilot_1s,
    read_pilot_events,
    reconcile_1s_against_data03_klines,
    reconcile_bars,
    rollup_1s_to_bars,
    validate_non_outcome_columns,
)
from quant_research.r22.s2_event_normalize import (
    AVAILABILITY_BASIS_ARCHIVE_EVENT,
    NormalizationConfig,
    detect_timestamp_units_int64,
    normalize_aggtrades_archives,
    validate_event_archive_path,
)
from quant_research.records import LookaheadError

DATA03_MANIFEST = Path("/root/workspace/quant/data/active/hybrid_ml/v1/manifests/inventory_v1.json")
DATA03_SHA256 = "904f968d90e9ab4fa2a836cc2d504c5e55bda5e4c1032d155dd52ffd6afcb4fe"
SAMPLE_PERP_20240101 = Path(
    "/root/workspace/quant/data/active/Quant-agent-data/research/"
    "v0.3.18_official_samples/perp_aggTrades/BTCUSDT-aggTrades-2024-01-01.zip"
)
SAMPLE_SPOT_20240101 = Path(
    "/root/workspace/quant/data/active/Quant-agent-data/research/"
    "v0.3.18_official_samples/spot_aggTrades/BTCUSDT-aggTrades-2024-01-01.zip"
)
RAW_SPOT_202501 = Path(
    "/root/workspace/quant/data/active/Quant-agent-data/research/"
    "v0.3.19_official_derivatives/raw/spot_aggTrades/BTCUSDT-aggTrades-2025-01.zip"
)

requires_local_dev_samples = pytest.mark.skipif(
    not (
        DATA03_MANIFEST.is_file()
        and SAMPLE_PERP_20240101.is_file()
        and SAMPLE_SPOT_20240101.is_file()
        and RAW_SPOT_202501.is_file()
    ),
    reason="Local DEV BTC aggTrades samples or DATA-03 manifest not available",
)


def _utc_ms(y: int, m: int, d: int, hh: int = 0, mm: int = 0, ss: int = 0) -> int:
    return int(datetime(y, m, d, hh, mm, ss, tzinfo=UTC).timestamp() * 1000)


def _write_zip_csv(zip_path: Path, member_name: str, text: str, *, checksum: bool = False) -> Path:
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(member_name, text.encode("utf-8"))
    if checksum:
        digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
        Path(f"{zip_path}.CHECKSUM").write_text(f"{digest}  {zip_path.name}\n", encoding="utf-8")
    return zip_path


def test_cutoff_before_read_and_isolated_output_guards(tmp_path: Path) -> None:
    # 1. Post-cutoff archive filename MUST be rejected BEFORE opening even if file does not exist.
    with pytest.raises(LookaheadError, match="cutoff"):
        validate_event_archive_path(tmp_path / "BTCUSDT-aggTrades-2026-05.zip")

    with pytest.raises(LookaheadError, match="cutoff"):
        normalize_aggtrades_archives(
            [tmp_path / "BTCUSDT-aggTrades-2026-05.zip"],
            symbol="BTCUSDT",
            market_type="perp",
            output_root=tmp_path / "out",
        )

    # 2. Pre-DEV archive filename (e.g., 2021-06) MUST be rejected BEFORE opening.
    with pytest.raises(ResearchError, match="DEV start"):
        validate_event_archive_path(tmp_path / "BTCUSDT-aggTrades-2021-06.zip")

    # 3. Holdout / L3 path tokens MUST be rejected BEFORE opening.
    with pytest.raises(LookaheadError, match="Sealed/holdout"):
        validate_event_archive_path(tmp_path / "final_holdout" / "BTCUSDT-aggTrades-2024-01.zip")

    # 4. Requested window crossing cutoff MUST be rejected BEFORE opening.
    valid_zip = _write_zip_csv(
        tmp_path / "src" / "BTCUSDT-aggTrades-2024-01-01.zip",
        "BTCUSDT-aggTrades-2024-01-01.csv",
        "agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
        f"1,42000.0,0.1,1,1,{_utc_ms(2024, 1, 1, 0, 0, 1)},false\n",
    )
    with pytest.raises(LookaheadError, match="cutoff"):
        normalize_aggtrades_archives(
            [valid_zip],
            symbol="BTCUSDT",
            market_type="perp",
            output_root=tmp_path / "out",
            config=NormalizationConfig(start_ms=_utc_ms(2024, 1, 1), end_ms=DEV_CUTOFF_MS + 1000),
        )

    # 5. Output root overlapping source directory MUST be rejected.
    with pytest.raises(ResearchError, match="overlaps source"):
        normalize_aggtrades_archives(
            [valid_zip],
            symbol="BTCUSDT",
            market_type="perp",
            output_root=valid_zip.parent / "nested_out",
        )

    # 6. Row-level cutoff enforcement: stray row at >= DEV_CUTOFF_MS raises in strict mode.
    stray_zip = _write_zip_csv(
        tmp_path / "src2" / "BTCUSDT-aggTrades-2026-04.zip",
        "BTCUSDT-aggTrades-2026-04.csv",
        "agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
        f"1,60000.0,0.1,1,1,{DEV_CUTOFF_MS - 1000},false\n"
        f"2,60001.0,0.2,2,2,{DEV_CUTOFF_MS},true\n",
    )
    with pytest.raises(LookaheadError, match="cutoff"):
        normalize_aggtrades_archives(
            [stray_zip],
            symbol="BTCUSDT",
            market_type="perp",
            output_root=tmp_path / "out_strict",
        )

    # With on_cutoff_row='drop', the cutoff row is excluded and counted explicitly.
    manifest = normalize_aggtrades_archives(
        [stray_zip],
        symbol="BTCUSDT",
        market_type="perp",
        output_root=tmp_path / "out_drop",
        config=NormalizationConfig(on_cutoff_row="drop"),
    )
    assert manifest.diagnostics.rows_excluded_cutoff == 1
    assert manifest.diagnostics.rows_emitted_total == 1
    ev_df, _ = read_pilot_events(
        tmp_path / "out_drop",
        symbol="BTCUSDT",
        market_type="perp",
        start_ms=_utc_ms(2026, 4, 30),
        end_ms=DEV_CUTOFF_MS,
    )
    assert len(ev_df) == 1
    assert int(ev_df["event_time_ms"].max()) < DEV_CUTOFF_MS


def test_units_header_noheader_and_microsecond_precision_retained(tmp_path: Path) -> None:
    # Check pure int64 microsecond precision (16 digits exceeds float64 exact precision > 9e15).
    ts_us_1 = _utc_ms(2025, 1, 1, 0, 0, 0) * 1000 + 10_866  # 1735689600010866
    ts_us_2 = _utc_ms(2025, 1, 1, 0, 0, 0) * 1000 + 10_867  # +1 microsecond!
    ev_us, ev_ms, units, seen, mixed = detect_timestamp_units_int64(
        np.array([ts_us_1, ts_us_2], dtype="int64")
    )
    assert seen == ("us",)
    assert not mixed
    assert int(ev_us[1] - ev_us[0]) == 1  # Full microsecond precision retained!
    assert int(ev_ms[0]) == int(ev_ms[1]) == _utc_ms(2025, 1, 1, 0, 0, 0) + 10
    assert list(units) == ["us", "us"]

    # Mixed units inside same chunk fail closed by default.
    with pytest.raises(ResearchError, match="Mixed timestamp units"):
        detect_timestamp_units_int64(
            np.array([_utc_ms(2024, 12, 31, 23, 59, 59), ts_us_1], dtype="int64"),
            allow_mixed_units=False,
        )

    # Opt-in row-wise mixed-unit normalization preserves exact per-row units.
    m_us, _m_ms, m_u, m_seen, m_flag = detect_timestamp_units_int64(
        np.array([_utc_ms(2024, 12, 31, 23, 59, 59), ts_us_1], dtype="int64"),
        allow_mixed_units=True,
    )
    assert m_flag is True
    assert set(m_seen) == {"ms", "us"}
    assert list(m_u) == ["ms", "us"]
    assert int(m_us[0]) == _utc_ms(2024, 12, 31, 23, 59, 59) * 1000
    assert int(m_us[1]) == ts_us_1

    # Cross-file transition: 2024-12-31 (header, 8-col spot, ms) -> 2025-01-01 (no header, 8-col spot, us).
    t_dec = _utc_ms(2024, 12, 31, 23, 59, 59) + 995
    f1 = _write_zip_csv(
        tmp_path / "src" / "BTCUSDT-aggTrades-2024-12-31.zip",
        "BTCUSDT-aggTrades-2024-12-31.csv",
        "\ufeffagg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker,is_best_match\n"
        f"100,93500.5,0.2,500,501,{t_dec},false,true\n",
        checksum=True,
    )
    f2 = _write_zip_csv(
        tmp_path / "src" / "BTCUSDT-aggTrades-2025-01-01.zip",
        "BTCUSDT-aggTrades-2025-01-01.csv",
        f"101,93501.0,0.3,502,504,{ts_us_1},True,True\n"
        f"102,93501.5,0.4,505,505,{ts_us_2},False,True\n",
        checksum=True,
    )

    out_root = tmp_path / "pilot_out"
    manifest = normalize_aggtrades_archives(
        [f1, f2],
        symbol="BTCUSDT",
        market_type="spot",
        output_root=out_root,
    )
    assert manifest.availability_basis == AVAILABILITY_BASIS_ARCHIVE_EVENT
    assert manifest.semantics["exchange_availability_verified"] is False
    assert manifest.semantics["book_or_queue_reconstructible"] is False
    assert len(manifest.sources) == 2
    assert manifest.sources[0].has_header is True
    assert manifest.sources[0].detected_time_units == ("ms",)
    assert manifest.sources[0].checksum_file_matches is True
    assert manifest.sources[1].has_header is False
    assert manifest.sources[1].detected_time_units == ("us",)
    assert manifest.sources[1].checksum_file_matches is True

    # Cross-file boundary recorded exact ms->us and header->no-header transition.
    assert len(manifest.cross_file_boundaries) == 1
    b = manifest.cross_file_boundaries[0]
    assert b.agg_id_delta == 1
    assert b.trade_id_delta == 1
    assert b.unit_transition == "ms->us"
    assert b.header_transition == "True->False"
    assert b.time_delta_us == ts_us_1 - (t_dec * 1000)
    assert manifest.diagnostics.cross_file_unit_transition_count == 1
    assert len(manifest.partitions) == 2

    ev_df, _ = read_pilot_events(
        out_root,
        symbol="BTCUSDT",
        market_type="spot",
        start_ms=_utc_ms(2024, 12, 31),
        end_ms=_utc_ms(2025, 1, 2),
    )
    assert len(ev_df) == 3
    assert list(ev_df["raw_time_unit"]) == ["ms", "us", "us"]
    assert list(ev_df["event_time_us"]) == [t_dec * 1000, ts_us_1, ts_us_2]
    assert list(ev_df["aggressor_side"]) == [1, -1, 1]
    assert list(ev_df["is_best_match"]) == [True, True, True]


def test_duplicate_gap_out_of_order_and_silence_diagnostics(tmp_path: Path) -> None:
    t0 = _utc_ms(2024, 1, 1, 0, 0, 0)
    # Contains:
    #  - exact adjacent duplicate (agg_id=10)
    #  - missing agg_id span (10 -> 13 misses 11, 12) + individual trade_id gap (201 -> 205 misses 202..204)
    #  - timestamp regression (t0+500 -> t0+498, -2ms = -2000us) while agg_id increases (13 -> 14)
    #  - silence gap (+90s = 90_000ms >= 60_000ms threshold)
    #  - same-timestamp consecutive events (15 & 16 at t0+90_500)
    csv_text = (
        "agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
        f"10,42000.0,1.0,200,201,{t0 + 100},false\n"
        f"10,42000.0,1.0,200,201,{t0 + 100},false\n"
        f"13,42001.0,2.0,205,206,{t0 + 500},true\n"
        f"14,42002.0,0.5,207,207,{t0 + 498},false\n"
        f"15,42005.0,1.5,208,210,{t0 + 90_500},true\n"
        f"16,42005.0,0.5,211,211,{t0 + 90_500},false\n"
    )
    src = _write_zip_csv(
        tmp_path / "src" / "BTCUSDT-aggTrades-2024-01-01.zip",
        "BTCUSDT-aggTrades-2024-01-01.csv",
        csv_text,
    )
    out_root = tmp_path / "out_dedup"
    manifest = normalize_aggtrades_archives(
        [src],
        symbol="BTCUSDT",
        market_type="perp",
        output_root=out_root,
        config=NormalizationConfig(
            on_duplicate="drop_exact_raise_conflict",
            silence_gap_threshold_ms=60_000,
        ),
    )
    d = manifest.diagnostics
    assert d.rows_read_total == 6
    assert d.rows_emitted_total == 5
    assert d.exact_duplicate_agg_id_count == 1
    assert d.rows_dropped_exact_duplicate == 1
    assert d.conflicting_duplicate_agg_id_count == 0
    assert d.missing_agg_id_span_count == 1
    assert d.missing_agg_id_total == 2
    assert d.trade_id_gap_span_count == 1
    assert d.trade_id_gap_total == 3
    assert d.out_of_order_timestamp_count == 1
    assert d.max_timestamp_regression_us == 2_000
    assert d.same_timestamp_event_count == 2  # duplicate row 10 + equal ts at 15/16
    assert d.silence_gap_count == 1
    assert d.max_inter_event_gap_us == 90_002_000

    # Verify exact duplicate was NOT double-counted in 1s volume!
    s1_df, _ = read_pilot_1s(
        out_root,
        symbol="BTCUSDT",
        market_type="perp",
        start_ms=_utc_ms(2024, 1, 1),
        end_ms=_utc_ms(2024, 1, 2),
    )
    assert np.isclose(s1_df["volume"].sum(), 5.5)
    assert int(s1_df["agg_event_count"].sum()) == 5

    # Conflicting duplicate (same agg_id with different quantity) MUST raise!
    bad_csv = (
        "agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
        f"10,42000.0,1.0,200,201,{t0 + 100},false\n"
        f"10,42000.0,9.9,200,201,{t0 + 100},false\n"
    )
    bad_src = _write_zip_csv(
        tmp_path / "src_bad" / "BTCUSDT-aggTrades-2024-01-01.zip",
        "BTCUSDT-aggTrades-2024-01-01.csv",
        bad_csv,
    )
    with pytest.raises(ResearchError, match="Conflicting duplicate"):
        normalize_aggtrades_archives(
            [bad_src],
            symbol="BTCUSDT",
            market_type="perp",
            output_root=tmp_path / "out_bad",
            config=NormalizationConfig(on_duplicate="drop_exact_raise_conflict"),
        )

    # Out-of-order agg_id with non-adjacent exact duplicate is detected and deduped.
    ooo_csv = (
        "agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
        f"20,42000.0,1.0,300,300,{t0 + 100},false\n"
        f"21,42001.0,1.0,301,301,{t0 + 200},true\n"
        f"20,42000.0,1.0,300,300,{t0 + 100},false\n"
    )
    ooo_src = _write_zip_csv(
        tmp_path / "src_ooo" / "BTCUSDT-aggTrades-2024-01-01.zip",
        "BTCUSDT-aggTrades-2024-01-01.csv",
        ooo_csv,
    )
    ooo_manifest = normalize_aggtrades_archives(
        [ooo_src],
        symbol="BTCUSDT",
        market_type="perp",
        output_root=tmp_path / "out_ooo",
        config=NormalizationConfig(on_duplicate="drop_exact_raise_conflict"),
    )
    assert ooo_manifest.diagnostics.out_of_order_agg_id_count == 1
    assert ooo_manifest.diagnostics.exact_duplicate_agg_id_count == 1
    assert ooo_manifest.diagnostics.rows_emitted_total == 2


def test_1s_aggregation_chunk_equivalence_reconciliation_and_selective_read(tmp_path: Path) -> None:
    # Non-outcome guard must reject strategy return/label/pnl columns.
    for bad_col in ("forward_return_5m", "target_label", "net_r", "pnl_usd", "signal_score"):
        with pytest.raises(ResearchError, match="Forbidden outcome"):
            validate_non_outcome_columns([bad_col])

    # Build events spanning 2 minutes with a 1s bucket split across partial chunks.
    t0 = _utc_ms(2024, 1, 1, 0, 0, 0)
    rows = [
        # Minute 0, second 0 (3 events, split across chunk boundary after 1st event)
        (1, 100.0, 2.0, 1, 2, t0 + 10, False),  # taker buy: vol=2, quote=200, trades=2
        (2, 102.0, 1.0, 3, 5, t0 + 10, True),  # taker sell: vol=1, quote=102, trades=3 (same ms!)
        (3, 101.0, 3.0, 6, 6, t0 + 999, False),  # taker buy: vol=3, quote=303, trades=1
        # Minute 0, second 2 (silent second 1 omitted!)
        (4, 99.0, 4.0, 7, 10, t0 + 2500, True),  # taker sell: vol=4, quote=396, trades=4
        # Minute 1, second 60
        (5, 105.0, 5.0, 11, 12, t0 + 60_200, False),  # taker buy: vol=5, quote=525, trades=2
    ]
    ev_df = pd.DataFrame(
        {
            "agg_trade_id": [r[0] for r in rows],
            "price": [r[1] for r in rows],
            "quantity": [r[2] for r in rows],
            "first_trade_id": [r[3] for r in rows],
            "last_trade_id": [r[4] for r in rows],
            "event_time_us": [r[5] * 1000 for r in rows],
            "event_time_ms": [r[5] for r in rows],
            "is_buyer_maker": [r[6] for r in rows],
        }
    )

    # Compare whole-frame 1s aggregation vs chunk-split partial merge.
    whole_1s = aggregate_events_to_1s(ev_df)
    part_a = aggregate_events_to_1s(ev_df.iloc[:1], seq_offset=0, include_seq=True)
    part_b = aggregate_events_to_1s(ev_df.iloc[1:], seq_offset=1, include_seq=True)
    merged_1s = merge_1s_partials([part_a, part_b])
    pd.testing.assert_frame_equal(whole_1s, merged_1s)

    # Check exact active-seconds-only grid & side semantics.
    assert list(whole_1s["bucket_open_ms"]) == [t0, t0 + 2000, t0 + 60_000]
    sec0 = whole_1s.iloc[0]
    assert sec0["open"] == 100.0
    assert sec0["high"] == 102.0
    assert sec0["low"] == 100.0
    assert sec0["close"] == 101.0
    assert sec0["agg_event_count"] == 3
    assert sec0["trade_count"] == 6
    assert sec0["taker_buy_agg_count"] == 2
    assert sec0["taker_sell_agg_count"] == 1
    assert sec0["taker_buy_trade_count"] == 3
    assert sec0["taker_sell_trade_count"] == 3
    assert np.isclose(sec0["taker_buy_volume"], 5.0)
    assert np.isclose(sec0["taker_sell_volume"], 1.0)
    assert np.isclose(sec0["signed_volume"], 4.0)
    assert np.isclose(sec0["quote_volume"], 605.0)
    assert np.isclose(sec0["vwap"], 605.0 / 6.0)
    assert np.isclose(sec0["max_single_agg_qty"], 3.0)
    assert np.isclose(sec0["max_single_agg_quote"], 303.0)

    # Roll up to 1m bars and reconcile against exact reference klines.
    bars_1m = rollup_1s_to_bars(whole_1s, frame="1m")
    assert len(bars_1m) == 2
    rec = reconcile_bars(
        bars_1m,
        bars_1m.copy(),
        symbol="BTCUSDT",
        market_type="perp",
        frame="1m",
        start_ms=t0,
        end_ms=t0 + 120_000,
    )
    assert rec.matched_bar_count == 2
    assert rec.total_volume_rel_diff == 0.0
    assert rec.total_trade_count_diff == 0
    assert rec.max_ohlc_abs_diff == 0.0
    assert rec.exact_trade_count_bar_match_pct == 100.0

    # End-to-end streaming normalization with tiny row_group_size=2 to test row-group pruning!
    csv_lines = [
        "agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker"
    ]
    for r in rows:
        csv_lines.append(f"{r[0]},{r[1]},{r[2]},{r[3]},{r[4]},{r[5]},{str(r[6]).lower()}")
    src = _write_zip_csv(
        tmp_path / "src" / "BTCUSDT-aggTrades-2024-01-01.zip",
        "BTCUSDT-aggTrades-2024-01-01.csv",
        "\n".join(csv_lines) + "\n",
    )
    out_root = tmp_path / "pilot_rg"
    manifest = normalize_aggtrades_archives(
        [src],
        symbol="BTCUSDT",
        market_type="perp",
        output_root=out_root,
        config=NormalizationConfig(row_group_size=2),
    )
    assert (out_root / "manifest.json").is_file()
    loaded = json.loads((out_root / "manifest.json").read_text(encoding="utf-8"))
    assert loaded["resources"]["temp_disk_bytes"] == 0
    assert len(manifest.partitions) == 1

    # Query ONLY minute 1 -> row-group pruning skips minute 0 row groups!
    sub_ev, tel = read_pilot_events(
        out_root,
        symbol="BTCUSDT",
        market_type="perp",
        start_ms=t0 + 60_000,
        end_ms=t0 + 120_000,
        columns=("agg_trade_id", "event_time_ms", "price", "aggressor_side"),
    )
    assert len(sub_ev) == 1
    assert int(sub_ev["agg_trade_id"].iloc[0]) == 5
    assert tel.row_groups_total == 3
    assert tel.row_groups_read == 1

    # Funding window ordering diagnostic: off-grid funding at t0 + 10ms has 2 exact-ms events & 2 strictly after.
    ord_diag = analyze_funding_window_ordering(
        out_root,
        symbol="BTCUSDT",
        market_type="perp",
        funding_times_ms=[t0 + 10],
    )
    assert ord_diag["off_grid_settlements"] == 1
    assert ord_diag["total_exact_same_ms_events"] == 2
    assert ord_diag["settlements_with_events_strictly_after"] == 1


def test_midnight_jitter_checksum_mismatch_and_git_output_guard(tmp_path: Path) -> None:
    # 1. Midnight timestamp jitter routes cleanly across UTC days without losing rows.
    t_mid = _utc_ms(2024, 1, 2, 0, 0, 0)
    csv_text = (
        "agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
        f"1,42000.0,1.0,1,1,{t_mid - 1},false\n"
        f"2,42001.0,2.0,2,2,{t_mid + 1},true\n"
        f"3,42000.5,0.5,3,3,{t_mid - 2},false\n"
        f"4,42002.0,1.5,4,4,{t_mid + 5},false\n"
    )
    src = _write_zip_csv(
        tmp_path / "src" / "BTCUSDT-aggTrades-2024-01.zip",
        "BTCUSDT-aggTrades-2024-01.csv",
        csv_text,
    )
    out_root = tmp_path / "out_mid"
    manifest = normalize_aggtrades_archives(
        [src],
        symbol="BTCUSDT",
        market_type="perp",
        output_root=out_root,
    )
    assert [p.date_utc for p in manifest.partitions] == ["2024-01-01", "2024-01-02"]
    assert manifest.partitions[0].event_rows == 2
    assert manifest.partitions[1].event_rows == 2
    assert manifest.diagnostics.out_of_order_timestamp_count == 1
    assert manifest.diagnostics.max_timestamp_regression_us == 3_000

    # 2. Adjacent .CHECKSUM mismatch fails closed.
    bad_chk = _write_zip_csv(
        tmp_path / "src_chk" / "BTCUSDT-aggTrades-2024-01-01.zip",
        "BTCUSDT-aggTrades-2024-01-01.csv",
        "agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n"
        f"1,42000.0,1.0,1,1,{t_mid - 1000},false\n",
    )
    Path(f"{bad_chk}.CHECKSUM").write_text(f"{'0' * 64}  {bad_chk.name}\n", encoding="utf-8")
    with pytest.raises(ResearchError, match="SHA-256 mismatch"):
        normalize_aggtrades_archives(
            [bad_chk],
            symbol="BTCUSDT",
            market_type="perp",
            output_root=tmp_path / "out_chk",
        )

    # 3. Output inside a fake .git checkout MUST be rejected.
    fake_repo = tmp_path / "fake_repo"
    (fake_repo / ".git").mkdir(parents=True)
    with pytest.raises(ResearchError, match="Git checkout"):
        normalize_aggtrades_archives(
            [src],
            symbol="BTCUSDT",
            market_type="perp",
            output_root=fake_repo / "pilot_out",
        )


@requires_local_dev_samples
def test_bounded_local_dev_perp_and_spot_us_transition_reconcile(tmp_path: Path) -> None:
    """Bounded 1-hour non-outcome DEV check across perp ms, spot ms, and spot 2025-01 us."""
    # 1. Perp 2024-01-01 00:00..01:00 UTC (header, ms) -> reconcile against DATA-03 5m klines.
    s_24 = _utc_ms(2024, 1, 1, 0, 0)
    e_24 = _utc_ms(2024, 1, 1, 1, 0)
    out_perp = tmp_path / "dev_perp_1h"
    m_perp = normalize_aggtrades_archives(
        [SAMPLE_PERP_20240101],
        symbol="BTCUSDT",
        market_type="perp",
        output_root=out_perp,
        config=NormalizationConfig(
            start_ms=s_24,
            end_ms=e_24,
            verify_source_sha256=False,
        ),
    )
    assert m_perp.sources[0].has_header is True
    assert m_perp.sources[0].detected_time_units == ("ms",)
    assert m_perp.sources[0].early_stopped_at_end_ms is True
    assert m_perp.diagnostics.rows_emitted_total > 10_000

    p1s, _ = read_pilot_1s(
        out_perp,
        symbol="BTCUSDT",
        market_type="perp",
        start_ms=s_24,
        end_ms=e_24,
    )
    rec_perp = reconcile_1s_against_data03_klines(
        p1s,
        inventory_manifest=DATA03_MANIFEST,
        symbol="BTCUSDT",
        market_type="perp",
        frame="5m",
        start_ms=s_24,
        end_ms=e_24,
        expected_manifest_sha256=DATA03_SHA256,
    )
    assert rec_perp.matched_bar_count == 12
    # 1h perp slice includes observed 2024-01-01T00:00Z midnight boundary spillover (~1.85e-4).
    assert rec_perp.total_volume_rel_diff < 5e-4
    assert rec_perp.total_taker_buy_volume_rel_diff < 5e-4

    # 2. Spot 2025-01-01 00:00..01:00 UTC (no header, 16-digit us) -> microsecond precision + DATA-03 match.
    s_25 = _utc_ms(2025, 1, 1, 0, 0)
    e_25 = _utc_ms(2025, 1, 1, 1, 0)
    out_spot_25 = tmp_path / "dev_spot_2025_1h"
    m_spot = normalize_aggtrades_archives(
        [RAW_SPOT_202501],
        symbol="BTCUSDT",
        market_type="spot",
        output_root=out_spot_25,
        config=NormalizationConfig(
            start_ms=s_25,
            end_ms=e_25,
            verify_source_sha256=False,
        ),
    )
    assert m_spot.sources[0].has_header is False
    assert m_spot.sources[0].detected_time_units == ("us",)
    assert m_spot.sources[0].early_stopped_at_end_ms is True

    ev_spot, _ = read_pilot_events(
        out_spot_25,
        symbol="BTCUSDT",
        market_type="spot",
        start_ms=s_25,
        end_ms=e_25,
        columns=("raw_timestamp", "raw_time_unit", "event_time_us", "event_time_ms"),
    )
    assert (ev_spot["raw_time_unit"] == "us").all()
    assert (ev_spot["event_time_us"] == ev_spot["raw_timestamp"]).all()
    assert int((ev_spot["event_time_us"] % 1000 != 0).sum()) > 0  # Sub-ms precision preserved!

    s1s, _ = read_pilot_1s(
        out_spot_25,
        symbol="BTCUSDT",
        market_type="spot",
        start_ms=s_25,
        end_ms=e_25,
    )
    rec_spot = reconcile_1s_against_data03_klines(
        s1s,
        inventory_manifest=DATA03_MANIFEST,
        symbol="BTCUSDT",
        market_type="spot",
        frame="5m",
        start_ms=s_25,
        end_ms=e_25,
        expected_manifest_sha256=DATA03_SHA256,
    )
    assert rec_spot.matched_bar_count == 12
    assert rec_spot.total_volume_rel_diff < 1e-12
    assert rec_spot.total_trade_count_diff == 0
    assert rec_spot.max_ohlc_abs_diff == 0.0
