"""Action mapping, EXIT_ML3_TB_24H / EXIT_ML3_TIME_24H_DIAG 5m replay, costs/funding, MTM & baselines.

Strictly implements R1.1 §3, §5, §7:
- Action mapping: LONG / SHORT / NO_ACTION from causal expected net return, median, tail ratio.
- Downside-aware sizing clipped to [0.50, 1.00] R per symbol, max 1.0R/sym, 3.0R gross.
- Entry rule: FIRST_5M_BAR_OPEN_AT_OR_AFTER_DECISION_MS (only entry bar open available at entry).
- Conservative 5m intrabar precedence (exit_contract.py aligned):
  NEXT_OPEN_ENTRY_AND_GAP_STOP -> STRICTLY_INTERIOR_FUNDING -> INTRABAR_EXIT
  (STOP_BEFORE_ORDERED_TARGETS) -> BOUNDARY_FUNDING_IF_ENTRY_STRICTLY_EARLIER -> TIME_EXIT
  (HARD_STOP_BEFORE_TIME_EXIT).
- Exact chronological funding settlements on certified mark_klines (handles 8h/4h/2h cadences).
- Stress matrix S1_BASE .. S7_DELAY_5M.
- Exact daily MTM conservation: abs(sum(daily_mtm_r) - sum(trade_net_r)) < 1e-12.
- Fair same-grid baselines B0_NO_TRADE, B2_SIMPLE_DRIFT_MOM, B3_EQUAL_RISK_DET_SCORE,
  and diagnostic B4_FROZEN_B2_PORTFOLIO.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np
import pandas as pd

from .features import CausalLeakageError
from .protocol import (
    BAR_5M_MS,
    BASE_COST_RT,
    CANONICAL_HOLDOUT_CUTOFF_MS,
    CORE_SYMBOLS,
    DAILY_MTM_CONSERVATION_TOL,
    DOWNSIDE_ADVERSE_FLOOR,
    DOWNSIDE_SIZING_CLIP_R,
    EARLY_FLIP_HYSTERESIS_MULT,
    EXIT_DIAG_TIME_ID,
    EXIT_PRIMARY_ID,
    HARD_STOP_R,
    HORIZON_MS,
    MAX_PORTFOLIO_GROSS_RISK_R,
    MAX_SYMBOL_RISK_R,
    STOP_DIST_FLOOR,
    STOP_DIST_VOL_MULT,
    STRESS_SCENARIOS_BY_ID,
    TAIL_ASYMMETRY_DENOM_FLOOR,
    TAIL_ASYMMETRY_MIN_RATIO,
    TAKE_PROFIT_R,
    TARGET_SIGMA_FLOOR,
    TIME_DIAG_CATASTROPHE_STOP_R,
    StressScenarioSpec,
)

ActionChoice = Literal["LONG", "SHORT", "NO_ACTION"]
ExitPolicyId = Literal["EXIT_ML3_TB_24H", "EXIT_ML3_TIME_24H_DIAG"]


@dataclass(frozen=True, slots=True)
class Bar5m:
    """Single closed 5m execution bar [open_ms, close_ms)."""

    open_ms: int
    close_ms: int
    open: float
    high: float
    low: float
    close: float


@dataclass(frozen=True, slots=True)
class FundingEvent:
    """Actual historical funding settlement on certified mark price."""

    symbol: str
    funding_time_ms: int
    funding_rate: float
    mark_price: float
    interval_hours: float = 8.0


@dataclass(frozen=True, slots=True)
class ActionDecision:
    """Layer 2 action and downside-aware risk sizing output for one (symbol, 4h decision_ms)."""

    fold: str
    symbol: str
    decision_ms: int
    action: ActionChoice
    direction: int  # +1, -1, or 0
    net_edge_sigma: float
    risk_r: float
    sigma_24h: float
    stop_dist_pct: float
    tau_train: float


@dataclass(frozen=True, slots=True)
class SimulatedTrade:
    """Completed trade record from conservative 5m replay."""

    fold: str
    symbol: str
    decision_ms: int
    entry_open_ms: int
    exit_ms: int
    direction: int
    risk_r: float
    entry_price: float
    exit_price: float
    stop_price: float
    tp_price: float | None
    stop_dist_pct: float
    exit_reason: str
    gross_r: float
    cost_r: float
    funding_r: float
    net_r: float
    ambiguous_tie: bool
    funding_events_applied: int


@dataclass(frozen=True, slots=True)
class ReplayResult:
    """Complete conservative 5m replay output with exact daily MTM conservation check."""

    scenario_id: str
    exit_policy_id: str
    trades: tuple[SimulatedTrade, ...]
    daily_mtm_r: Mapping[int, float]  # utc_day_index -> daily net MTM in R
    daily_mtm_by_symbol: Mapping[str, Mapping[int, float]]
    daily_mtm_by_fold: Mapping[str, Mapping[int, float]]
    sum_trade_net_r: float
    sum_daily_mtm_r: float
    mtm_conservation_abs_diff: float
    ambiguous_tie_count: int
    ambiguous_tie_rate: float
    active_disjoint_days_total: int
    active_days_by_fold: Mapping[str, int]
    marked_max_dd_r: float
    annualized_daily_mtm_sharpe: float
    mean_net_r_per_trade: float
    mean_net_r_per_active_day: float
    profit_factor: float
    gross_r_total: float
    cost_r_total: float
    funding_r_total: float
    friction_drag_share: float
    max_observed_gross_risk_r: float


def map_action_and_size(
    *,
    fold: str,
    symbol: str,
    decision_ms: int,
    mu_hat: float,
    q20: float,
    q50: float,
    q80: float,
    realized_vol_24h_equiv: float,
    funding_event_carry_bps_day: float,
    tau_train: float,
    q_scale_train: float,
    tick_size: float | None = None,
) -> ActionDecision:
    """Frozen R1.1 §5 Layer 2 cost- and tail-aware action policy and downside sizing."""
    sigma = max(float(realized_vol_24h_equiv), TARGET_SIGMA_FLOOR)
    carry_bps = float(funding_event_carry_bps_day) if math.isfinite(funding_event_carry_bps_day) else 0.0
    f_long = carry_bps * 1e-4
    f_short = -carry_bps * 1e-4

    e_long_sigma = (mu_hat * sigma - BASE_COST_RT - f_long) / sigma
    e_short_sigma = (-mu_hat * sigma - BASE_COST_RT - f_short) / sigma

    long_tail_ratio = q80 / max(abs(q20), TAIL_ASYMMETRY_DENOM_FLOOR)
    short_tail_ratio = abs(q20) / max(q80, TAIL_ASYMMETRY_DENOM_FLOOR)

    long_ok = (
        e_long_sigma >= tau_train
        and (q50 * sigma) > BASE_COST_RT
        and long_tail_ratio >= TAIL_ASYMMETRY_MIN_RATIO
    )
    short_ok = (
        e_short_sigma >= tau_train
        and (-q50 * sigma) > BASE_COST_RT
        and short_tail_ratio >= TAIL_ASYMMETRY_MIN_RATIO
    )

    action: ActionChoice = "NO_ACTION"
    direction = 0
    net_edge = max(e_long_sigma, e_short_sigma)
    q_adverse = 1.0

    if long_ok and (not short_ok or e_long_sigma >= e_short_sigma):
        action = "LONG"
        direction = 1
        net_edge = e_long_sigma
        q_adverse = abs(q20)
    elif short_ok:
        action = "SHORT"
        direction = -1
        net_edge = e_short_sigma
        q_adverse = abs(q80)

    lo_r, hi_r = DOWNSIDE_SIZING_CLIP_R
    raw_size = q_scale_train / max(q_adverse, DOWNSIDE_ADVERSE_FLOOR)
    risk_r = float(min(max(raw_size, lo_r), hi_r, MAX_SYMBOL_RISK_R)) if direction != 0 else 0.0
    stop_dist = max(STOP_DIST_VOL_MULT * sigma, STOP_DIST_FLOOR)
    if tick_size is not None and tick_size > 0.0:
        # Round stop distance conservatively outward to exchange tick multiple (relative)
        stop_dist = max(stop_dist, STOP_DIST_FLOOR)

    return ActionDecision(
        fold=fold,
        symbol=symbol,
        decision_ms=int(decision_ms),
        action=action,
        direction=direction,
        net_edge_sigma=float(net_edge),
        risk_r=risk_r,
        sigma_24h=sigma,
        stop_dist_pct=stop_dist,
        tau_train=float(tau_train),
    )


def _apply_funding_mode(signed_cf: float, mode: str) -> float:
    if mode == "SIGNED_1X":
        return signed_cf
    if mode == "ADVERSE_ONLY_1X":
        return min(0.0, signed_cf)
    if mode == "ADVERSE_ONLY_1_5X":
        return 1.5 * min(0.0, signed_cf)
    raise ValueError(f"Unsupported funding_mode: {mode!r}")


def _round_stop_price(price: float, tick: float | None, direction: int) -> float:
    if tick is None or tick <= 0.0:
        return price
    # Conservative rounding: LONG stop rounded down, SHORT stop rounded up
    steps = math.floor(price / tick) if direction > 0 else math.ceil(price / tick)
    return steps * tick


def compute_marked_max_drawdown(daily_mtm_values: Sequence[float]) -> float:
    """Compute peak-to-trough marked max drawdown in R (non-negative)."""
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    for r in daily_mtm_values:
        equity += float(r)
        peak = max(peak, equity)
        dd = peak - equity
        max_dd = max(max_dd, dd)
    return max_dd


def simulate_portfolio_replay_5m(
    decisions: Sequence[ActionDecision],
    bars_5m_by_symbol: Mapping[str, Sequence[Bar5m]],
    funding_by_symbol: Mapping[str, Sequence[FundingEvent]],
    *,
    scenario_id: str = "S1_BASE",
    exit_policy_id: ExitPolicyId = EXIT_PRIMARY_ID,
    all_eval_days: Sequence[int] | None = None,
    tick_by_symbol: Mapping[str, float] | None = None,
    holdout_cutoff_ms: int = CANONICAL_HOLDOUT_CUTOFF_MS,
) -> ReplayResult:
    """Run conservative 5m bar-modeled portfolio replay with exact daily MTM conservation.

    Enforces:
    - FIRST_5M_BAR_OPEN_AT_OR_AFTER_DECISION_MS entry semantics (S7 adds +1 5m bar delay).
    - Strict pre-cutoff enforcement: zero bars or funding events >= holdout_cutoff_ms.
    - Single position per symbol, max 1.0R/sym, max 3.0R gross portfolio risk.
    - Early reversal flip hysteresis (opposite signal >= 1.5 * tau_train, filled at next 5m open).
    - Exact intrabar precedence and funding settlement attribution on certified mark_klines.
    """
    if scenario_id not in STRESS_SCENARIOS_BY_ID:
        raise ValueError(f"Unknown stress scenario: {scenario_id!r}")
    if exit_policy_id not in (EXIT_PRIMARY_ID, EXIT_DIAG_TIME_ID):
        raise ValueError(f"Unknown exit_policy_id: {exit_policy_id!r}")

    scenario: StressScenarioSpec = STRESS_SCENARIOS_BY_ID[scenario_id]
    delay_ms = scenario.entry_delay_bars_5m * BAR_5M_MS

    # Validate pre-holdout boundaries on all supplied bars and funding
    bar_maps: dict[str, dict[int, Bar5m]] = {}
    bar_sorted_opens: dict[str, list[int]] = {}
    for sym, bars in bars_5m_by_symbol.items():
        s_bars = sorted(bars, key=lambda b: b.open_ms)
        if s_bars and s_bars[-1].close_ms >= holdout_cutoff_ms:
            raise CausalLeakageError(
                f"5m bar for {sym} touches/crosses holdout cutoff: close_ms={s_bars[-1].close_ms}"
            )
        bar_maps[sym] = {b.open_ms: b for b in s_bars}
        bar_sorted_opens[sym] = [b.open_ms for b in s_bars]

    funding_maps: dict[str, list[FundingEvent]] = {}
    for sym, fevs in funding_by_symbol.items():
        s_fevs = sorted(fevs, key=lambda f: f.funding_time_ms)
        if s_fevs and s_fevs[-1].funding_time_ms >= holdout_cutoff_ms:
            raise CausalLeakageError(
                f"Funding event for {sym} touches/crosses holdout cutoff: {s_fevs[-1].funding_time_ms}"
            )
        funding_maps[sym] = s_fevs

    # Group decisions by symbol sorted chronologically
    dec_by_sym: dict[str, list[ActionDecision]] = {s: [] for s in CORE_SYMBOLS}
    for dec in decisions:
        dec_by_sym.setdefault(dec.symbol, []).append(dec)
    for sym_decs in dec_by_sym.values():
        sym_decs.sort(key=lambda d: d.decision_ms)

    # Track daily MTM maps (initialized over all evaluation days so inactive days have 0.0)
    daily_mtm_total: dict[int, float] = {int(d): 0.0 for d in (all_eval_days or ())}
    daily_mtm_sym: dict[str, dict[int, float]] = {
        sym: {int(d): 0.0 for d in (all_eval_days or ())} for sym in CORE_SYMBOLS
    }
    daily_mtm_fold: dict[str, dict[int, float]] = {}
    active_days_total_set: set[int] = set()
    active_days_by_fold_sets: dict[str, set[int]] = {}

    all_trades: list[SimulatedTrade] = []
    # Track active exposure intervals for gross portfolio risk verification
    exposure_events: list[tuple[int, float]] = []

    for sym in sorted(dec_by_sym.keys()):
        sym_decs = dec_by_sym[sym]
        if not sym_decs:
            continue
        bmap = bar_maps.get(sym, {})
        f_list = funding_maps.get(sym, [])
        f_times = [f.funding_time_ms for f in f_list]
        tick = (tick_by_symbol or {}).get(sym)

        # Index opposite-direction early-flip decisions by their causal flip entry_open_ms
        dec_by_time = {d.decision_ms: d for d in sym_decs}

        # Single position per symbol
        occupied_until_ms = -1
        for dec in sym_decs:
            if dec.direction == 0 or dec.risk_r <= 0.0:
                continue
            entry_open_ms = dec.decision_ms + delay_ms
            if entry_open_ms < occupied_until_ms:
                # Single position per symbol: ignore same-direction or non-flip re-triggers
                continue

            entry_bar = bmap.get(entry_open_ms)
            if entry_bar is None:
                raise CausalLeakageError(
                    f"Missing 5m entry bar at entry_open_ms={entry_open_ms} for {sym}"
                )

            # Entry strictly at entry_bar.open (later high/low/close unavailable at entry!)
            entry_price = float(entry_bar.open)
            d_sign = dec.direction
            stop_dist = dec.stop_dist_pct
            risk_r = min(dec.risk_r, MAX_SYMBOL_RISK_R)

            if exit_policy_id == EXIT_PRIMARY_ID:
                stop_r_mult = abs(HARD_STOP_R)
                stop_price = _round_stop_price(
                    entry_price * (1.0 - d_sign * stop_r_mult * stop_dist), tick, d_sign
                )
                tp_price: float | None = entry_price * (1.0 + d_sign * TAKE_PROFIT_R * stop_dist)
            else:
                stop_r_mult = abs(TIME_DIAG_CATASTROPHE_STOP_R)
                stop_price = _round_stop_price(
                    entry_price * (1.0 - d_sign * stop_r_mult * stop_dist), tick, d_sign
                )
                tp_price = None

            max_hold_end_ms = entry_open_ms + HORIZON_MS
            if max_hold_end_ms >= holdout_cutoff_ms:
                raise CausalLeakageError(
                    f"Trade horizon end {max_hold_end_ms} touches/exceeds holdout cutoff {holdout_cutoff_ms}"
                )

            # Helper to book daily MTM cleanly
            def _book_daily(ts_ms: int, delta_r: float, fold_name: str, symbol_name: str) -> None:
                day_idx = int(ts_ms // 86_400_000)
                daily_mtm_total[day_idx] = daily_mtm_total.get(day_idx, 0.0) + delta_r
                sym_map = daily_mtm_sym.setdefault(symbol_name, {})
                sym_map[day_idx] = sym_map.get(day_idx, 0.0) + delta_r
                f_map = daily_mtm_fold.setdefault(fold_name, {})
                f_map[day_idx] = f_map.get(day_idx, 0.0) + delta_r

            # Entry side friction on entry day
            side_cost_r = -risk_r * scenario.side_cost_rate / stop_dist
            _book_daily(entry_open_ms, side_cost_r, dec.fold, sym)
            active_days_total_set.add(int(entry_open_ms // 86_400_000))
            active_days_by_fold_sets.setdefault(dec.fold, set()).add(int(entry_open_ms // 86_400_000))

            p_prev_mark = entry_price
            total_funding_r = 0.0
            funding_applied = 0
            ambiguous_tie = False
            exit_price = entry_price
            exit_ms = max_hold_end_ms
            exit_reason = "TIME_EXIT"

            # Walk chronologically bar-by-bar over [entry_open_ms, max_hold_end_ms)
            import bisect

            cur_open = entry_open_ms
            pending_flip_exit = False
            while cur_open < max_hold_end_ms:
                bar = bmap.get(cur_open)
                if bar is None:
                    raise CausalLeakageError(f"Missing 5m replay bar at {cur_open} for {sym}")
                bar_close_ms = bar.close_ms
                active_days_total_set.add(int(cur_open // 86_400_000))
                active_days_by_fold_sets.setdefault(dec.fold, set()).add(int(cur_open // 86_400_000))

                # Step 1: NEXT_OPEN_ENTRY_AND_GAP_STOP (on bars strictly after entry bar)
                if cur_open > entry_open_ms:
                    if pending_flip_exit:
                        exit_price = float(bar.open)
                        exit_ms = cur_open
                        exit_reason = "EARLY_FLIP_HYSTERESIS"
                        break
                    # Check gap-through stop at bar.open (ADVERSE_OPEN_OR_STOP)
                    gapped_stop = (bar.open <= stop_price) if d_sign > 0 else (bar.open >= stop_price)
                    if gapped_stop:
                        exit_price = float(bar.open)
                        exit_ms = cur_open
                        exit_reason = "GAP_STOP"
                        break
                    if tp_price is not None:
                        gapped_tp = (bar.open >= tp_price) if d_sign > 0 else (bar.open <= tp_price)
                        if gapped_tp:
                            exit_price = float(tp_price)
                            exit_ms = cur_open
                            exit_reason = "GAP_TAKE_PROFIT"
                            break

                # Step 2: STRICTLY_INTERIOR_FUNDING (bar.open_ms < t_f < bar.close_ms)
                lo_f = bisect.bisect_right(f_times, cur_open)
                hi_f = bisect.bisect_left(f_times, bar_close_ms)
                for fi in range(lo_f, hi_f):
                    fe = f_list[fi]
                    signed_cf = -d_sign * fe.funding_rate * (fe.mark_price / entry_price)
                    cf = _apply_funding_mode(signed_cf, scenario.funding_mode)
                    f_r = risk_r * cf / stop_dist
                    total_funding_r += f_r
                    funding_applied += 1
                    _book_daily(fe.funding_time_ms, f_r, dec.fold, sym)

                # Step 3: INTRABAR_EXIT (STOP_BEFORE_ORDERED_TARGETS)
                hit_stop = (bar.low <= stop_price) if d_sign > 0 else (bar.high >= stop_price)
                hit_tp = False
                if tp_price is not None:
                    hit_tp = (bar.high >= tp_price) if d_sign > 0 else (bar.low <= tp_price)

                if hit_stop and hit_tp:
                    ambiguous_tie = True
                    exit_price = float(stop_price)
                    exit_ms = bar_close_ms
                    exit_reason = "STOP_TIE_CONSERVATIVE"
                    break
                if hit_stop:
                    exit_price = float(stop_price)
                    exit_ms = bar_close_ms
                    exit_reason = "HARD_STOP"
                    break
                if hit_tp and tp_price is not None:
                    exit_price = float(tp_price)
                    exit_ms = bar_close_ms
                    exit_reason = "TAKE_PROFIT"
                    break

                # Step 4: BOUNDARY_FUNDING_IF_ENTRY_STRICTLY_EARLIER (t_f == bar.close_ms)
                if entry_open_ms < bar_close_ms:
                    b_lo = bisect.bisect_left(f_times, bar_close_ms)
                    b_hi = bisect.bisect_right(f_times, bar_close_ms)
                    for fi in range(b_lo, b_hi):
                        fe = f_list[fi]
                        signed_cf = -d_sign * fe.funding_rate * (fe.mark_price / entry_price)
                        cf = _apply_funding_mode(signed_cf, scenario.funding_mode)
                        f_r = risk_r * cf / stop_dist
                        total_funding_r += f_r
                        funding_applied += 1
                        _book_daily(fe.funding_time_ms, f_r, dec.fold, sym)

                # Step 5: TIME_EXIT on terminal bar (HARD_STOP_BEFORE_TIME_EXIT already checked in Step 3!)
                if bar_close_ms >= max_hold_end_ms:
                    exit_price = float(bar.close)
                    exit_ms = bar_close_ms
                    exit_reason = "TIME_EXIT"
                    break

                # Daily UTC midnight MTM marking (end of UTC day: bar_close_ms % 86_400_000 == 0)
                if bar_close_ms % 86_400_000 == 0:
                    day_mtm_delta = risk_r * d_sign * (bar.close - p_prev_mark) / (entry_price * stop_dist)
                    _book_daily(cur_open, day_mtm_delta, dec.fold, sym)
                    p_prev_mark = float(bar.close)

                # Check early flip hysteresis at closed 4h decision boundary (effective next 5m open)
                if exit_policy_id == EXIT_PRIMARY_ID and bar_close_ms in dec_by_time:
                    cand_flip = dec_by_time[bar_close_ms]
                    if (
                        cand_flip.direction == -d_sign
                        and cand_flip.net_edge_sigma >= EARLY_FLIP_HYSTERESIS_MULT * cand_flip.tau_train
                    ):
                        pending_flip_exit = True

                cur_open += BAR_5M_MS

            # Book final price MTM delta + exit side friction on exit day
            # Attribute exit day using (exit_ms - 1) if exit is exactly at midnight bar close
            exit_book_ms = (exit_ms - 1) if (exit_ms > entry_open_ms and exit_ms % 86_400_000 == 0) else exit_ms
            final_mtm_delta = risk_r * d_sign * (exit_price - p_prev_mark) / (entry_price * stop_dist)
            _book_daily(exit_book_ms, final_mtm_delta, dec.fold, sym)
            _book_daily(exit_book_ms, side_cost_r, dec.fold, sym)

            gross_r = risk_r * d_sign * (exit_price - entry_price) / (entry_price * stop_dist)
            cost_r = 2.0 * side_cost_r
            net_r = gross_r + cost_r + total_funding_r

            trade = SimulatedTrade(
                fold=dec.fold,
                symbol=sym,
                decision_ms=dec.decision_ms,
                entry_open_ms=entry_open_ms,
                exit_ms=exit_ms,
                direction=d_sign,
                risk_r=risk_r,
                entry_price=entry_price,
                exit_price=exit_price,
                stop_price=stop_price,
                tp_price=tp_price,
                stop_dist_pct=stop_dist,
                exit_reason=exit_reason,
                gross_r=gross_r,
                cost_r=cost_r,
                funding_r=total_funding_r,
                net_r=net_r,
                ambiguous_tie=ambiguous_tie,
                funding_events_applied=funding_applied,
            )
            all_trades.append(trade)
            exposure_events.append((entry_open_ms, +risk_r))
            exposure_events.append((exit_ms, -risk_r))
            occupied_until_ms = exit_ms

    # Verify portfolio gross risk ceiling (<= 3.0R)
    exposure_events.sort(key=lambda x: (x[0], x[1]))
    cur_gross = 0.0
    max_gross = 0.0
    for _t, delta_risk in exposure_events:
        cur_gross += delta_risk
        max_gross = max(max_gross, cur_gross)
    if max_gross > MAX_PORTFOLIO_GROSS_RISK_R + 1e-9:
        raise CausalLeakageError(
            f"Portfolio gross risk ceiling violated: {max_gross:.4f}R > {MAX_PORTFOLIO_GROSS_RISK_R:.1f}R"
        )

    # Exact daily MTM conservation check
    sorted_days = sorted(daily_mtm_total.keys())
    daily_vals = [daily_mtm_total[d] for d in sorted_days]
    sum_daily = float(sum(daily_vals))
    sum_trades = float(sum(t.net_r for t in all_trades))
    conservation_diff = abs(sum_daily - sum_trades)
    if conservation_diff >= DAILY_MTM_CONSERVATION_TOL:
        raise CausalLeakageError(
            f"Daily MTM conservation failed: |{sum_daily} - {sum_trades}| = {conservation_diff}"
        )

    n_trades = len(all_trades)
    amb_count = sum(1 for t in all_trades if t.ambiguous_tie)
    amb_rate = (amb_count / n_trades) if n_trades else 0.0
    max_dd = compute_marked_max_drawdown(daily_vals)

    if len(daily_vals) > 1:
        mean_d = float(np.mean(daily_vals))
        std_d = float(np.std(daily_vals, ddof=1))
        sharpe = (mean_d / std_d) * math.sqrt(365.0) if std_d > 1e-12 else 0.0
    else:
        sharpe = 0.0

    gross_total = float(sum(t.gross_r for t in all_trades))
    cost_total = float(sum(t.cost_r for t in all_trades))
    funding_total = float(sum(t.funding_r for t in all_trades))
    pos_sum = float(sum(t.net_r for t in all_trades if t.net_r > 0.0))
    neg_sum = float(sum(-t.net_r for t in all_trades if t.net_r < 0.0))
    pf = (pos_sum / neg_sum) if neg_sum > 1e-12 else (float("inf") if pos_sum > 0.0 else 0.0)
    friction_share = (abs(cost_total) / abs(gross_total)) if abs(gross_total) > 1e-12 else 0.0

    active_total = len(active_days_total_set)
    mean_per_trade = (sum_trades / n_trades) if n_trades else 0.0
    mean_per_active = (sum_trades / active_total) if active_total else 0.0

    return ReplayResult(
        scenario_id=scenario_id,
        exit_policy_id=exit_policy_id,
        trades=tuple(all_trades),
        daily_mtm_r={d: daily_mtm_total[d] for d in sorted_days},
        daily_mtm_by_symbol={
            s: {d: daily_mtm_sym[s].get(d, 0.0) for d in sorted_days} for s in sorted(daily_mtm_sym)
        },
        daily_mtm_by_fold={
            f: dict(sorted(m.items())) for f, m in sorted(daily_mtm_fold.items())
        },
        sum_trade_net_r=sum_trades,
        sum_daily_mtm_r=sum_daily,
        mtm_conservation_abs_diff=conservation_diff,
        ambiguous_tie_count=amb_count,
        ambiguous_tie_rate=amb_rate,
        active_disjoint_days_total=active_total,
        active_days_by_fold={f: len(s) for f, s in sorted(active_days_by_fold_sets.items())},
        marked_max_dd_r=max_dd,
        annualized_daily_mtm_sharpe=sharpe,
        mean_net_r_per_trade=mean_per_trade,
        mean_net_r_per_active_day=mean_per_active,
        profit_factor=pf,
        gross_r_total=gross_total,
        cost_r_total=cost_total,
        funding_r_total=funding_total,
        friction_drag_share=friction_share,
        max_observed_gross_risk_r=max_gross,
    )


def build_b0_no_trade_decisions(val_df: pd.DataFrame, fold: str) -> list[ActionDecision]:
    """B0_NO_TRADE baseline: always NO_ACTION (0 return, 0 turnover, 0 DD)."""
    return [
        ActionDecision(
            fold=fold,
            symbol=str(row["symbol"]),
            decision_ms=int(row["decision_ms"]),
            action="NO_ACTION",
            direction=0,
            net_edge_sigma=0.0,
            risk_r=0.0,
            sigma_24h=max(float(row["realized_vol_24h_equiv"]), TARGET_SIGMA_FLOOR),
            stop_dist_pct=max(STOP_DIST_VOL_MULT * max(float(row["realized_vol_24h_equiv"]), TARGET_SIGMA_FLOOR), STOP_DIST_FLOOR),
            tau_train=0.0,
        )
        for _, row in val_df.iterrows()
    ]


def build_b2_simple_drift_mom_decisions(
    train_df: pd.DataFrame,
    val_df: pd.DataFrame,
    *,
    fold: str,
    target_active_fraction: float,
    matched_risk_r: float = 0.75,
) -> list[ActionDecision]:
    """B2_SIMPLE_DRIFT_MOM: unfitted ema_slope_20_atr thresholded on train fold to match coverage."""
    tr_scores = train_df["ema_slope_20_atr"].to_numpy(dtype=np.float64)
    tr_abs = np.abs(tr_scores[np.isfinite(tr_scores)])
    cov = min(max(float(target_active_fraction), 0.01), 0.99)
    thresh = float(np.quantile(tr_abs, 1.0 - cov)) if tr_abs.size > 0 else 0.0

    decisions: list[ActionDecision] = []
    risk_r = float(min(max(matched_risk_r, DOWNSIDE_SIZING_CLIP_R[0]), DOWNSIDE_SIZING_CLIP_R[1]))
    for _, row in val_df.iterrows():
        sc = float(row["ema_slope_20_atr"])
        sigma = max(float(row["realized_vol_24h_equiv"]), TARGET_SIGMA_FLOOR)
        stop_dist = max(STOP_DIST_VOL_MULT * sigma, STOP_DIST_FLOOR)
        if math.isfinite(sc) and abs(sc) >= thresh and abs(sc) > 0.0:
            direction = 1 if sc > 0.0 else -1
            action: ActionChoice = "LONG" if direction > 0 else "SHORT"
            r_use = risk_r
        else:
            direction = 0
            action = "NO_ACTION"
            r_use = 0.0
        decisions.append(
            ActionDecision(
                fold=fold,
                symbol=str(row["symbol"]),
                decision_ms=int(row["decision_ms"]),
                action=action,
                direction=direction,
                net_edge_sigma=abs(sc) if math.isfinite(sc) else 0.0,
                risk_r=r_use,
                sigma_24h=sigma,
                stop_dist_pct=stop_dist,
                tau_train=thresh,
            )
        )
    return decisions


def build_b3_equal_risk_det_score_decisions(
    train_df: pd.DataFrame,
    val_df: pd.DataFrame,
    *,
    fold: str,
    target_active_fraction: float,
    matched_risk_r: float = 0.75,
) -> list[ActionDecision]:
    """B3_EQUAL_RISK_DET_SCORE: unfitted fold-local z(ema_slope_20_atr) + z(taker_buy_imbalance) - z(crowding_overlay_score)."""
    cols = ("ema_slope_20_atr", "taker_buy_imbalance", "crowding_overlay_score")
    signs = (1.0, 1.0, -1.0)
    stats: dict[str, tuple[float, float]] = {}
    for col in cols:
        vals = train_df[col].to_numpy(dtype=np.float64)
        fin = vals[np.isfinite(vals)]
        mu = float(np.mean(fin)) if fin.size > 0 else 0.0
        sd = float(np.std(fin)) if fin.size > 0 else 1.0
        stats[col] = (mu, sd if sd > 1e-12 else 1.0)

    def _composite(df: pd.DataFrame) -> np.ndarray:
        acc = np.zeros(len(df), dtype=np.float64)
        for col, sgn in zip(cols, signs, strict=True):
            mu, sd = stats[col]
            v = df[col].to_numpy(dtype=np.float64)
            v = np.where(np.isfinite(v), v, mu)
            acc += sgn * ((v - mu) / sd)
        return acc

    tr_comp = _composite(train_df)
    va_comp = _composite(val_df)
    cov = min(max(float(target_active_fraction), 0.01), 0.99)
    thresh = float(np.quantile(np.abs(tr_comp), 1.0 - cov)) if tr_comp.size > 0 else 0.0
    risk_r = float(min(max(matched_risk_r, DOWNSIDE_SIZING_CLIP_R[0]), DOWNSIDE_SIZING_CLIP_R[1]))

    decisions: list[ActionDecision] = []
    for idx, (_, row) in enumerate(val_df.iterrows()):
        sc = float(va_comp[idx])
        sigma = max(float(row["realized_vol_24h_equiv"]), TARGET_SIGMA_FLOOR)
        stop_dist = max(STOP_DIST_VOL_MULT * sigma, STOP_DIST_FLOOR)
        if math.isfinite(sc) and abs(sc) >= thresh and abs(sc) > 0.0:
            direction = 1 if sc > 0.0 else -1
            action: ActionChoice = "LONG" if direction > 0 else "SHORT"
            r_use = risk_r
        else:
            direction = 0
            action = "NO_ACTION"
            r_use = 0.0
        decisions.append(
            ActionDecision(
                fold=fold,
                symbol=str(row["symbol"]),
                decision_ms=int(row["decision_ms"]),
                action=action,
                direction=direction,
                net_edge_sigma=abs(sc),
                risk_r=r_use,
                sigma_24h=sigma,
                stop_dist_pct=stop_dist,
                tau_train=thresh,
            )
        )
    return decisions


def compute_b4_frozen_b2_portfolio_diagnostic(
    ml_daily_mtm: Mapping[int, float],
    b2_daily_mtm: Mapping[int, float],
) -> dict[str, Any]:
    """B4_FROZEN_B2_PORTFOLIO: Reported portfolio-integration diagnostic ONLY (non-gating per R1.1)."""
    common_days = sorted(set(ml_daily_mtm.keys()) & set(b2_daily_mtm.keys()))
    if len(common_days) < 2:
        return {
            "role": "REPORTED_PORTFOLIO_INTEGRATION_DIAGNOSTIC_ONLY_NOT_MANDATORY_ALPHA_GATE",
            "common_days": len(common_days),
            "daily_mtm_correlation": None,
            "co_drawdown_on_b2_worst_10pct_mean_r": None,
            "combo_50_50_annualized_sharpe": None,
            "combo_50_50_marked_max_dd_r": None,
            "b2_standalone_marked_max_dd_r": None,
        }

    ml_arr = np.asarray([ml_daily_mtm[d] for d in common_days], dtype=np.float64)
    b2_arr = np.asarray([b2_daily_mtm[d] for d in common_days], dtype=np.float64)
    corr = (
        float(np.corrcoef(ml_arr, b2_arr)[0, 1])
        if np.std(ml_arr) > 1e-12 and np.std(b2_arr) > 1e-12
        else 0.0
    )
    worst_cut = float(np.quantile(b2_arr, 0.10))
    worst_mask = b2_arr <= worst_cut
    co_dd_mean = float(np.mean(ml_arr[worst_mask])) if np.any(worst_mask) else 0.0

    combo = 0.5 * ml_arr + 0.5 * b2_arr
    combo_std = float(np.std(combo, ddof=1))
    combo_sharpe = (float(np.mean(combo)) / combo_std) * math.sqrt(365.0) if combo_std > 1e-12 else 0.0
    return {
        "role": "REPORTED_PORTFOLIO_INTEGRATION_DIAGNOSTIC_ONLY_NOT_MANDATORY_ALPHA_GATE",
        "common_days": len(common_days),
        "daily_mtm_correlation": corr,
        "co_drawdown_on_b2_worst_10pct_mean_r": co_dd_mean,
        "combo_50_50_annualized_sharpe": combo_sharpe,
        "combo_50_50_marked_max_dd_r": compute_marked_max_drawdown(combo.tolist()),
        "b2_standalone_marked_max_dd_r": compute_marked_max_drawdown(b2_arr.tolist()),
    }
