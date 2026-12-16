"""Unit and integration tests for V1.5-EXIT evaluation: 19-shift null, block SEs,
interactions, Kitagawa 2026 drawdown decomposition, X2 attribution, and V15-CONT gate.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import numpy as np
import pytest

from quant_research._common import D
from quant_research.r22.s2_v15_exec_contracts import (
    BASE_PROXY_COST,
    MS_4H,
    MS_5M,
    MS_DAY,
    OOS_START_MS,
    V15_ACTION_TO_IDX,
    X2_SPEC,
    make_v15_path,
)
from quant_research.r22.s2_v15_exec_tape import (
    build_clock_grid_4h,
    make_synthetic_tape,
    make_tape_from_dict,
)
from quant_research.r22.s2_v15_exec_x0_cache import build_x0_cache_arrays
from quant_research.r22.s2_v15_exit_eval import (
    ACTIVITY_MATCH_SHIFTS_DAYS,
    CLOCKS_PER_DAY,
    _kitagawa_decompose,
    block_stats,
    build_adaptive_outcomes,
    collect_needed_adaptive_pairs,
    evaluate_19shift_null,
    leave_best_week_out_lead,
    summarize_x2_attribution,
)


def test_block_stats_7d_and_14d_cluster_sandwich():
    """Verify exact contiguous-block cluster-sandwich SE formula and single-block None guard."""
    # Align t0 to exact 14-day UTC block boundary so 4 x 7d = 2 x 14d blocks cleanly
    t0 = (OOS_START_MS // (14 * MS_DAY)) * (14 * MS_DAY)
    # 4 weeks of 6 clocks/day = 168 clocks; constant per week = [+1, -1, +1, -1]
    times = t0 + np.arange(28 * 6, dtype=np.int64) * MS_4H
    vals = np.repeat([1.0, -1.0, 1.0, -1.0], 42)
    st = block_stats(times, vals)
    assert st["n"] == 168
    assert st["blocks_7d"] == 4
    assert st["mean"] == pytest.approx(0.0)
    # Each 7d block sum is +/-42 => sum(sq) = 4 * 42^2 => sqrt(4/3 * 4 * 42^2) / 168 = 1/sqrt(3)
    assert st["se_7d"] == pytest.approx(1.0 / np.sqrt(3.0))
    # 14d blocks have sum (+42 - 42) = 0 -> SE_14d == 0.0!
    assert st["blocks_14d"] == 2
    assert st["se_14d"] == pytest.approx(0.0)

    # Single block -> SE is None
    st1 = block_stats(times[:10], vals[:10])
    assert st1["blocks_7d"] == 1
    assert st1["se_7d"] is None


def test_19shift_null_intact_full_day_and_funding_phase_preservation():
    """19 circular shifts (4..40 UTC days) preserve exact UTC hour/funding phase and rebuild destination anchors."""
    # Build 60 full UTC days (360 4H clocks = 60 * 6, >= 40 days!) starting 2023-01-01 after 16 4H warmup
    n_days = 60
    start_ms = OOS_START_MS - 16 * MS_4H
    n_bars = (16 + n_days * 6 + 20) * 48
    raw = make_synthetic_tape(asset="ETHUSDT", n_bars=n_bars, start_ms=start_ms, base_price=1000.0, volume=1000.0)
    # Deterministic oscillating price so destination anchors vary across days
    k = np.arange(n_bars, dtype=np.float64)
    px = np.round(1000.0 + 15.0 * np.sin(k / 60.0), 2)
    raw["open"] = px
    raw["close"] = px
    raw["high"] = px + 3.0
    raw["low"] = px - 3.0
    raw["m_open"] = px
    raw["m_close"] = px
    raw["m_high"] = px + 3.0
    raw["m_low"] = px - 3.0

    tape = make_tape_from_dict("ETHUSDT", raw, quality="SYNTHETIC")
    eval_end = OOS_START_MS + n_days * MS_DAY
    grid = build_clock_grid_4h(tape, shift_hours=0, eval_start_ms=OOS_START_MS, eval_end_ms=eval_end)
    assert grid.n_clocks == n_days * CLOCKS_PER_DAY
    x0_arrays, _ = build_x0_cache_arrays(tape, grid, parity_sample_count=4)

    # Create a signal that fires ONLY on 00:00 and 08:00 UTC (100% settlement clocks!)
    sides = np.zeros(grid.n_clocks, dtype=np.int8)
    for idx in range(grid.n_clocks):
        utc_h = (int(grid.time[idx]) // (3600 * 1000)) % 24
        if utc_h in (0, 8) and (idx // 6) % 3 == 0:
            sides[idx] = 1

    oos_mask = np.ones(grid.n_clocks, dtype=bool)
    res_x0 = evaluate_19shift_null(
        grid,
        sides,
        "X0@12H",
        "BASE_PROXY",
        oos_full_day_mask=oos_mask,
        x0_arrays=x0_arrays,
        adaptive_outcomes={},
        train_sel_by_year={2023: 12},
    )
    assert len(res_x0["shifts_days"]) == 19
    assert res_x0["shifts_days"][0] == 4 and res_x0["shifts_days"][-1] == 40
    assert res_x0["common_support_n"] == grid.n_clocks
    assert res_x0["exclusions_n"] == 0
    # Funding phase balance MUST be 1.000 for BOTH candidate and 19-shift null!
    assert res_x0["funding_phase_balance"]["cand_settlement_00_08_16_share"] == pytest.approx(1.0)
    assert res_x0["funding_phase_balance"]["null_settlement_00_08_16_share"] == pytest.approx(1.0)
    assert res_x0["null_min_r"] <= res_x0["null_median_r"] <= res_x0["null_max_r"]
    assert 1 <= res_x0["cand_rank_of_20"] <= 20

    # Also test adaptive X1/X2/X3 destination anchor rebuilding + parity across 19 shifts!
    needed = collect_needed_adaptive_pairs(grid, {"S": sides}, oos_mask)
    adaptive, parity = build_adaptive_outcomes(tape, grid, needed, parity_samples_per_manager=4)
    assert parity["all_passed"] and parity["mismatches"] == 0

    res_x2 = evaluate_19shift_null(
        grid,
        sides,
        "X2",
        "BASE_PROXY",
        oos_full_day_mask=oos_mask,
        x0_arrays=x0_arrays,
        adaptive_outcomes=adaptive,
        train_sel_by_year={2023: 12},
    )
    assert res_x2["common_support_n"] == grid.n_clocks
    assert res_x2["funding_phase_balance"]["null_settlement_00_08_16_share"] == pytest.approx(1.0)

    x2_attr = summarize_x2_attribution(grid, sides, np.arange(grid.n_clocks), adaptive["X2"]["BASE_PROXY"])
    assert x2_attr["intended_active"] == int((sides != 0).sum())
    assert x2_attr["filled"] == x2_attr["intended_active"]


def test_kitagawa_mix_vs_within_regime_identity():
    """Kitagawa decomposition sums identically to total change: mix + within + interaction == stub - pre."""
    g_pre = ["HIGH_LONG"] * 60 + ["LOW_LONG"] * 40
    v_pre = [0.20] * 60 + [0.05] * 40
    g_stub = ["HIGH_LONG"] * 20 + ["LOW_LONG"] * 80
    v_stub = [-0.10] * 20 + [-0.15] * 80

    dec = _kitagawa_decompose(g_pre, v_pre, g_stub, v_stub)
    assert dec["supported"] is True
    recon = dec["mix_effect_r"] + dec["within_regime_effect_r"] + dec["interaction_effect_r"]
    assert recon == pytest.approx(dec["total_change_r"], abs=1e-12)
    assert dec["mix_effect_r"] < 0.0  # shifted away from high-performing group
    assert dec["within_regime_effect_r"] < 0.0  # both groups deteriorated


def test_leave_best_week_out_lead():
    """LBWO drops the single best relative week cleanly."""
    cand = {1: 0.01, 2: 0.10, 3: -0.02, 4: 0.005}
    peer = {1: 0.00, 2: 0.00, 3: 0.00, 4: 0.00}
    res = leave_best_week_out_lead(cand, peer)
    assert res["best_week_id"] == 2
    assert res["full_return_lead"] > 0.0
    # Removing week 2 leaves (1.01 * 0.98 * 1.005) - 1 = -0.005251 < 0!
    assert res["lbwo_return_lead"] == pytest.approx(1.01 * 0.98 * 1.005 - 1.0, abs=1e-12)
    assert res["lbwo_return_lead"] < 0.0
