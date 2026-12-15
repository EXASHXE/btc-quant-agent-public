"""Offline synthetic tests for s2_mech_pricing (exact shared-48H parity & L3 accounts)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest
from quant_research._common import D
from quant_research.r22 import s2_h12_perf as perf
from quant_research.r22.market import project_memory_stream
from quant_research.r22.replay_adapter import (
    ADVERSE_PROXY_COST,
    BASE_PROXY_COST,
    build_bar_replay_bundle,
)
from quant_research.r22.s2_mech_contracts import (
    DEV_START_MS,
    HORIZONS_HOURS,
    MS_4H,
    MS_5M,
    MechClockRow,
    make_mech_path,
)
from quant_research.r22.s2_mech_pricing import (
    load_outcome_cache,
    prepare_tape_bar_summary,
    price_shared_48h_batch,
    price_shared_48h_one,
    price_single_horizon_via_lifecycle,
    run_single_slot_account,
    save_outcome_cache,
    verify_shared_path_equivalence,
)


def _build_synthetic_bundle(
    asset: str,
    n_5m_bars: int,
    *,
    start_ms: int = DEV_START_MS,
    base_price: float = 2000.0,
    price_path: dict[int, tuple[float, float, float, float]] | None = None,
    zero_vol_bars: set[int] | None = None,
    tiny_vol_bars: set[int] | None = None,
    drop_mark_bars: set[int] | None = None,
    funding_offsets_ms: list[tuple[int, float]] | None = None,
    decimals: int = 2,
):
    path = make_mech_path(asset, cost=BASE_PROXY_COST)
    end_ms = start_ms + (n_5m_bars + 2) * MS_5M
    perp_rows = []
    mark_rows = []
    spot_rows = []
    px = base_price
    override = price_path or {}
    zero_v = zero_vol_bars or set()
    tiny_v = tiny_vol_bars or set()
    drop_m = drop_mark_bars or set()

    for i in range(n_5m_bars):
        om = start_ms + i * MS_5M
        cm = om + MS_5M
        if i in override:
            op, hi, lo, cl = override[i]
        else:
            step = 0.4 if (i % 7 < 4) else -0.3
            op = round(px, decimals)
            cl = round(op + step, decimals)
            hi = round(max(op, cl) + 0.5, decimals)
            lo = round(min(op, cl) - 0.5, decimals)
        px = cl

        vol = 0.0 if i in zero_v else (0.05 if i in tiny_v else 5000.0)
        qvol = vol * cl
        perp_rows.append(
            {
                "open_ms": om,
                "close_ms": cm,
                "available_ms": cm,
                "open": op,
                "high": hi,
                "low": lo,
                "close": cl,
                "volume": vol,
                "quote_volume": qvol,
            }
        )
        if i not in drop_m:
            mark_rows.append(
                {
                    "open_ms": om,
                    "close_ms": cm,
                    "available_ms": cm,
                    "open": op + 0.01,
                    "high": hi + 0.01,
                    "low": lo - 0.01,
                    "close": cl + 0.005,
                }
            )
        spot_rows.append(
            {
                "open_ms": om,
                "close_ms": cm,
                "available_ms": cm,
                "open": op,
                "high": hi,
                "low": lo,
                "close": cl,
                "volume": vol,
                "quote_volume": qvol,
            }
        )

    perp_s = project_memory_stream(
        pd.DataFrame(perp_rows),
        instrument=asset,
        dataset="klines",
        frame="5m",
        market_type="perp",
        start_ms=start_ms,
        end_ms=end_ms,
    )
    mark_s = project_memory_stream(
        pd.DataFrame(mark_rows),
        instrument=asset,
        dataset="mark_klines",
        frame="5m",
        market_type="perp",
        start_ms=start_ms,
        end_ms=end_ms,
    )
    spot_s = project_memory_stream(
        pd.DataFrame(spot_rows),
        instrument=asset,
        dataset="klines",
        frame="5m",
        market_type="spot",
        start_ms=start_ms,
        end_ms=end_ms,
    )
    fund_s = None
    if funding_offsets_ms:
        f_rows = [
            {
                "funding_time_ms": start_ms + off,
                "available_ms": start_ms + off,
                "funding_rate": rate,
                "interval_hours": 8,
            }
            for off, rate in funding_offsets_ms
        ]
        fund_s = project_memory_stream(
            pd.DataFrame(f_rows),
            instrument=asset,
            dataset="funding",
            frame="settlement",
            market_type="perp",
            start_ms=start_ms,
            end_ms=end_ms,
        )

    bundle = build_bar_replay_bundle(
        perp_stream=perp_s,
        mark_stream=mark_s,
        spot_stream=spot_s,
        funding_stream=fund_s,
        eval_start_ms=start_ms + MS_4H,
        eval_end_ms=end_ms,
        terms=path.terms,
        term_basis="PROXY_ASSUMPTION",
        bar_execution_mode=path.config.mode,
        capacity_budget_mode="SHARED_CONSERVATIVE_BAR_BUDGET",
        intrabar_probe_order=path.probes,
        open_exec_offset_ms=path.terms.activation_ms,
        observation_lag_ms=path.config.lag_ms,
    )
    return bundle


@pytest.mark.parametrize("asset,base_px,decs", [("ETHUSDT", 2000.0, 2), ("SOLUSDT", 150.0, 3)])
def test_shared_48h_exact_parity_across_all_edge_cases(asset: str, base_px: float, decs: int):
    """Shared-48H pricer MUST match direct lifecycle.replay bit-for-bit on every scenario."""
    # Construct 900 5m bars (~75h) with rich events:
    # - Bar 48 (4H close): decision 1 (clean hold all the way to 48H + on-grid & off-grid funding)
    # - Bar 96 (8H close): decision 2 (LONG hits protective stop between 4H and 12H at bar 180!)
    # - Bar 144 (12H close): decision 3 (entry bar 145 has tiny volume -> PARTIAL fill + cancel!)
    # - Bar 192 (16H close): decision 4 (entry bar 193 has zero prior volume -> NONFILL!)
    # - Bar 240 (20H close): decision 5 (mark gap at bar 320 -> 4H clean, 12H/24H/48H SOURCE_GAP!)
    # - Bar 624 (52H close): decision 6 (near tape end -> 4H/12H clean, 24H/48H UNRESOLVED_TERMINAL!)
    overrides: dict[int, tuple[float, float, float, float]] = {}
    # Crash sharply at bar 180 to stop out a LONG entered at bar 96 (stop ~base_px - 30)
    overrides[180] = (base_px, base_px + 1.0, base_px - 50.0, base_px - 40.0)
    overrides[181] = (base_px - 40.0, base_px + 2.0, base_px - 42.0, base_px)

    # Funding: on-grid close at bar 96, off-grid late-ms (+15ms) inside bar 120, on-grid at bar 288
    funding_offsets = [
        (96 * MS_5M, 0.0002),
        (120 * MS_5M + 15, -0.0003),
        (288 * MS_5M, 0.0005),
        (480 * MS_5M + 20, 0.0004),
    ]

    bundle = _build_synthetic_bundle(
        asset,
        n_5m_bars=900,
        base_price=base_px,
        price_path=overrides,
        # Note P1-03 causal budget: bar k uses bar k-1 volume!
        tiny_vol_bars={144},  # affects bar 145 open
        zero_vol_bars={192, 193},  # affects bar 193 & 194
        drop_mark_bars={320},
        funding_offsets_ms=funding_offsets,
        decimals=decs,
    )
    path_base = make_mech_path(asset, cost=BASE_PROXY_COST)
    path_adv = make_mech_path(asset, cost=ADVERSE_PROXY_COST)
    index = perf.prepare_tape_index(bundle, terms=path_base.terms)
    summary = prepare_tape_bar_summary(index)

    test_bars = [48, 96, 144, 192, 240, 624]
    atr_val = D("20.00") if asset == "ETHUSDT" else D("2.50")

    for path in (path_base, path_adv):
        for b_idx in test_bars:
            dec_ms = DEV_START_MS + b_idx * MS_5M
            # Skip if this bar close was dropped
            for side in (1, -1):
                raw_stop = D(str(base_px)) - Decimal(side) * D("1.5") * atr_val
                shared = price_shared_48h_one(summary, dec_ms, side, raw_stop, path)
                for h in HORIZONS_HOURS:
                    direct = price_single_horizon_via_lifecycle(
                        index, dec_ms, side, raw_stop, h, path
                    )
                    assert shared[h] == direct, (
                        f"Mismatch for {asset} {path.cost.name} bar={b_idx} side={side} h={h}H:\n"
                        f"shared={shared[h]}\ndirect={direct}"
                    )

    # Confirm specific expected statuses on ETHUSDT BASE_PROXY
    if asset == "ETHUSDT":
        # Bar 240 LONG: 4H exits cleanly before mark gap at bar 320 (240+48=288 < 320),
        # while 12H (240+144=384 > 320) is SOURCE_GAP!
        o_gap = price_shared_48h_one(
            summary, DEV_START_MS + 240 * MS_5M, 1, D("1970.00"), path_base
        )
        assert o_gap[4].unsupported_reason is None
        assert o_gap[12].unsupported_reason == "SOURCE_GAP"
        assert o_gap[48].unsupported_reason == "SOURCE_GAP"

        # Bar 624 LONG: 4H/12H resolve before bar 900, 48H (624+576=1200 > 900) is UNRESOLVED_TERMINAL!
        o_term = price_shared_48h_one(
            summary, DEV_START_MS + 624 * MS_5M, 1, D("1970.00"), path_base
        )
        assert o_term[4].unsupported_reason is None
        assert o_term[12].unsupported_reason is None
        assert o_term[48].unsupported_reason == "UNRESOLVED_TERMINAL"


def test_single_slot_account_displacement_reconciliation_and_cache(tmp_path: Path):
    """Single-slot L3 account displaces overlapping signals, reconciles cash, and reprices adverse."""
    bundle = _build_synthetic_bundle(
        "BTCUSDT",
        n_5m_bars=400,
        base_price=40000.0,
        funding_offsets_ms=[(96 * MS_5M, 0.0001), (192 * MS_5M, 0.0001), (288 * MS_5M, 0.0001)],
        decimals=2,
    )
    path_base = make_mech_path("BTCUSDT", cost=BASE_PROXY_COST)
    path_adv = make_mech_path("BTCUSDT", cost=ADVERSE_PROXY_COST)
    index = perf.prepare_tape_index(bundle, terms=path_base.terms)
    summary = prepare_tape_bar_summary(index)

    rows = [
        MechClockRow(
            asset="BTCUSDT",
            decision_ms=DEV_START_MS + k * MS_4H,
            year=2021,
            perp_close=D("40000.00"),
            atr_4h=D("400.00"),
            feature_available_ms=DEV_START_MS + k * MS_4H,
            features={},
            missing_flags={},
        )
        for k in range(1, 7)  # 4H, 8H, 12H, 16H, 20H, 24H
    ]

    # Equivalence verifier + batch pricing + outcome cache roundtrip
    eq = verify_shared_path_equivalence(summary, rows, path_base, sample_count=6)
    assert eq["passed"] and eq["mismatches"] == 0

    outcomes = price_shared_48h_batch(summary, rows, path_base, workers=1)
    assert len(outcomes) == len(rows) * 2 * len(HORIZONS_HOURS)
    out_cache = tmp_path / "outcomes_BTCUSDT_BASE_PROXY_48h.json.gz"
    save_outcome_cache(out_cache, outcomes, {"asset": "BTCUSDT"})
    loaded_out, _ = load_outcome_cache(out_cache)
    assert loaded_out == outcomes

    # Signal LONG on 4H clocks with 12H horizon (including an idle gap!) -> verify exact parity
    # between flat-skipping single-slot account and full-tape single-slot account!
    actions = {rows[0].decision_ms: 1, rows[1].decision_ms: 1, rows[5].decision_ms: -1}
    acc_base = run_single_slot_account(
        index,
        rows,
        actions,
        horizon_hours=12,
        path=path_base,
        name="BTC_TEST_BASE",
        eval_start_ms=rows[0].decision_ms,
        allow_flat_skip=True,
    )
    acc_base_full = run_single_slot_account(
        index,
        rows,
        actions,
        horizon_hours=12,
        path=path_base,
        name="BTC_TEST_BASE",
        eval_start_ms=rows[0].decision_ms,
        allow_flat_skip=False,
    )
    assert acc_base == acc_base_full, f"Flat-skip mismatch:\n{acc_base}\nvs\n{acc_base_full}"
    acc_adv = run_single_slot_account(
        index,
        rows,
        actions,
        horizon_hours=12,
        path=path_adv,
        name="BTC_TEST_ADV",
        eval_start_ms=rows[0].decision_ms,
        allow_flat_skip=True,
    )
    assert acc_base["strict_unsupported"] is None
    assert acc_base["activity"]["intended_signals"] == 3
    assert acc_base["activity"]["displaced_signals"] >= 1
    assert acc_base["activity"]["filled_trades"] >= 2
    # Exact adverse drag: higher spread/slippage strictly reduces net return on identical fills
    assert acc_adv["net_return"] < acc_base["net_return"]


def test_shared_48h_multi_bar_mark_gap_past_horizon_bound_parity():
    """Multi-bar mark gap pushing held==48 past 4H bound_ms must match direct lifecycle.replay."""
    # Drop 5 consecutive mark bars inside the 4H window after bar 48 so 48 priced bars exceed bound_4h
    bundle = _build_synthetic_bundle(
        "SOLUSDT",
        n_5m_bars=700,
        base_price=150.0,
        drop_mark_bars={60, 61, 62, 63, 64},
        decimals=3,
    )
    path = make_mech_path("SOLUSDT", cost=BASE_PROXY_COST)
    index = perf.prepare_tape_index(bundle, terms=path.terms)
    summary = prepare_tape_bar_summary(index)

    dec_ms = DEV_START_MS + 48 * MS_5M
    raw_stop = D("145.000")
    shared = price_shared_48h_one(summary, dec_ms, 1, raw_stop, path)
    for h in HORIZONS_HOURS:
        direct = price_single_horizon_via_lifecycle(index, dec_ms, 1, raw_stop, h, path)
        assert shared[h] == direct
        assert shared[h].unsupported_reason == "UNRESOLVED_TERMINAL" or (
            h > 4 and shared[h].unsupported_reason == "SOURCE_GAP"
        )
