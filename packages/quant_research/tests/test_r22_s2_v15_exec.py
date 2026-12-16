"""Comprehensive unit and native lifecycle parity tests for the V1.5 execution layer.

Covers:
  - 1s activation & next tradable 5m open discretionary fills (no backdating)
  - 10% prior-completed-bar shared capacity conservation (zero future volume, exchange halts)
  - Partial fills, 3s cancellation latency, late-fill protection, and cancel/stop races
  - Off-grid funding settlements & PROTECTIVE_FIRST / LOW_THEN_HIGH priority
  - Mark gaps (L2 unsupported masking vs L3 no future gap filter + audit flag)
  - 24H cap ("At cap flatten first") and unresolved tail flagging
  - Prefix invariance (future price/volume/funding perturbations)
  - Exact Decimal NAV parity: fast X0/X1/X2/X3 vs direct lifecycle.replay, and L3 flat-skip parity
  - X1, X2 (projection, skip rules, partial+runner, cancel/flatten race), and X3 edge cases
  - Shared X0 cache schema, invariants, and cold-vs-cached parity.
"""

from __future__ import annotations

from decimal import Decimal

import numpy as np
import pytest

from quant_research._common import ZERO, D
from quant_research.r22.s2_v15_exec_contracts import (
    ADVERSE_PROXY_COST,
    BASE_PROXY_COST,
    MS_1H,
    MS_4H,
    MS_5M,
    V15_ACTIONS,
    X0_4H,
    X0_12H,
    X0_24H,
    X1_SPEC,
    X2_SPEC,
    X3_SPEC,
    ExitPolicySpec,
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
from quant_research.r22.s2_v15_exec_x0_cache import (
    build_x0_cache_arrays,
    load_shared_x0_npz,
    validate_x0_cache_arrays,
)

ASSET = "ETHUSDT"


def _std_tape(
    n_bars: int = 1600,
    *,
    asset: str = ASSET,
    base_price: float = 1000.0,
    volume: float = 1000.0,
    funding_times: tuple[int, ...] = (),
    funding_rates: tuple[float, ...] = (),
):
    raw = make_synthetic_tape(
        asset=asset,
        n_bars=n_bars,
        base_price=base_price,
        volume=volume,
        funding_times=funding_times,
        funding_rates=funding_rates,
    )
    return raw


def _set_bar(raw, k: int, o: float, h: float, lo: float, c: float, vol: float | None = None):
    raw["open"][k] = o
    raw["high"][k] = h
    raw["low"][k] = lo
    raw["close"][k] = c
    raw["m_open"][k] = o
    raw["m_high"][k] = h
    raw["m_low"][k] = lo
    raw["m_close"][k] = c
    if vol is not None:
        raw["volume"][k] = vol


def _assert_decimal_parity(a, b):
    for field in (
        "feasible",
        "filled",
        "stopped",
        "unresolved_tail",
        "mark_gap_exposed",
        "unsupported_reason",
        "exit_reason",
        "budget",
        "planned_qty",
        "filled_qty",
        "entry_ref",
        "entry_vwap",
        "stop",
        "first_fill_ms",
        "resolution_ms",
        "holding_ms",
        "blocked_slots",
        "gross_usdt",
        "fees_usdt",
        "impact_usdt",
        "funding_usdt",
        "net_usdt",
        "gross_r",
        "net_r",
        "turnover_usdt",
        "late_fill_qty",
        "x2_diag",
    ):
        assert getattr(a, field) == getattr(b, field), f"Mismatch on {field}: {getattr(a, field)} != {getattr(b, field)}"


def test_activation_next_open_and_exact_time_exit():
    """1s activation cannot fill bar i open (no backdating); fills at bar i+1 open and exits at origin+H+5m."""
    raw = _std_tape()
    i = 16 * 48  # first post-warmup 4H clock
    origin = int(raw["time"][i])
    # Give bar i a distinct open price (should NOT be used) and bar i+1 another price (SHOULD be used)
    _set_bar(raw, i, 1005.0, 1006.0, 1004.0, 1005.0)
    _set_bar(raw, i + 1, 1002.0, 1003.0, 1001.0, 1002.0)
    # Exit bar for 4H: cap close is end of bar i+47 (= origin + 4H), exit fills at open of bar i+49 (= origin + 4H + 5m)
    _set_bar(raw, i + 49, 1020.0, 1021.0, 1019.0, 1020.0)
    tape = make_tape_from_dict(ASSET, raw, quality="SYNTHETIC")
    path = make_v15_path(ASSET, cost=BASE_PROXY_COST)

    res = run_episode_lifecycle(tape, bar_idx=i, side=1, atr_4h=D("20"), exit_spec=X0_4H, path=path)
    assert res.feasible and res.filled and not res.stopped
    assert res.first_fill_ms == origin + MS_5M
    assert res.entry_vwap == D("1002.0")
    assert res.resolution_ms == origin + 4 * MS_1H + MS_5M
    assert res.holding_ms == 4 * MS_1H
    assert res.blocked_slots == 1  # origin + 4H is blocked
    assert res.exit_reason == "TIME"
    assert res.net_usdt == res.gross_usdt - res.fees_usdt - res.impact_usdt + res.funding_usdt
    assert res.net_r == res.net_usdt / D("100")

    # Fast shared-48H parity
    fast = price_x0_shared_48h(tape, bar_idx=i, side=1, atr_4h=D("20"), path=path)
    _assert_decimal_parity(fast[4], res)


def test_capacity_prior_bar_only_and_shared_conservation():
    """Capacity uses strictly 10% of prior completed bar volume (zero current-bar lookahead) and is shared across OPEN+PROTECTIVE."""
    raw = _std_tape(volume=1000.0)
    i = 16 * 48
    # Planned qty for atr=20 -> stop=970 -> dist~30.15 -> budget 100 -> qty ~ 3.316 ETH.
    # Set bar i volume = 20.0 => bar i+1 capacity = floor(2.0, 0.001) = 2.000 ETH (partial fill!).
    # Set bar i+1 volume = 999999.0 (huge current volume MUST NOT increase bar i+1 capacity!).
    # Set bar i+2 volume = 1000.0 => bar i+2 capacity = 10% of bar i+1 = 99999.9 ETH.
    # Make bar i+1 drop through stop (960) on intrabar low AFTER filling 2.000 ETH at open!
    # Because bar i+1 capacity (2.000) is FULLY CONSUMED by the OPEN fill, PROTECTIVE cannot close
    # on bar i+1 (remaining capacity == 0) and MUST carry residual to bar i+2!
    raw["volume"][i] = 20.0
    _set_bar(raw, i + 1, 1000.0, 1001.0, 960.0, 965.0, vol=999999.0)
    _set_bar(raw, i + 2, 955.0, 960.0, 950.0, 955.0, vol=1000.0)
    tape_a = make_tape_from_dict(ASSET, raw, quality="SYNTHETIC")
    path = make_v15_path(ASSET, cost=BASE_PROXY_COST)

    res_a = run_episode_lifecycle(tape_a, bar_idx=i, side=1, atr_4h=D("20"), exit_spec=X0_4H, path=path)
    assert res_a.filled and res_a.stopped
    assert res_a.filled_qty == D("2.000")  # Strictly 10% of prior bar (20.0), NOT bar i+1!
    assert res_a.filled_qty < res_a.planned_qty
    # Stop triggered on bar i+1 (capacity exhausted by OPEN), residual closed at bar i+2 open (955)!
    assert res_a.resolution_ms == int(raw["time"][i + 2])
    assert res_a.gross_usdt == D("2.000") * (D("955") - D("1000"))

    # Perturb bar i+1 volume from 999999 to 500 -> bar i+1 fill MUST be invariant (zero future volume)!
    raw_b = {k: v.copy() for k, v in raw.items()}
    raw_b["volume"][i + 1] = 500.0
    tape_b = make_tape_from_dict(ASSET, raw_b, quality="SYNTHETIC")
    res_b = run_episode_lifecycle(tape_b, bar_idx=i, side=1, atr_4h=D("20"), exit_spec=X0_4H, path=path)
    _assert_decimal_parity(res_a, res_b)


def test_partial_cancel_3s_latency_late_fill_and_protection():
    """Unmatched entry cancelled after first eligible bar respects 3s cancel latency; late fill at bar i+2 open is protected."""
    raw = _std_tape(volume=1000.0)
    i = 16 * 48
    # Bar i vol = 20 => bar i+1 capacity = 2.000 (< planned ~3.316) => partial fill of 2.000 at bar i+1 open.
    # Cancel submitted at close_{i+1} = open_{i+2}; cancel_ms = open_{i+2} + 3000ms.
    # Bar i+1 vol = 5 => bar i+2 capacity = 0.500 => late fill of 0.500 arrives at open_{i+2} BEFORE cancel_ms!
    # Remainder (~0.816) cancels before intrabar probes of bar i+2.
    # Then bar i+2 intrabar low breaches stop (960), protecting the FULL 2.500 coins (2.000 + 0.500 late fill)!
    # Since bar i+2 cap (0.500) was consumed by late fill, protective residual closes at bar i+3 open!
    raw["volume"][i] = 20.0
    _set_bar(raw, i + 1, 1000.0, 1002.0, 998.0, 1001.0, vol=5.0)
    _set_bar(raw, i + 2, 1001.0, 1002.0, 960.0, 962.0, vol=1000.0)
    _set_bar(raw, i + 3, 958.0, 965.0, 955.0, 960.0, vol=1000.0)
    tape = make_tape_from_dict(ASSET, raw, quality="SYNTHETIC")
    path = make_v15_path(ASSET, cost=BASE_PROXY_COST)

    res = run_episode_lifecycle(tape, bar_idx=i, side=1, atr_4h=D("20"), exit_spec=X0_4H, path=path)
    assert res.filled and res.stopped
    assert res.filled_qty == D("2.500")
    assert res.late_fill_qty == D("0.500")
    assert res.resolution_ms == int(raw["time"][i + 3])
    # Gross = 2.0*(958 - 1000) + 0.5*(958 - 1001) = -84 - 21.5 = -105.5
    assert res.gross_usdt == D("-105.5")

    # Fast pricer parity (falls back seamlessly on partial entry!)
    fast = price_x0_shared_48h(tape, bar_idx=i, side=1, atr_4h=D("20"), path=path)
    _assert_decimal_parity(fast[4], res)


def test_zero_volume_halt_nonfill_and_exit_deferral():
    """Zero-volume halt bars prevent phantom fills; unmatched entry cancels cleanly; exit defers until tradable."""
    raw = _std_tape(volume=1000.0)
    i = 16 * 48
    # Case 1: Halt on bars i+1 and i+2 => 0 fills, cancelled cleanly
    raw["volume"][i + 1] = 0.0
    raw["volume"][i + 2] = 0.0
    tape1 = make_tape_from_dict(ASSET, raw, quality="SYNTHETIC")
    path = make_v15_path(ASSET, cost=BASE_PROXY_COST)
    res1 = run_episode_lifecycle(tape1, bar_idx=i, side=1, atr_4h=D("20"), exit_spec=X0_4H, path=path)
    assert res1.feasible and not res1.filled and not res1.stopped
    assert res1.net_usdt == ZERO and res1.net_r == ZERO and res1.blocked_slots == 0

    # Case 2: Normal entry, halt on exit bars i+49..i+50 => exit defers to i+52 (i+51 has prior vol=0!)
    raw2 = _std_tape(volume=1000.0)
    raw2["volume"][i + 49] = 0.0
    raw2["volume"][i + 50] = 0.0
    _set_bar(raw2, i + 52, 1015.0, 1016.0, 1014.0, 1015.0, vol=1000.0)
    tape2 = make_tape_from_dict(ASSET, raw2, quality="SYNTHETIC")
    res2 = run_episode_lifecycle(tape2, bar_idx=i, side=1, atr_4h=D("20"), exit_spec=X0_4H, path=path)
    assert res2.filled and not res2.stopped and res2.exit_reason == "TIME"
    assert res2.resolution_ms == int(raw2["time"][i + 52])
    fast2 = price_x0_shared_48h(tape2, bar_idx=i, side=1, atr_4h=D("20"), path=path)
    _assert_decimal_parity(fast2[4], res2)


def test_off_grid_funding_protective_first_and_low_then_high():
    """Off-grid funding collision respects PROTECTIVE_FIRST; normal off-grid funding books exact cash."""
    i = 16 * 48
    t_base = 1_672_531_200_000 - 16 * MS_4H
    ft_collision = t_base + (i + 10) * MS_5M + 17  # 17ms after open of bar i+10
    ft_quiet = t_base + (i + 20) * MS_5M + 12

    # Case 1: Quiet funding at bar i+10 and i+20 (no stop hit)
    raw1 = _std_tape(funding_times=(ft_collision, ft_quiet), funding_rates=(0.001, -0.0005))
    tape1 = make_tape_from_dict(ASSET, raw1, quality="SYNTHETIC")
    path = make_v15_path(ASSET, cost=BASE_PROXY_COST)
    res1 = run_episode_lifecycle(tape1, bar_idx=i, side=1, atr_4h=D("20"), exit_spec=X0_4H, path=path)
    assert res1.funding_usdt == -res1.filled_qty * D("1000") * (D("0.001") - D("0.0005"))
    fast1 = price_x0_shared_48h(tape1, bar_idx=i, side=1, atr_4h=D("20"), path=path)
    _assert_decimal_parity(fast1[4], res1)

    # Case 2: Stop breached on bar i+10 => under PROTECTIVE_FIRST, closes BEFORE paying ft_collision!
    raw2 = _std_tape(funding_times=(ft_collision, ft_quiet), funding_rates=(0.001, -0.0005))
    _set_bar(raw2, i + 10, 1000.0, 1005.0, 960.0, 995.0)
    tape2 = make_tape_from_dict(ASSET, raw2, quality="SYNTHETIC")
    res2 = run_episode_lifecycle(tape2, bar_idx=i, side=1, atr_4h=D("20"), exit_spec=X0_4H, path=path)
    assert res2.stopped and res2.resolution_ms == ft_collision
    assert res2.funding_usdt == ZERO  # Closed before funding under PROTECTIVE_FIRST!
    fast2 = price_x0_shared_48h(tape2, bar_idx=i, side=1, atr_4h=D("20"), path=path)
    _assert_decimal_parity(fast2[4], res2)


def test_mark_gap_l2_unsupported_vs_l3_no_future_filter():
    """Mark gap makes L2 strictly unsupported, while L3 has no future gap filter and flags exposure."""
    raw = _std_tape()
    i = 16 * 48
    # Missing mark on bar i+15 (future relative to decision at bar i)
    for col in ("m_open", "m_high", "m_low", "m_close"):
        raw[col][i + 15] = np.nan
    tape = make_tape_from_dict(ASSET, raw, quality="SYNTHETIC")
    path = make_v15_path(ASSET, cost=BASE_PROXY_COST)

    # L2 flags mark_gap_exposed & unsupported_reason == "MARK_GAP"
    res_l2 = run_episode_lifecycle(
        tape, bar_idx=i, side=1, atr_4h=D("20"), exit_spec=X0_4H, path=path, strict_mark_gap_unsupported=True
    )
    assert res_l2.mark_gap_exposed and res_l2.unsupported_reason == "MARK_GAP"
    fast = price_x0_shared_48h(tape, bar_idx=i, side=1, atr_4h=D("20"), path=path)
    _assert_decimal_parity(fast[4], res_l2)

    # If trade stops out BEFORE the mark gap (at bar i+5), mark_gap_exposed MUST be False!
    raw_early = {k: v.copy() for k, v in raw.items()}
    _set_bar(raw_early, i + 5, 1000.0, 1001.0, 960.0, 965.0)
    tape_early = make_tape_from_dict(ASSET, raw_early, quality="SYNTHETIC")
    res_early = run_episode_lifecycle(
        tape_early, bar_idx=i, side=1, atr_4h=D("20"), exit_spec=X0_4H, path=path
    )
    assert res_early.stopped and not res_early.mark_gap_exposed and res_early.unsupported_reason is None
    fast_early = price_x0_shared_48h(tape_early, bar_idx=i, side=1, atr_4h=D("20"), path=path)
    _assert_decimal_parity(fast_early[4], res_early)

    # L3 enters normally (no future gap filter!), resolves, and discloses mark_gap_exposed_count == 1
    sig = L3Signal(
        decision_ms=int(tape.time[i]),
        bar_idx=i,
        side=1,
        exit_spec=X0_4H,
        atr_4h=D("20"),
    )
    l3 = run_l3_account(
        tape,
        [sig],
        path,
        policy_name="test_gap",
        start_ms=int(tape.time[i]),
        end_exclusive_ms=int(tape.time[-1]) + MS_5M + 1,
    )
    assert l3.metrics["filled_trades"] == 1
    assert l3.metrics["mark_gap_exposed_count"] == 1
    assert l3.metrics["mark_gap_exposed_timestamps"] == [int(tape.time[i])]


def test_unresolved_tail_near_cutoff():
    """Episode still open at final tape bar sets unresolved_tail=True and resolution_ms=-1."""
    raw = _std_tape(n_bars=900)
    i = 880  # only 20 bars left (< 48 bars for 4H)
    tape = make_tape_from_dict(ASSET, raw, quality="SYNTHETIC")
    path = make_v15_path(ASSET, cost=BASE_PROXY_COST)

    res = run_episode_lifecycle(tape, bar_idx=i, side=1, atr_4h=D("20"), exit_spec=X0_4H, path=path)
    assert res.unresolved_tail and res.resolution_ms == -1 and res.unsupported_reason == "UNRESOLVED_TAIL"
    fast = price_x0_shared_48h(tape, bar_idx=i, side=1, atr_4h=D("20"), path=path)
    _assert_decimal_parity(fast[4], res)


@pytest.mark.parametrize("side", [1, -1])
def test_x1_atr_trailing_and_parity(side):
    """X1 trails best completed 5m close since first fill by 1.5x frozen entry ATR and flattens at next open."""
    raw = _std_tape()
    i = 16 * 48
    atr = D("10")  # trail_dist = 15
    # Move favorably by +30 on bar i+5 close, then pull back by 15 on bar i+8 close -> triggers X1!
    fav = 1000.0 + side * 30.0
    trig = fav - side * 15.0  # exactly 1.5 ATR pullback
    exit_px = trig - side * 2.0
    _set_bar(raw, i + 5, 1000.0, max(1000.0, fav), min(1000.0, fav), fav)
    _set_bar(raw, i + 6, fav, fav + 1.0, fav - 1.0, fav)
    _set_bar(raw, i + 7, fav, max(fav, trig + side * 2), min(fav, trig + side * 2), trig + side * 2)
    _set_bar(raw, i + 8, trig + side * 2, max(fav, trig), min(fav, trig), trig)
    _set_bar(raw, i + 9, trig, trig + 1.0, trig - 1.0, trig)
    _set_bar(raw, i + 10, exit_px, exit_px + 1.0, exit_px - 1.0, exit_px)

    tape = make_tape_from_dict(ASSET, raw, quality="SYNTHETIC")
    path = make_v15_path(ASSET, cost=BASE_PROXY_COST)

    direct = run_episode_lifecycle(tape, bar_idx=i, side=side, atr_4h=atr, exit_spec=X1_SPEC, path=path)
    fast = price_adaptive_episode_fast(tape, bar_idx=i, side=side, atr_4h=atr, exit_spec=X1_SPEC, path=path)
    assert direct.filled and not direct.stopped
    assert direct.exit_reason == "X1_TRAIL"
    # Triggered at close of i+8 (open of i+9), active_ms = close_{i+8}+1s -> fills at open of i+10!
    assert direct.resolution_ms == int(raw["time"][i + 10])
    _assert_decimal_parity(fast, direct)


@pytest.mark.parametrize("side", [1, -1])
def test_x2_projection_partial_tp_runner_floor_and_parity(side):
    """X2 freezes 12-bar channel, projects once when behind VWAP, reduces 50%, arms runner floor & X1."""
    raw = _std_tape()
    i = 16 * 48
    atr = D("20")
    # Entry fills at 1000. Channel [980, 1000] (width 20): for long, raw_level=1000 <= 1000 -> projects to 1020!
    # For short, channel [1000, 1020] (width 20): raw_level=1000 >= 1000 -> projects to 980!
    ch_lo = D("980") if side == 1 else D("1000")
    ch_hi = D("1000") if side == 1 else D("1020")
    lvl = 1020.0 if side == 1 else 980.0

    # Bar i+5 closes at projected level -> requests 50% partial -> fills at open of bar i+7!
    _set_bar(raw, i + 5, 1000.0, max(1000.0, lvl), min(1000.0, lvl), lvl)
    _set_bar(raw, i + 6, lvl, lvl + 1.0, lvl - 1.0, lvl)
    part_fill_px = lvl + side * 1.0
    _set_bar(raw, i + 7, part_fill_px, part_fill_px + 2.0, part_fill_px - 2.0, part_fill_px)
    _set_bar(raw, i + 8, part_fill_px, part_fill_px + 2.0, part_fill_px - 2.0, part_fill_px)
    _set_bar(raw, i + 9, part_fill_px, part_fill_px + 2.0, part_fill_px - 2.0, part_fill_px)
    # Bar i+10 closes back through entry VWAP (1000 -> 999 for long, 1001 for short) -> runner floor triggers!
    # Exits remaining 50% at open of bar i+12 (998 for long / 1002 for short -> 20 bps adverse VWAP slippage!)
    floor_trig = 1000.0 - side * 1.0
    runner_exit_px = 1000.0 - side * 2.0
    _set_bar(raw, i + 10, part_fill_px, max(part_fill_px, floor_trig), min(part_fill_px, floor_trig), floor_trig)
    _set_bar(raw, i + 11, floor_trig, floor_trig + 1.0, floor_trig - 1.0, floor_trig)
    _set_bar(raw, i + 12, runner_exit_px, runner_exit_px + 1.0, runner_exit_px - 1.0, runner_exit_px)

    tape = make_tape_from_dict(ASSET, raw, quality="SYNTHETIC")
    path = make_v15_path(ASSET, cost=BASE_PROXY_COST)

    direct = run_episode_lifecycle(
        tape, bar_idx=i, side=side, atr_4h=atr, exit_spec=X2_SPEC, path=path, ch12_high=ch_hi, ch12_low=ch_lo
    )
    fast = price_adaptive_episode_fast(
        tape, bar_idx=i, side=side, atr_4h=atr, exit_spec=X2_SPEC, path=path, ch12_high=ch_hi, ch12_low=ch_lo
    )
    assert direct.filled and not direct.stopped
    assert direct.x2_diag is not None
    assert direct.x2_diag.projected is True
    assert direct.x2_diag.target_level == D(str(lvl))
    assert direct.x2_diag.skip_reason is None
    assert direct.x2_diag.partial_triggered is True
    assert direct.x2_diag.partial_filled_qty == direct.x2_diag.partial_qty
    assert direct.x2_diag.runner_armed is True
    assert direct.x2_diag.runner_exit_reason == "RUNNER_FLOOR"
    assert direct.x2_diag.runner_exit_ref_vwap == D(str(runner_exit_px))
    assert direct.x2_diag.runner_vwap_slippage_bps == D("20")  # (1000 - 998)/1000 * 10000 = 20 bps
    assert direct.resolution_ms == int(raw["time"][i + 12])
    _assert_decimal_parity(fast, direct)


def test_x2_skip_rules_and_cap_partial_cancel_race():
    """Verify X2 skip rules (invalid level, cost cover, leg filter) and partial-pending-at-24H-cap race (never crosses flat)."""
    raw = _std_tape()
    i = 16 * 48
    path = make_v15_path(ASSET, cost=BASE_PROXY_COST)
    tape = make_tape_from_dict(ASSET, raw, quality="SYNTHETIC")

    # 1) SKIP_INVALID_LEVEL: zero-width channel at entry VWAP
    r_inv = run_episode_lifecycle(
        tape, bar_idx=i, side=1, atr_4h=D("20"), exit_spec=X2_SPEC, path=path, ch12_high=D("1000"), ch12_low=D("1000")
    )
    assert r_inv.x2_diag is not None and r_inv.x2_diag.skip_reason == "SKIP_INVALID_LEVEL"

    # 2) SKIP_COST_COVER: level only +10 bps above VWAP (cannot cover 20 bps adverse round-trip)
    r_cost = run_episode_lifecycle(
        tape, bar_idx=i, side=1, atr_4h=D("20"), exit_spec=X2_SPEC, path=path, ch12_high=D("1001"), ch12_low=D("990")
    )
    assert r_cost.x2_diag is not None and r_cost.x2_diag.skip_reason == "SKIP_COST_COVER"

    # 3) SKIP_LEG_FILTER: tiny cash so 50% leg fails ETH min_notional=20 USDT (total qty ~ 0.030 => 30 USDT; half = 15 USDT < 20!)
    r_leg = run_episode_lifecycle(
        tape,
        bar_idx=i,
        side=1,
        atr_4h=D("20"),
        exit_spec=X2_SPEC,
        path=path,
        ch12_high=D("1050"),
        ch12_low=D("950"),
        cash=D("100"),  # budget=1 USDT -> qty ~ 0.033 ETH (~33 USDT), half ~ 16 USDT < 20 USDT min_notional!
    )
    assert r_leg.filled and r_leg.x2_diag is not None and r_leg.x2_diag.skip_reason == "SKIP_LEG_FILTER"

    # 4) Partial-pending-at-24H-cap race: X2 partial triggers at bar i+286 (23h55m close),
    # then 24H cap hits at bar i+287 (24h00m close) while X2 partial is STILL LIVE!
    # Policy MUST cancel X2 partial, submit ONLY uncovered 50%, reconcile after late partial fill or cancel, and NEVER cross flat!
    raw_race = _std_tape()
    k_trig = i + 286  # close = origin + 23h55m
    _set_bar(raw_race, k_trig, 1000.0, 1060.0, 1000.0, 1055.0)
    _set_bar(raw_race, k_trig + 1, 1055.0, 1058.0, 1052.0, 1054.0)  # close = origin + 24h00m (cap!)
    _set_bar(raw_race, k_trig + 2, 1053.0, 1055.0, 1051.0, 1052.0)  # open = origin + 24h00m (partial late-fills here!)
    _set_bar(raw_race, k_trig + 3, 1050.0, 1052.0, 1048.0, 1050.0)  # open = origin + 24h05m (flatten fills uncovered!)
    tape_race = make_tape_from_dict(ASSET, raw_race, quality="SYNTHETIC")
    r_race = run_episode_lifecycle(
        tape_race,
        bar_idx=i,
        side=1,
        atr_4h=D("20"),
        exit_spec=X2_SPEC,
        path=path,
        ch12_high=D("1050"),
        ch12_low=D("950"),
    )
    f_race = price_adaptive_episode_fast(
        tape_race,
        bar_idx=i,
        side=1,
        atr_4h=D("20"),
        exit_spec=X2_SPEC,
        path=path,
        ch12_high=D("1050"),
        ch12_low=D("950"),
    )
    assert r_race.filled and not r_race.stopped and r_race.exit_reason == "TIME"
    assert r_race.x2_diag is not None and r_race.x2_diag.partial_triggered
    _assert_decimal_parity(f_race, r_race)


def test_x3_causal_state_invalidation_and_parity():
    """X3 exits at +4/+8/+12/+16/+20H ONLY when BOTH cumulative and latest-4H move are <= 0."""
    raw = _std_tape()
    i = 16 * 48
    # Signal close C[0] = 1000.
    # At +4H (bar i+47 close): C[+4H] = 1005 (> 1000) -> HOLD!
    _set_bar(raw, i + 47, 1002.0, 1006.0, 1001.0, 1005.0)
    # At +8H (bar i+95 close): C[+8H] = 1001 (cum +1 > 0, latest 4H -4 <= 0) -> ONLY ONE <= 0 -> HOLD!
    _set_bar(raw, i + 95, 1003.0, 1004.0, 1000.0, 1001.0)
    # At +12H (bar i+143 close): C[+12H] = 995 (cum -5 <= 0 AND latest 4H -6 <= 0) -> BOTH <= 0 -> EXIT!
    _set_bar(raw, i + 143, 1000.0, 1001.0, 994.0, 995.0)
    _set_bar(raw, i + 145, 993.0, 996.0, 992.0, 994.0)

    tape = make_tape_from_dict(ASSET, raw, quality="SYNTHETIC")
    path = make_v15_path(ASSET, cost=BASE_PROXY_COST)
    direct = run_episode_lifecycle(tape, bar_idx=i, side=1, atr_4h=D("20"), exit_spec=X3_SPEC, path=path)
    fast = price_adaptive_episode_fast(tape, bar_idx=i, side=1, atr_4h=D("20"), exit_spec=X3_SPEC, path=path)
    assert direct.filled and not direct.stopped
    assert direct.exit_reason == "X3_INVAL_12H"
    assert direct.resolution_ms == int(raw["time"][i + 145])
    assert direct.blocked_slots == 3  # +4H, +8H, +12H
    _assert_decimal_parity(fast, direct)


def test_prefix_invariance_and_l3_flat_skip_exact_parity():
    """Future perturbations past resolution_ms never change outcomes; L3 flat-skip matches full replay bit-for-bit."""
    raw = _std_tape(n_bars=1800)
    i1 = 16 * 48
    i2 = i1 + 6 * 48  # +24H later (well after 4H trade settles)
    _set_bar(raw, i1 + 10, 1000.0, 1010.0, 999.0, 1008.0)
    _set_bar(raw, i2 + 5, 1000.0, 1002.0, 960.0, 965.0)  # stops out trade 2
    tape1 = make_tape_from_dict(ASSET, raw, quality="SYNTHETIC")
    path = make_v15_path(ASSET, cost=BASE_PROXY_COST)

    r1 = run_episode_lifecycle(tape1, bar_idx=i1, side=1, atr_4h=D("20"), exit_spec=X0_4H, path=path)
    # Perturb everything strictly after r1's resolution bar
    raw2 = {k: v.copy() for k, v in raw.items()}
    res_bar = tape1.bar_index_for_open(r1.resolution_ms)
    for col in ("open", "high", "low", "close", "m_open", "m_high", "m_low", "m_close"):
        raw2[col][res_bar + 1 :] = 1500.0
    tape2 = make_tape_from_dict(ASSET, raw2, quality="SYNTHETIC")
    r2 = run_episode_lifecycle(tape2, bar_idx=i1, side=1, atr_4h=D("20"), exit_spec=X0_4H, path=path)
    _assert_decimal_parity(r1, r2)

    # L3 flat-skip vs full-tape vs fast-engine exact parity
    sigs = [
        L3Signal(int(tape1.time[i1]), i1, 1, X0_4H, D("20")),
        L3Signal(int(tape1.time[i1 + 48]), i1 + 48, 1, X0_4H, D("20")),  # displaced by trade 1!
        L3Signal(int(tape1.time[i2]), i2, 1, X0_12H, D("20")),
    ]
    l3_skip = run_l3_account(
        tape1, sigs, path, policy_name="p", start_ms=int(tape1.time[i1]), allow_flat_skip=True, engine="lifecycle"
    )
    l3_full = run_l3_account(
        tape1, sigs, path, policy_name="p", start_ms=int(tape1.time[i1]), allow_flat_skip=False, engine="lifecycle"
    )
    l3_fast = run_l3_account(
        tape1, sigs, path, policy_name="p", start_ms=int(tape1.time[i1]), engine="fast"
    )
    assert l3_skip.metrics == l3_full.metrics
    assert l3_skip.weekly_returns == l3_full.weekly_returns
    assert l3_skip.daily_nav == l3_full.daily_nav
    assert l3_fast.metrics["final_nav"] == l3_full.metrics["final_nav"]
    assert l3_fast.metrics["gross_usdt"] == l3_full.metrics["gross_usdt"]
    assert l3_fast.metrics["fees_usdt"] == l3_full.metrics["fees_usdt"]
    assert l3_fast.metrics["impact_usdt"] == l3_full.metrics["impact_usdt"]
    assert l3_fast.metrics["funding_usdt"] == l3_full.metrics["funding_usdt"]
    assert l3_fast.metrics["displaced_signals"] == l3_full.metrics["displaced_signals"] == 1
    assert l3_fast.metrics["filled_trades"] == l3_full.metrics["filled_trades"] == 2
    assert l3_fast.metrics["max_drawdown"] == pytest.approx(l3_full.metrics["max_drawdown"], abs=1e-12)
    assert l3_fast.weekly_returns == pytest.approx(l3_full.weekly_returns, abs=1e-12)


def test_shared_x0_cache_schema_and_cold_vs_cached_parity(tmp_path):
    """Shared X0 cache builder satisfies full schema, FLAT/NaN/tail invariants, and round-trip .npz parity."""
    raw = _std_tape(n_bars=2400)  # ~8.3 days -> warm-up + multiple 4H clocks + tail
    t0 = int(raw["time"][0])
    # Add realistic price variation so ATR > 0
    for k in range(len(raw["time"])):
        base = 1000.0 + 10.0 * np.sin(k / 30.0)
        _set_bar(raw, k, round(base, 2), round(base + 5.0, 2), round(base - 5.0, 2), round(base, 2))
    # Inject a 1-bar mark gap
    gap_k = 20 * 48 + 5
    for col in ("m_open", "m_high", "m_low", "m_close"):
        raw[col][gap_k] = np.nan

    tape = make_tape_from_dict(ASSET, raw, quality="SYNTHETIC")
    eval_start = t0 + 16 * MS_4H
    grid = build_clock_grid_4h(tape, shift_hours=0, eval_start_ms=eval_start, eval_end_ms=int(tape.time[-1]))
    arrays, stats = build_x0_cache_arrays(tape, grid, parity_sample_count=10)

    validate_x0_cache_arrays(arrays)
    assert stats["parity_checks_passed"] is True
    assert stats["parity_samples_checked"] > 0
    assert stats["mark_gap_clocks"] > 0
    assert stats["unresolved_tail_clocks"] > 0
    assert tuple(arrays["actions"].tolist()) == V15_ACTIONS

    # Cold vs cached .npz round-trip parity
    p = tmp_path / "ETHUSDT_0h.npz"
    np.savez(p, **arrays)
    reloaded = load_shared_x0_npz(p)
    for k in arrays:
        np.testing.assert_array_equal(reloaded[k], arrays[k])


def test_x2_runner_exits_via_x1_tighter_than_floor():
    """When price rallies further after partial TP, X1 trail tightens above entry VWAP and exits runner via RUNNER_X1."""
    raw = _std_tape()
    i = 16 * 48
    atr = D("10")  # trail_dist = 15
    # Entry fills at 1000. Channel [980, 1020] -> target = 1020 (no projection).
    _set_bar(raw, i + 5, 1000.0, 1025.0, 1000.0, 1022.0)  # triggers partial at 1022
    _set_bar(raw, i + 6, 1022.0, 1025.0, 1020.0, 1023.0)
    _set_bar(raw, i + 7, 1024.0, 1045.0, 1024.0, 1040.0)  # partial fills at 1024; close=1040 -> runner_best=1040
    _set_bar(raw, i + 8, 1040.0, 1052.0, 1039.0, 1050.0)  # runner_best=1050 -> x1_thresh=1035 > floor=1000!
    _set_bar(raw, i + 9, 1050.0, 1050.0, 1030.0, 1034.0)  # 1034 <= 1035 -> RUNNER_X1 triggers (above 1000 floor)!
    _set_bar(raw, i + 10, 1034.0, 1035.0, 1032.0, 1033.0)
    _set_bar(raw, i + 11, 1032.0, 1035.0, 1030.0, 1032.0)  # runner exits at open=1032

    tape = make_tape_from_dict(ASSET, raw, quality="SYNTHETIC")
    path = make_v15_path(ASSET, cost=BASE_PROXY_COST)
    direct = run_episode_lifecycle(
        tape, bar_idx=i, side=1, atr_4h=atr, exit_spec=X2_SPEC, path=path, ch12_high=D("1020"), ch12_low=D("980")
    )
    fast = price_adaptive_episode_fast(
        tape, bar_idx=i, side=1, atr_4h=atr, exit_spec=X2_SPEC, path=path, ch12_high=D("1020"), ch12_low=D("980")
    )
    assert direct.x2_diag is not None
    assert direct.x2_diag.projected is False
    assert direct.x2_diag.runner_armed is True
    assert direct.x2_diag.runner_exit_reason == "RUNNER_X1"
    assert direct.x2_diag.runner_exit_ref_vwap == D("1032.0")
    assert direct.resolution_ms == int(raw["time"][i + 11])
    _assert_decimal_parity(fast, direct)


def test_sol_effective_dated_filters_and_paired_adverse_cost():
    """SOL order filter schedule applies effective tick transitions; paired ADVERSE ticket has strictly lower net R."""
    from quant_research.r22.s2_mech_contracts import SOL_TICK_T1_MS, SOL_TICK_T2_MS, SOL_TICK_T3_MS

    path_b = make_v15_path("SOLUSDT", cost=BASE_PROXY_COST)
    path_a = make_v15_path("SOLUSDT", cost=ADVERSE_PROXY_COST)

    # Check tick transitions across SOL_ORDER_FILTER_SCHEDULE
    s1, q1, _, r1 = size_v15_entry(
        asset="SOLUSDT",
        decision_ms=SOL_TICK_T1_MS - MS_4H,  # 2022-01 (0.001 tick)
        perp_close=D("100.000"),
        mark_close=D("100.000"),
        atr_4h=D("1.2345"),
        side=1,
        nav=D("10000"),
        path=path_b,
    )
    s2, q2, _, r2 = size_v15_entry(
        asset="SOLUSDT",
        decision_ms=SOL_TICK_T1_MS + MS_4H,  # 2022-02 (0.01 tick)
        perp_close=D("100.000"),
        mark_close=D("100.000"),
        atr_4h=D("1.2345"),
        side=1,
        nav=D("10000"),
        path=path_b,
    )
    s3, q3, _, r3 = size_v15_entry(
        asset="SOLUSDT",
        decision_ms=SOL_TICK_T2_MS + MS_4H,  # 2022-11 (0.001 tick)
        perp_close=D("100.000"),
        mark_close=D("100.000"),
        atr_4h=D("1.2345"),
        side=1,
        nav=D("10000"),
        path=path_b,
    )
    s4, q4, _, r4 = size_v15_entry(
        asset="SOLUSDT",
        decision_ms=SOL_TICK_T3_MS + MS_4H,  # 2025-12 (0.01 tick)
        perp_close=D("100.000"),
        mark_close=D("100.000"),
        atr_4h=D("1.2345"),
        side=1,
        nav=D("10000"),
        path=path_b,
    )
    assert r1 is None and r2 is None and r3 is None and r4 is None
    assert s1 == D("98.148") and s3 == D("98.148")  # 0.001 tick floor
    assert s2 == D("98.14") and s4 == D("98.14")  # 0.01 tick floor
    assert q1 > ZERO and q2 > ZERO and q3 > ZERO and q4 > ZERO

    # Paired identical-ticket BASE vs ADVERSE on SOL synthetic tape
    raw = _std_tape(asset="SOLUSDT", base_price=100.0, volume=100000.0)
    i = 16 * 48
    tape = make_tape_from_dict("SOLUSDT", raw, quality="SYNTHETIC")
    ticket = (s3, q3)
    rb = run_episode_lifecycle(tape, bar_idx=i, side=1, atr_4h=D("1.2345"), exit_spec=X0_4H, path=path_b, ticket_override=ticket)
    ra = run_episode_lifecycle(tape, bar_idx=i, side=1, atr_4h=D("1.2345"), exit_spec=X0_4H, path=path_a, ticket_override=ticket)
    assert rb.filled and ra.filled
    assert rb.filled_qty == ra.filled_qty
    assert rb.gross_usdt == ra.gross_usdt
    assert ra.net_r < rb.net_r  # Higher impact strictly reduces net R

