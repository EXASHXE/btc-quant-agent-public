"""Offline unit and native lifecycle.replay parity tests for PKG-R22-V15-SHORT-EXT-72H.

Strictly synthetic tapes — zero DEV/Holdout reads, zero network calls.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import numpy as np
import pytest
from quant_research._common import ZERO, D, ResearchError
from quant_research.r22.s2_v15_exec_contracts import (
    BASE_PROXY_COST,
    DEV_CUTOFF_MS,
    MS_1H,
    MS_4H,
    MS_5M,
    OOS_START_MS,
)
from quant_research.r22.s2_v15_exec_kernel import (
    L3Signal,
    price_adaptive_episode_fast,
    run_episode_lifecycle,
)
from quant_research.r22.s2_v15_exec_tape import (
    build_clock_grid_4h,
    make_synthetic_tape,
    make_tape_from_dict,
)
from quant_research.r22.s2_v15_exit_eval import evaluate_19shift_null
from quant_research.r22.s2_v15_short72_contracts import (
    ALL_EXITS,
    BASE_24H_EXITS,
    EXIT_SPECS,
    EXPECTED_OOS_72H_CLOCKS,
    EXT_72H_EXITS,
    LAST_OOS_72H_CLOCK_MS,
    OOS_72H_FULL_DAY_END_EXCL_MS,
    PURGE_72H_MS,
    SHORT72_CONFIG,
    X0_72H_EXT,
    X1_72H_EXT,
    X2_72H_EXT,
    X3_72H_EXT,
    X3_PROT_72H_EXT,
    ExtendedExitPolicySpec,
    compute_q40_sides_causal,
    make_short72_paths,
    oos_72h_calendar_mask,
)
from quant_research.r22.s2_v15_short72_eval import (
    build_19shift_source_indices,
    compute_19shift_null_from_payoffs,
    summarize_holding_and_exits,
)
from quant_research.r22.s2_v15_short72_exec import (
    assert_short72_episode_parity,
    price_episode_short72_fast,
    run_episode_short72_lifecycle,
    run_l3_account_short72,
)


def _full_dev_4h_times() -> np.ndarray:
    start_ms = int(datetime(2022, 1, 1, tzinfo=UTC).timestamp()) * 1000
    return np.arange(start_ms, DEV_CUTOFF_MS, MS_4H, dtype=np.int64)


def _make_72h_tape(
    asset: str = "ETHUSDT",
    *,
    n_bars: int = 2400,  # 200h > 16*4h warmup + 72h cap + 64h buffer
    base_price: float = 1000.0,
    volume: float = 2000.0,
    include_funding: bool = True,
) -> tuple[dict[str, np.ndarray], int]:
    """Build synthetic 5m tape with 16x4H warmup and optional on-grid + off-grid funding."""
    start_ms = OOS_START_MS - 16 * MS_4H
    ft: list[int] = []
    fr: list[float] = []
    if include_funding:
        # Include standard 8H on-grid settlements PLUS one off-grid settlement (at +16h + 2m)
        for h in range(8, 128, 8):
            ft.append(OOS_START_MS + h * MS_1H)
            fr.append(0.0001 if (h // 8) % 2 == 0 else -0.00005)
        ft.append(OOS_START_MS + 16 * MS_1H + 120_000)  # off-grid inside (open, close)
        fr.append(0.0002)
        order = np.argsort(ft)
        ft = [ft[k] for k in order]
        fr = [fr[k] for k in order]
    raw = make_synthetic_tape(
        asset,
        n_bars=n_bars,
        start_ms=start_ms,
        base_price=base_price,
        volume=volume,
        funding_times=tuple(ft),
        funding_rates=tuple(fr),
    )
    # Give mild realistic 4H warmup oscillation so ATR_4H(14) is ~6.0 (>0, stable)
    for k in range(n_bars):
        raw["high"][k] = base_price + 3.0
        raw["low"][k] = base_price - 3.0
        raw["m_high"][k] = base_price + 3.0
        raw["m_low"][k] = base_price - 3.0
    origin_bar_idx = 16 * 48  # exactly OOS_START_MS
    return raw, origin_bar_idx


def _set_bar_price(
    raw: dict[str, np.ndarray], k: int, px: float, spread: float = 1.0, decimals: int = 2
) -> None:
    p = round(px, decimals)
    hi = round(p + spread, decimals)
    lo = round(p - spread, decimals)
    raw["open"][k] = p
    raw["close"][k] = p
    raw["high"][k] = hi
    raw["low"][k] = lo
    raw["m_open"][k] = p
    raw["m_close"][k] = p
    raw["m_high"][k] = hi
    raw["m_low"][k] = lo


# ---------------------------------------------------------------------------
# 1. Contracts & ExtendedExitPolicySpec Duck-Typed Compatibility
# ---------------------------------------------------------------------------


def test_extended_exit_spec_validation_and_labels():
    assert len(BASE_24H_EXITS) == 5
    assert len(EXT_72H_EXITS) == 5
    assert len(ALL_EXITS) == 10
    assert all("@48H" not in name for name in ALL_EXITS)
    assert X0_72H_EXT.label == "X0@72H"
    assert X1_72H_EXT.label == "X1@72H"
    assert X2_72H_EXT.label == "X2@72H"
    assert X3_72H_EXT.label == "X3@72H"
    assert X3_PROT_72H_EXT.label == "X3_PROT@72H"
    assert X3_72H_EXT.x3_checkpoints_hours == tuple(range(4, 72, 4))
    assert X3_PROT_72H_EXT.protect_after_hours == 24
    assert SHORT72_CONFIG.risk_fraction == D("0.025")
    assert SHORT72_CONFIG.max_leverage == D("5.0")

    with pytest.raises(ResearchError):
        ExtendedExitPolicySpec("BAD", 72)  # type: ignore[arg-type]
    with pytest.raises(ResearchError):
        ExtendedExitPolicySpec("X3", 72, x3_checkpoints_hours=())
    with pytest.raises(ResearchError):
        ExtendedExitPolicySpec("X3", 72, x3_checkpoints_hours=(4, 72))
    with pytest.raises(ResearchError):
        ExtendedExitPolicySpec(
            "X3_PROT", 72, x3_checkpoints_hours=(4, 8, 12), protect_after_hours=24
        )
    with pytest.raises(ResearchError):
        ExtendedExitPolicySpec(
            "X3_PROT", 24, x3_checkpoints_hours=(4, 8, 12, 16, 20), protect_after_hours=24
        )


@pytest.mark.parametrize("spec", [X0_72H_EXT, X1_72H_EXT, X2_72H_EXT, X3_72H_EXT])
@pytest.mark.parametrize("side", [1, -1])
def test_duck_typed_72h_compatibility_with_unmodified_exec_kernel(spec, side):
    """Verify unmodified s2_v15_exec_kernel runs X0/X1/X2/X3 @ 72H directly with 0 parity mismatches."""
    raw, i = _make_72h_tape("ETHUSDT", include_funding=True)
    # Gentle favorable trend so episode stays alive across 72H (and triggers X2 partial!)
    for step in range(1, 900):
        px = 1000.0 + side * (step * 0.05)
        _set_bar_price(raw, i + step, px, spread=0.5)
    tape = make_tape_from_dict("ETHUSDT", raw)
    grid = build_clock_grid_4h(tape, eval_start_ms=OOS_START_MS)
    path_base, path_adv = make_short72_paths("ETHUSDT")

    for path in (path_base, path_adv):
        fast = price_adaptive_episode_fast(
            tape,
            bar_idx=i,
            side=side,
            atr_4h=grid.atr_4h_dec[0],
            exit_spec=spec,  # type: ignore[arg-type]
            path=path,
            ch12_high=grid.ch12_high_dec[0],
            ch12_low=grid.ch12_low_dec[0],
        )
        direct = run_episode_lifecycle(
            tape,
            bar_idx=i,
            side=side,
            atr_4h=grid.atr_4h_dec[0],
            exit_spec=spec,  # type: ignore[arg-type]
            path=path,
            ch12_high=grid.ch12_high_dec[0],
            ch12_low=grid.ch12_low_dec[0],
        )
        assert_short72_episode_parity(fast, direct, ctx=f"duck:{spec.label}:s={side}:{path.cost.name}")
        assert fast.filled
        assert fast.budget == D("250")
        assert fast.exit_reason == "TIME"
        assert fast.holding_ms == 72 * MS_1H
        assert fast.funding_usdt != ZERO


# ---------------------------------------------------------------------------
# 2. Exact Native lifecycle.replay Parity Across All 72H Exits & X3_PROT Modes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("side", [1, -1])
@pytest.mark.parametrize(
    "scenario",
    [
        "early_x3_inval_12h",
        "post24_floor_exit",
        "post24_trail_exit",
        "post24_floor_and_trail",
        "post24_hard_stop",
        "post24_time_72h",
        "post24_x3_inval_36h",
        "capacity_clipped_entry",
        "mark_gap_exposed",
    ],
)
def test_x3_prot_72h_all_modes_exact_lifecycle_parity(side, scenario):
    """Verify every branch of X3_PROT@72H has 0 mismatches vs direct lifecycle.replay."""
    raw, i = _make_72h_tape("ETHUSDT", include_funding=True)
    # ATR_4H(14) is 6.0 -> hard stop & trail dist = 1.5 * 6.0 = 9.0
    if scenario == "early_x3_inval_12h":
        # Stay flat/positive at 4H/8H, then dip below signal close & prior 4H close at 12H
        for k in range(i + 2, i + 10 * 12):
            _set_bar_price(raw, k, 1000.0 + side * 2.0, spread=0.5)
        for k in range(i + 10 * 12, i + 16 * 12):
            _set_bar_price(raw, k, 1000.0 - side * 2.0, spread=0.5)
    elif scenario == "post24_floor_exit":
        # Entry fills at 1000 (bar i+1); rises +4 through 28H, then pulls back to entry_vwap (1000) (<9.0 trail!)
        for k in range(i + 2, i + 28 * 12):
            _set_bar_price(raw, k, 1000.0 + side * 4.0, spread=0.5)
        for k in range(i + 28 * 12, i + 40 * 12):
            _set_bar_price(raw, k, 1000.0 - side * 0.5, spread=0.5)
    elif scenario == "post24_trail_exit":
        # Entry fills at 1000 (bar i+1); rallies +25 by 32H, retraces 11 (>9.0 trail) to +14 (> entry VWAP 1000!)
        for k in range(i + 2, i + 26 * 12):
            _set_bar_price(raw, k, 1000.0 + side * 5.0, spread=0.5)
        for k in range(i + 26 * 12, i + 34 * 12):
            _set_bar_price(raw, k, 1000.0 + side * 25.0, spread=0.5)
        for k in range(i + 34 * 12, i + 45 * 12):
            _set_bar_price(raw, k, 1000.0 + side * 14.0, spread=0.5)
    elif scenario == "post24_floor_and_trail":
        # Entry fills at 1000 (bar i+1); rallies +12 at 28H, plunges straight to entry_vwap - 1 (both floor & trail!)
        for k in range(i + 2, i + 26 * 12):
            _set_bar_price(raw, k, 1000.0 + side * 4.0, spread=0.5)
        for k in range(i + 26 * 12, i + 30 * 12):
            _set_bar_price(raw, k, 1000.0 + side * 12.0, spread=0.5)
        for k in range(i + 30 * 12, i + 40 * 12):
            _set_bar_price(raw, k, 1000.0 - side * 1.0, spread=0.5)
    elif scenario == "post24_hard_stop":
        # Entry fills at 1000 (bar i+1); survives 24H at +5 (> entry VWAP), then gaps beyond hard stop at 30H
        for k in range(i + 2, i + 30 * 12):
            _set_bar_price(raw, k, 1000.0 + side * 5.0, spread=0.5)
        k_hit = i + 30 * 12
        _set_bar_price(raw, k_hit, 1000.0 + side * 5.0, spread=0.5)
        key = "low" if side == 1 else "high"
        raw[key][k_hit] = 1000.0 - side * 20.0
        raw["m_" + key][k_hit] = 1000.0 - side * 20.0
    elif scenario == "post24_time_72h":
        # Steady winner all the way to 72H cap
        for step in range(2, 900):
            _set_bar_price(raw, i + step, 1000.0 + side * (3.0 + step * 0.02), spread=0.5)
    elif scenario == "post24_x3_inval_36h":
        # Entry fills favorably below signal_close (1000 - side*2) so entry_vwap < signal_close;
        # stays above signal_close at 24H, then at 36H drops to signal_close - side*0.5 (> entry_vwap!)
        # triggering X3_INVAL_36H without hitting entry_vwap floor or 1.5x ATR trail!
        _set_bar_price(raw, i + 1, 1000.0 - side * 2.0, spread=0.2)
        for k in range(i + 2, i + 35 * 12):
            _set_bar_price(raw, k, 1000.0 + side * 1.0, spread=0.2)
        for k in range(i + 35 * 12, i + 40 * 12):
            _set_bar_price(raw, k, 1000.0 - side * 0.5, spread=0.2)
    elif scenario == "capacity_clipped_entry":
        # Restrict bar i and bar i+1 volumes (10% * 10 = 1 coin each):
        # 1 coin fills at open@(i+1), cancel requested at close@(i+1) (+3s latency),
        # 1 coin late-fills at open@(i+2) before cancel takes effect, remainder cancels!
        raw["volume"][i] = 10.0
        raw["volume"][i + 1] = 10.0
        for step in range(2, 900):
            _set_bar_price(raw, i + step, 1000.0 + side * (3.0 + step * 0.02), spread=0.5)
    elif scenario == "mark_gap_exposed":
        for step in range(2, 900):
            _set_bar_price(raw, i + step, 1000.0 + side * (3.0 + step * 0.02), spread=0.5)
        raw["m_close"][i + 300] = np.nan
        raw["m_open"][i + 300] = np.nan

    tape = make_tape_from_dict("ETHUSDT", raw)
    grid = build_clock_grid_4h(tape, eval_start_ms=OOS_START_MS)
    paths = make_short72_paths("ETHUSDT")

    for path in paths:
        fast = price_episode_short72_fast(
            tape,
            bar_idx=i,
            side=side,
            atr_4h=grid.atr_4h_dec[0],
            exit_spec=X3_PROT_72H_EXT,
            path=path,
            ch12_high=grid.ch12_high_dec[0],
            ch12_low=grid.ch12_low_dec[0],
            strict_mark_gap_unsupported=False,
        )
        direct = run_episode_short72_lifecycle(
            tape,
            bar_idx=i,
            side=side,
            atr_4h=grid.atr_4h_dec[0],
            exit_spec=X3_PROT_72H_EXT,
            path=path,
            ch12_high=grid.ch12_high_dec[0],
            ch12_low=grid.ch12_low_dec[0],
            strict_mark_gap_unsupported=False,
        )
        assert_short72_episode_parity(fast, direct, ctx=f"x3p:{scenario}:s={side}:{path.cost.name}")
        assert fast.filled
        if scenario == "early_x3_inval_12h":
            assert fast.exit_reason == "X3_INVAL_12H"
            assert fast.holding_ms == 12 * MS_1H
        elif scenario == "post24_floor_exit":
            assert fast.exit_reason == "X3P_FLOOR"
            assert 24 * MS_1H < fast.holding_ms < 48 * MS_1H
        elif scenario == "post24_trail_exit":
            assert fast.exit_reason == "X3P_TRAIL"
            assert 24 * MS_1H < fast.holding_ms < 48 * MS_1H
        elif scenario == "post24_floor_and_trail":
            assert fast.exit_reason == "X3P_FLOOR_TRAIL"
        elif scenario == "post24_hard_stop":
            assert fast.stopped and fast.exit_reason == "PROTECTIVE"
        elif scenario == "post24_time_72h":
            assert fast.exit_reason == "TIME" and fast.holding_ms == 72 * MS_1H
        elif scenario == "post24_x3_inval_36h":
            assert fast.exit_reason == "X3_INVAL_36H" and fast.holding_ms == 36 * MS_1H
        elif scenario == "capacity_clipped_entry":
            assert fast.filled_qty < fast.planned_qty
            assert fast.late_fill_qty > ZERO
        elif scenario == "mark_gap_exposed":
            assert fast.mark_gap_exposed and fast.unsupported_reason is None


@pytest.mark.parametrize("exit_name", ["X0@72H", "X1@72H", "X2@72H", "X3@72H", "X3_PROT@72H"])
def test_l3_single_slot_fast_vs_lifecycle_parity_72h(exit_name):
    """Verify full single-slot L3 parity (fast vs lifecycle.replay) across multi-trade 72H schedules."""
    raw, i0 = _make_72h_tape("SOLUSDT", n_bars=3200, base_price=100.0, volume=50000.0)
    # Build varied price waves across 200 hours to trigger dynamic exits, stops, time caps, and displacement
    rng = np.random.default_rng(72)
    px = 100.0
    for k in range(i0, 3200):
        px = max(20.0, px * (1.0 + float(rng.normal(0.0001, 0.004))))
        _set_bar_price(raw, k, px, spread=round(px * 0.003, 3), decimals=3)

    tape = make_tape_from_dict("SOLUSDT", raw)
    grid = build_clock_grid_4h(tape, eval_start_ms=OOS_START_MS)
    spec = EXIT_SPECS[exit_name]

    # Schedule overlapping signals every 12H (so single-slot 72H occupancy causes real displacement!)
    sigs = [
        L3Signal(
            decision_ms=int(grid.time[r]),
            bar_idx=int(grid.bar_idx[r]),
            side=1 if (r % 2 == 0) else -1,
            exit_spec=spec,  # type: ignore[arg-type]
            atr_4h=grid.atr_4h_dec[r],
            ch12_high=grid.ch12_high_dec[r],
            ch12_low=grid.ch12_low_dec[r],
        )
        for r in range(0, min(30, grid.n_clocks - 20), 3)
    ]

    for path in make_short72_paths("SOLUSDT"):
        fast = run_l3_account_short72(
            tape,
            sigs,
            path,
            policy_name=f"test:{exit_name}:fast",
            start_ms=OOS_START_MS,
            engine="fast",
        )
        direct = run_l3_account_short72(
            tape,
            sigs,
            path,
            policy_name=f"test:{exit_name}:direct",
            start_ms=OOS_START_MS,
            engine="lifecycle",
        )
        assert fast.metrics["filled_trades"] > 0
        assert fast.metrics["displaced_signals"] > 0
        for key in (
            "final_nav",
            "filled_trades",
            "displaced_signals",
            "gross_usdt",
            "fees_usdt",
            "impact_usdt",
            "funding_usdt",
        ):
            assert fast.metrics[key] == direct.metrics[key], f"{exit_name} {path.cost.name} {key}"
        assert len(fast.trades) == len(direct.trades)
        for ft, dt in zip(fast.trades, direct.trades, strict=True):
            assert (ft.decision_ms, ft.exit_reason, ft.holding_ms, ft.net_usdt) == (
                dt.decision_ms,
                dt.exit_reason,
                dt.holding_ms,
                dt.net_usdt,
            )


# ---------------------------------------------------------------------------
# 3. Strict 74h10m Purge, Holdout Boundary, & Causal Q40 Invariance
# ---------------------------------------------------------------------------


def test_strict_72h_calendar_and_holdout_boundary():
    t = _full_dev_4h_times()
    mask = oos_72h_calendar_mask(t)
    assert int(mask.sum()) == EXPECTED_OOS_72H_CLOCKS == 7278
    assert int(t[mask][0]) == OOS_START_MS
    assert int(t[mask][-1]) == LAST_OOS_72H_CLOCK_MS
    assert PURGE_72H_MS == 72 * MS_1H + 2 * MS_1H + 10 * MS_5M == 269_400_000
    # Strict < 2026-05-01T00:00:00Z enforcement
    assert int(t[mask][-1]) + PURGE_72H_MS < DEV_CUTOFF_MS
    # Confirm next 4H clock (2026-04-28T00:00Z) would hit Holdout under 72H cap!
    assert OOS_72H_FULL_DAY_END_EXCL_MS + 72 * MS_1H >= DEV_CUTOFF_MS

    # Reject shifted or truncated grids
    with pytest.raises(ResearchError):
        oos_72h_calendar_mask(t + MS_5M)
    with pytest.raises(ResearchError):
        oos_72h_calendar_mask(np.delete(t, -25))


def test_causal_q40_74h10m_future_perturbation_invariance():
    t = _full_dev_4h_times()
    rng = np.random.default_rng(19)
    bo = rng.choice([-1, 0, 1], size=len(t), p=[0.1, 0.8, 0.1]).astype(np.int8)
    score = rng.normal(size=len(t))

    q1, audit1 = compute_q40_sides_causal(t, score, bo, purge_ms=PURGE_72H_MS)
    # Perturb every row inside the 74h10m purge buffer before 2023-01-01 and all OOS scores in 2023+
    score_pert = score.copy()
    purge_zone_2023 = (t + PURGE_72H_MS > OOS_START_MS) & (t < OOS_START_MS)
    assert purge_zone_2023.any()
    score_pert[purge_zone_2023] += 1000.0
    q2, audit2 = compute_q40_sides_causal(t, score_pert, bo, purge_ms=PURGE_72H_MS)

    y2023 = (t >= OOS_START_MS) & (t < int(datetime(2024, 1, 1, tzinfo=UTC).timestamp()) * 1000)
    np.testing.assert_array_equal(q1[y2023], q2[y2023])
    assert audit1[2]["q60_threshold"] == audit2[2]["q60_threshold"]
    assert all(a["last_train_ms"] + PURGE_72H_MS <= a["boundary_ms"] for a in audit1)


# ---------------------------------------------------------------------------
# 4. Holding-Time & Exit-Bucket Accounting + Matched-Calendar 19-Shift Parity
# ---------------------------------------------------------------------------


def test_holding_time_and_exit_bucket_accounting():
    def _mock_ep(filled: bool, stopped: bool, reason: str, hold_h: float, fund: str = "0"):
        return SimpleNamespace(
            filled=filled,
            stopped=stopped,
            exit_reason=reason,
            holding_ms=int(hold_h * MS_1H),
            funding_usdt=D(fund),
            budget=D("250"),
        )

    eps = [
        _mock_ep(True, True, "PROTECTIVE", 6.0, "-1.0"),  # STOP, <=24h
        _mock_ep(True, False, "X3_INVAL_24H", 24.0, "-2.0"),  # DYNAMIC, <=24h
        _mock_ep(True, False, "X3P_TRAIL", 36.0, "3.0"),  # DYNAMIC, (24h, 48h]
        _mock_ep(True, False, "X3P_FLOOR", 60.0, "0.5"),  # DYNAMIC, (48h, 72h)
        _mock_ep(True, False, "TIME", 72.0, "-4.5"),  # TIME_CAP, ==72h cap
        _mock_ep(False, False, "CANCELLED", 0.0, "0"),  # nonfill excluded from filled buckets
    ]
    stats = summarize_holding_and_exits(eps, cap_hours=72)  # type: ignore[arg-type]
    assert stats["n_filled"] == 5
    assert stats["exit_category_counts"] == {"STOP": 1, "DYNAMIC": 3, "TIME_CAP": 1}
    assert stats["exit_time_bucket_counts"] == {
        "le_24h": 2,
        "gt_24h_le_48h": 1,
        "gt_48h_lt_72h": 1,
        "eq_cap": 1,
    }
    assert sum(stats["exit_time_bucket_shares"].values()) == pytest.approx(1.0)
    assert stats["holding_hours"]["mean"] == pytest.approx((6 + 24 + 36 + 60 + 72) / 5)
    assert stats["holding_hours"]["median"] == pytest.approx(36.0)
    assert stats["funding_usdt_total"] == pytest.approx(-4.0)


def test_matched_calendar_19shift_null_matches_reference():
    t = _full_dev_4h_times()
    mask = oos_72h_calendar_mask(t)
    oos_t = t[mask]
    rng = np.random.default_rng(11)
    oos_sides = rng.choice([-1, 0, 1], size=len(oos_t), p=[0.08, 0.84, 0.08]).astype(np.int8)

    # Construct payoff matrix [N_oos, 3] and matching x0_arrays [N_oos, 9] for X0@24H (cols 3 & 7)
    payoff = np.zeros((len(oos_t), 3), dtype=np.float64)
    payoff[:, 1] = rng.normal(0.01, 0.5, size=len(oos_t))
    payoff[:, 2] = rng.normal(-0.01, 0.5, size=len(oos_t))
    x0_labels = np.zeros((len(oos_t), 9), dtype=np.float64)
    x0_labels[:, 3] = payoff[:, 1]
    x0_labels[:, 7] = payoff[:, 2]

    shift_idx = build_19shift_source_indices(oos_t)
    actual = compute_19shift_null_from_payoffs(oos_t, oos_sides, payoff, shift_idx)
    ref = evaluate_19shift_null(
        SimpleNamespace(time=oos_t),
        oos_sides,
        "X0@24H",
        BASE_PROXY_COST.name,
        oos_full_day_mask=np.ones(len(oos_t), dtype=bool),
        x0_arrays={"base_net_r": x0_labels},
        adaptive_outcomes={},
        train_sel_by_year={},
    )
    assert actual["cand_rank_of_20"] == ref["cand_rank_of_20"]
    assert actual["beats_shifts_of_19"] == ref["beats_shifts_of_19"]
    np.testing.assert_allclose(actual["null_shift_means"], ref["null_shift_means"])
    assert actual["paired_lift_r"] == pytest.approx(ref["paired_lift_r"])
    assert actual["t_7d"] == pytest.approx(ref["t_7d"])
    assert actual["t_14d"] == pytest.approx(ref["t_14d"])
    # Verify circular shift preserves UTC time-of-day (funding phase alignment)
    assert np.all(shift_idx % 6 == np.arange(len(oos_t))[None, :] % 6)


def test_signal_bar_missing_mark_fails_closed_consistently():
    """Signal bar lacking valid mark must fail closed (0.0, infeasible) identically on BASE & ADVERSE."""
    from quant_research.r22.s2_v15_short72_eval import _price_pair_for_exit, _size_base_ticket

    raw, i = _make_72h_tape("SOLUSDT", base_price=100.0, volume=50000.0)
    raw["m_close"][i - 1] = np.nan
    tape = make_tape_from_dict("SOLUSDT", raw)
    grid = build_clock_grid_4h(tape, eval_start_ms=OOS_START_MS)
    mock_inputs = SimpleNamespace(asset="SOLUSDT", tape=tape, grid=grid)
    paths = make_short72_paths("SOLUSDT")

    tkt_info = _size_base_ticket(mock_inputs, 0, 1, paths[0])  # type: ignore[arg-type]
    assert tkt_info[0] is None and tkt_info[2] == "MISSING_MARK" and tkt_info[3] is False
    ep_b, ep_a = _price_pair_for_exit(mock_inputs, 0, 1, "X3_PROT@72H", tkt_info, paths)  # type: ignore[arg-type]
    assert not ep_b.feasible and not ep_a.feasible
    assert ep_b.net_r == ZERO and ep_a.net_r == ZERO
    assert ep_b.mark_gap_exposed and ep_a.mark_gap_exposed
    assert ep_b.planned_qty == ep_a.planned_qty == ZERO
