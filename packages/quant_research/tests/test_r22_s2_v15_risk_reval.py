"""Unit, parity, and edge-case tests for V1.5 2.5%/5x risk revalidation."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import numpy as np
import pytest
from quant_research._common import D
from quant_research.r22.s2_v15_exec_contracts import (
    ADVERSE_PROXY_COST,
    BASE_PROXY_COST,
    MS_4H,
    MS_5M,
    OOS_START_MS,
    STUB_2026_START_MS,
    V15_ACTIONS,
    X0_12H,
    X0_24H,
    X3_SPEC,
    make_v15_path,
)
from quant_research.r22.s2_v15_exec_kernel import (
    L3Signal,
    price_adaptive_episode_fast,
    price_x0_shared_48h,
    run_episode_lifecycle,
    run_l3_account,
    size_v15_entry,
)
from quant_research.r22.s2_v15_exec_tape import (
    build_clock_grid_4h,
    make_synthetic_tape,
    make_tape_from_dict,
)
from quant_research.r22.s2_v15_exec_x0_cache import _assert_episode_parity
from quant_research.r22.s2_v15_risk_reval_contracts import (
    V15_RISK_10_LEV_3,
    V15_RISK_25_LEV_5,
    return_to_dd_ratio,
    summarize_l3_risk_diagnostics,
)
from quant_research.r22.s2_v15_risk_reval_exit import build_x0_12_24_cache_arrays
from quant_research.r22.s2_v15_risk_reval_h6r2 import compute_x0_label_drift


def _set_bar(raw: dict[str, np.ndarray], k: int, px: float, *, vol: float | None = None) -> None:
    for fld in ("open", "high", "low", "close", "m_open", "m_high", "m_low", "m_close"):
        raw[fld][k] = px
    if vol is not None:
        raw["volume"][k] = vol


def test_v15_risk_25_lev_5_preset_and_leverage_cap_boundary() -> None:
    """Verify 2.5%/5x preset and exact ATR% < 0.333% leverage-cap clipping boundary."""
    assert V15_RISK_25_LEV_5.risk_fraction == D("0.025")
    assert V15_RISK_25_LEV_5.max_leverage == D("5.0")
    assert V15_RISK_25_LEV_5.as_dict()["l2_reference_budget"] == "250.000"

    path_25 = make_v15_path("ETHUSDT", cost=BASE_PROXY_COST, config=V15_RISK_25_LEV_5)
    path_10 = make_v15_path("ETHUSDT", cost=BASE_PROXY_COST, config=V15_RISK_10_LEV_3)
    ts = OOS_START_MS
    px = D("1000.0")
    nav = D("10000.0")

    # ATR% = 0.25% < 0.333% (1.5*ATR% = 0.375% < 0.500%) -> clips to 5.0x cap (50.0 ETH),
    # whereas 1%/3x is NOT cap-bound (~22.7 ETH < 30.0 ETH).
    stop_25, qty_25, bud_25, rej_25 = size_v15_entry(
        asset="ETHUSDT",
        decision_ms=ts,
        perp_close=px,
        mark_close=px,
        atr_4h=D("2.5"),
        side=1,
        nav=nav,
        path=path_25,
    )
    _, qty_10, _, rej_10 = size_v15_entry(
        asset="ETHUSDT",
        decision_ms=ts,
        perp_close=px,
        mark_close=px,
        atr_4h=D("2.5"),
        side=1,
        nav=nav,
        path=path_10,
    )
    assert rej_25 is None and rej_10 is None
    assert bud_25 == D("250.000")
    assert stop_25 == D("996.25")
    assert qty_25 == D("50.000")
    assert qty_10 < D("30.000")

    # ATR% = 0.50% > 0.333% (1.5*ATR% = 0.75% > 0.500%) -> risk-budget-bound (< 50.0 ETH)
    _, qty_wide, _, rej_wide = size_v15_entry(
        asset="ETHUSDT",
        decision_ms=ts,
        perp_close=px,
        mark_close=px,
        atr_4h=D("5.0"),
        side=1,
        nav=nav,
        path=path_25,
    )
    assert rej_wide is None
    assert qty_wide < D("50.000")
    assert qty_wide > D("30.000")


def test_native_lifecycle_decimal_parity_25_5x_x0_and_x3() -> None:
    """Exact Decimal parity between fast kernels and native lifecycle.replay under 2.5%/5x."""
    n_bars = 2600
    start_ms = OOS_START_MS - 16 * MS_4H
    raw = make_synthetic_tape(
        asset="ETHUSDT",
        n_bars=n_bars,
        start_ms=start_ms,
        base_price=1000.0,
        volume=1000.0,
        funding_times=(OOS_START_MS + 8 * 3600 * 1000,),
        funding_rates=(0.0002,),
    )
    # Mild upward drift + compressed bars so 5x cap binds and X3 checkpoints evaluate cleanly
    k = np.arange(n_bars, dtype=np.float64)
    px = np.round(1000.0 + 0.01 * k, 2)
    raw["open"] = px
    raw["close"] = px
    raw["high"] = np.round(px + 0.4, 2)
    raw["low"] = np.round(px - 0.4, 2)
    raw["m_open"] = px
    raw["m_close"] = px
    raw["m_high"] = np.round(px + 0.4, 2)
    raw["m_low"] = np.round(px - 0.4, 2)
    # Force one capacity-clipped entry bar on bar i+1 for clock row 17*48
    raw["volume"][17 * 48] = 300.0  # 10% prior vol = 30 ETH < 50 ETH planned!

    tape = make_tape_from_dict("ETHUSDT", raw, quality="SYNTHETIC")
    grid = build_clock_grid_4h(tape, shift_hours=0, eval_start_ms=OOS_START_MS)

    for cost in (BASE_PROXY_COST, ADVERSE_PROXY_COST):
        path = make_v15_path("ETHUSDT", cost=cost, config=V15_RISK_25_LEV_5)
        bar_i = int(grid.bar_idx[1])
        atr_compressed = D("2.0")  # ATR% ~ 0.20% < 0.333% -> 5x cap bound

        fast_x0 = price_x0_shared_48h(
            tape,
            bar_idx=bar_i,
            side=1,
            atr_4h=atr_compressed,
            path=path,
            horizons=(12, 24),
            strict_mark_gap_unsupported=True,
        )
        for h, spec in ((12, X0_12H), (24, X0_24H)):
            dir_x0 = run_episode_lifecycle(
                tape,
                bar_idx=bar_i,
                side=1,
                atr_4h=atr_compressed,
                exit_spec=spec,
                path=path,
                strict_mark_gap_unsupported=True,
            )
            _assert_episode_parity(fast_x0[h], dir_x0, ctx=f"X0_{h}_{cost.name}")

        fast_x3 = price_adaptive_episode_fast(
            tape,
            bar_idx=bar_i,
            side=1,
            atr_4h=atr_compressed,
            exit_spec=X3_SPEC,
            path=path,
            strict_mark_gap_unsupported=True,
        )
        dir_x3 = run_episode_lifecycle(
            tape,
            bar_idx=bar_i,
            side=1,
            atr_4h=atr_compressed,
            exit_spec=X3_SPEC,
            path=path,
            strict_mark_gap_unsupported=True,
        )
        _assert_episode_parity(fast_x3, dir_x3, ctx=f"X3_{cost.name}")

    arrays, stats = build_x0_12_24_cache_arrays(
        tape, grid, config=V15_RISK_25_LEV_5, parity_sample_count=4
    )
    assert stats["parity_checks_passed"] is True
    assert stats["parity_cap_bound_checked"] > 0
    assert arrays["valid"].any()


def test_l3_leverage_distribution_return_dd_and_2026_stub_diagnostics() -> None:
    """Verify L3 fast==lifecycle parity, leverage stats, Return/DD, capacity clip, and 2026 stub."""
    # Window spanning Dec 2025 -> Jan 2026
    dec_start = int(datetime(2025, 12, 20, tzinfo=UTC).timestamp()) * 1000
    eval_start = int(datetime(2025, 12, 25, tzinfo=UTC).timestamp()) * 1000
    n_bars = 5000
    raw = make_synthetic_tape(
        asset="ETHUSDT",
        n_bars=n_bars,
        start_ms=dec_start,
        base_price=1000.0,
        volume=1000.0,
    )
    # 2025 trade wins (+4%), 2026 trade loses (-3%)
    px = np.full(n_bars, 1000.0)
    stub_bar = (STUB_2026_START_MS - dec_start) // MS_5M
    px[stub_bar - 200 : stub_bar] = 1040.0
    px[stub_bar + 50 :] = 970.0
    for fld in ("open", "close", "m_open", "m_close"):
        raw[fld] = px
    raw["high"] = px + 0.3
    raw["low"] = px - 0.3
    raw["m_high"] = px + 0.3
    raw["m_low"] = px - 0.3

    tape = make_tape_from_dict("ETHUSDT", raw, quality="SYNTHETIC")
    grid = build_clock_grid_4h(tape, shift_hours=0, eval_start_ms=eval_start)
    path = make_v15_path("ETHUSDT", cost=BASE_PROXY_COST, config=V15_RISK_25_LEV_5)

    # Pick one 2025 row (5x cap bound) and one 2026 row (capacity clipped)
    r_2025 = int(np.flatnonzero(grid.time < STUB_2026_START_MS)[2])
    r_2026 = int(np.flatnonzero(grid.time >= STUB_2026_START_MS)[2])
    # Clip 2026 entry capacity via prior bar volume = 250 ETH -> 25 ETH cap < 50 ETH planned
    raw["volume"][int(grid.bar_idx[r_2026])] = 250.0
    tape = make_tape_from_dict("ETHUSDT", raw, quality="SYNTHETIC")

    sigs = [
        L3Signal(
            decision_ms=int(grid.time[r_2025]),
            bar_idx=int(grid.bar_idx[r_2025]),
            side=1,
            exit_spec=X0_12H,
            atr_4h=D("2.0"),
        ),
        L3Signal(
            decision_ms=int(grid.time[r_2026]),
            bar_idx=int(grid.bar_idx[r_2026]),
            side=1,
            exit_spec=X0_12H,
            atr_4h=D("2.0"),
        ),
    ]
    res_fast = run_l3_account(
        tape, sigs, path, policy_name="TEST_25_5X", start_ms=eval_start, engine="fast"
    )
    res_life = run_l3_account(
        tape, sigs, path, policy_name="TEST_25_5X_LIFE", start_ms=eval_start, engine="lifecycle"
    )
    assert res_fast.metrics["final_nav"] == res_life.metrics["final_nav"]
    assert res_fast.metrics["filled_trades"] == 2

    diag = summarize_l3_risk_diagnostics(res_fast, path=path, config=V15_RISK_25_LEV_5)
    assert diag["actual_leverage"]["n"] == 2
    assert diag["actual_leverage"]["max"] == pytest.approx(5.0, abs=0.05)
    assert diag["actual_leverage"]["at_cap_count"] == 2
    assert diag["capacity_clipped_count"] == 1
    assert diag["capacity_clipped_rate"] == pytest.approx(0.5)
    assert diag["stub_2026_return"] is not None and diag["stub_2026_return"] < 0.0
    assert diag["stub_2026_max_drawdown"] is not None and diag["stub_2026_max_drawdown"] > 0.0
    assert diag["return_to_dd"] == pytest.approx(
        diag["net_return"] / diag["max_drawdown"], rel=1e-12
    )
    # Must serialize cleanly with allow_nan=False
    json.dumps(diag, allow_nan=False)

    # Empty CASH account edge case
    cash_res = run_l3_account(
        tape, [], path, policy_name="CASH", start_ms=eval_start, engine="fast"
    )
    cash_diag = summarize_l3_risk_diagnostics(cash_res, path=path, config=V15_RISK_25_LEV_5)
    assert cash_diag["actual_leverage"]["n"] == 0
    assert cash_diag["return_to_dd"] is None
    assert return_to_dd_ratio(0.0, 0.0) is None


def test_deep_drawdown_and_insolvency_negative_control_handling() -> None:
    """Negative controls hitting forced liquidation / insolvency must not crash diagnostics."""
    n_bars = 1800
    start_ms = OOS_START_MS - 16 * MS_4H
    raw = make_synthetic_tape(
        asset="ETHUSDT",
        n_bars=n_bars,
        start_ms=start_ms,
        base_price=1000.0,
        volume=5000.0,
    )
    # Crash price -25% in a single bar right after entry so 5x long goes insolvent!
    i = 16 * 48
    _set_bar(raw, i + 2, 700.0)
    for k in range(i + 3, n_bars):
        _set_bar(raw, k, 700.0)

    tape = make_tape_from_dict("ETHUSDT", raw, quality="SYNTHETIC")
    grid = build_clock_grid_4h(tape, shift_hours=0, eval_start_ms=OOS_START_MS)
    path = make_v15_path("ETHUSDT", cost=ADVERSE_PROXY_COST, config=V15_RISK_25_LEV_5)

    sigs = [
        L3Signal(
            decision_ms=int(grid.time[r]),
            bar_idx=int(grid.bar_idx[r]),
            side=1,
            exit_spec=X0_24H,
            atr_4h=D("2.0"),  # 5x leverage cap
        )
        for r in range(min(5, grid.n_clocks))
    ]
    res = run_l3_account(
        tape, sigs, path, policy_name="NEG_CTRL_CRASH", start_ms=OOS_START_MS, engine="fast"
    )
    diag = summarize_l3_risk_diagnostics(res, path=path, config=V15_RISK_25_LEV_5)
    assert diag["insolvent"] is True
    assert diag["forced_liquidations"] >= 1
    assert diag["net_return"] <= -1.0
    assert diag["max_drawdown"] >= 1.0
    assert diag["return_to_dd"] is not None and np.isfinite(diag["return_to_dd"])
    json.dumps(diag, allow_nan=False)


def test_compute_x0_label_drift_detects_cap_and_clipping_differences() -> None:
    """Verify exact label drift calculation between 2.5%/5x and 1%/3x X0 arrays."""
    n = 10
    n_act = len(V15_ACTIONS)
    b10 = np.zeros((n, n_act), dtype=np.float64)
    a10 = np.zeros((n, n_act), dtype=np.float64)
    b25 = np.zeros((n, n_act), dtype=np.float64)
    a25 = np.zeros((n, n_act), dtype=np.float64)
    valid = np.ones(n, dtype=bool)
    valid[0] = False  # masked out

    # Perturb 2 clocks on LONG_12H (col 2) and 1 clock on SHORT_24H (col 7)
    b25[1, 2] = -0.15
    b25[2, 2] = 0.05
    b25[3, 7] = -0.02
    a25[1, 2] = -0.16

    drift = compute_x0_label_drift(
        {"valid": valid, "base_net_r": b25, "adverse_net_r": a25},
        {"valid": valid, "base_net_r": b10, "adverse_net_r": a10},
        tol_r=1e-6,
    )
    assert drift["valid_clocks"] == 9
    bd = drift["base_net_r"]
    assert bd["clocks_any_action_diff_gt_tol"] == 3
    assert bd["cell_count_diff_gt_tol"] == 3
    assert bd["max_abs_delta_r"] == pytest.approx(0.15)
    assert bd["by_action"]["LONG_12H"]["clocks_diff_gt_tol"] == 2
    assert bd["by_action"]["SHORT_24H"]["clocks_diff_gt_tol"] == 1
    assert drift["adverse_net_r"]["max_abs_delta_r"] == pytest.approx(0.16)
