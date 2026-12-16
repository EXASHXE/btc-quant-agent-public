"""Exit-free path metrics, V1.5 sizing, stopped baseline proxies, 19-shift nulls, and attribution."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import numpy as np

from .._common import ZERO, D, ResearchError, exact
from .replay_adapter import (
    ExecutionCostSpec,
    apply_effective_order_filter,
    quantize_lot_down,
)
from .s2_h6_data import HOUR as MS_1H
from .s2_mech_contracts import (
    MECH_BASE_TERMS,
    MECH_ORDER_FILTER_SCHEDULES,
    OOS_FOLD_YEARS,
    MechClockRow,
)
from .s2_v15_path_contracts import (
    BASE_COST,
    BLOCK_MS_PRIMARY,
    BLOCK_MS_WIDE,
    CLOCKS_PER_DAY,
    MS_5M,
    OUTAGE_BARS,
    PATH_HORIZONS_HOURS,
    PRIMARY_COST,
    SHIFT_DAYS,
    STOP_BASELINE_HORIZONS,
    V15_CAPACITY_FRACTION,
    V15_INITIAL_CAPITAL,
    V15_MAX_LEVERAGE,
    V15_RISK_FRACTION,
    V15_STOP_ATR_MULT,
    V15_WIDE_STOP_ATR_MULT,
    AssetInputs,
    PathStreamSpec,
)


@dataclass(frozen=True, slots=True)
class PathOrderSizing:
    """V1.5 order sizing, effective filters, margin feasibility, and entry bar fill result."""

    feasible: bool
    status: str  # "FILLED", "PARTIAL", "NONFILL", "INFEASIBLE"
    reason: str
    stop_px: Decimal | None
    planned_qty: Decimal
    filled_qty: Decimal
    budget: Decimal
    scale_r: float  # float(filled_qty / budget), converting price diff to exact R units


@exact
def _dec_from_float(x: float) -> Decimal:
    return D(str(float(x)))


@exact
def size_v15_order(
    *,
    asset: str,
    decision_ms: int,
    side: int,
    perp_close: Decimal,
    mark_close: Decimal | None,
    atr_4h: Decimal | None,
    prior_bar_volume: float,
    entry_bar_volume: float,
    stop_atr_mult: Decimal = V15_STOP_ATR_MULT,
    capital: Decimal = V15_INITIAL_CAPITAL,
    risk_fraction: Decimal = V15_RISK_FRACTION,
    max_leverage: Decimal = V15_MAX_LEVERAGE,
    sizing_cost: ExecutionCostSpec = BASE_COST,
    capacity_fraction: Decimal = V15_CAPACITY_FRACTION,
) -> PathOrderSizing:
    """Compute standardized V1.5 order sizing and entry feasibility for one clock and side."""
    if side not in (-1, 1):
        raise ResearchError(f"Expected side in (-1, 1), got {side}")
    budget = capital * risk_fraction
    if mark_close is None or mark_close <= ZERO or atr_4h is None or atr_4h <= ZERO:
        return PathOrderSizing(
            feasible=False,
            status="INFEASIBLE",
            reason="MISSING_MARK_OR_ATR",
            stop_px=None,
            planned_qty=ZERO,
            filled_qty=ZERO,
            budget=budget,
            scale_r=0.0,
        )

    raw_stop = perp_close - Decimal(side) * stop_atr_mult * atr_4h
    if raw_stop <= ZERO:
        return PathOrderSizing(
            feasible=False,
            status="INFEASIBLE",
            reason="NONPOSITIVE_STOP",
            stop_px=None,
            planned_qty=ZERO,
            filled_qty=ZERO,
            budget=budget,
            scale_r=0.0,
        )

    schedule = MECH_ORDER_FILTER_SCHEDULES[asset]
    terms = MECH_BASE_TERMS[asset]
    eff = schedule.resolve(decision_ms)
    execution = sizing_cost.to_lifecycle_execution()

    stop_px, _ = apply_effective_order_filter(
        instrument=asset,
        ts_ms=decision_ms,
        raw_stop=raw_stop,
        raw_qty=eff.lot_step,
        ref_price=perp_close,
        side=side,
        base_terms=terms,
        schedule=schedule,
    )
    quote, _ = execution.quote(perp_close, side)
    if (mark_close - stop_px) * side <= ZERO or quote == stop_px:
        return PathOrderSizing(
            feasible=False,
            status="INFEASIBLE",
            reason="INVALID_STOP_SIDE",
            stop_px=stop_px,
            planned_qty=ZERO,
            filled_qty=ZERO,
            budget=budget,
            scale_r=0.0,
        )

    raw_qty = min(
        budget / abs(quote - stop_px),
        capital * max_leverage / mark_close,
    )
    stop_px, planned_qty = apply_effective_order_filter(
        instrument=asset,
        ts_ms=decision_ms,
        raw_stop=raw_stop,
        raw_qty=raw_qty,
        ref_price=perp_close,
        side=side,
        base_terms=terms,
        schedule=schedule,
    )
    if planned_qty <= ZERO:
        return PathOrderSizing(
            feasible=False,
            status="INFEASIBLE",
            reason="FILTER",
            stop_px=stop_px,
            planned_qty=ZERO,
            filled_qty=ZERO,
            budget=budget,
            scale_r=0.0,
        )

    # Margin feasibility check matching lifecycle._Account.submit
    mark_quote, mark_fee = execution.quote(mark_close, side)
    required_per_coin = mark_close * terms.initial + abs(mark_quote - mark_close) + mark_fee
    if planned_qty * required_per_coin > capital:
        return PathOrderSizing(
            feasible=False,
            status="INFEASIBLE",
            reason="MARGIN",
            stop_px=stop_px,
            planned_qty=planned_qty,
            filled_qty=ZERO,
            budget=budget,
            scale_r=0.0,
        )

    # First eligible entry bar tradability + shared 10% prior-completed-bar volume budget
    if entry_bar_volume <= 0.0 or prior_bar_volume <= 0.0:
        return PathOrderSizing(
            feasible=True,
            status="NONFILL",
            reason="ZERO_VOLUME",
            stop_px=stop_px,
            planned_qty=planned_qty,
            filled_qty=ZERO,
            budget=budget,
            scale_r=0.0,
        )

    cap_qty = quantize_lot_down(
        capacity_fraction * _dec_from_float(prior_bar_volume), eff.lot_step
    )
    filled_qty = min(planned_qty, cap_qty)
    if filled_qty <= ZERO:
        return PathOrderSizing(
            feasible=True,
            status="NONFILL",
            reason="CAPACITY_ZERO",
            stop_px=stop_px,
            planned_qty=planned_qty,
            filled_qty=ZERO,
            budget=budget,
            scale_r=0.0,
        )

    status = "PARTIAL" if filled_qty < planned_qty else "FILLED"
    return PathOrderSizing(
        feasible=True,
        status=status,
        reason="OK",
        stop_px=stop_px,
        planned_qty=planned_qty,
        filled_qty=filled_qty,
        budget=budget,
        scale_r=float(filled_qty / budget),
    )


def net_trade_r(
    side: int,
    scale_r: float,
    entry_price: float,
    exit_price: float,
    funding_r: float,
    cost: ExecutionCostSpec,
) -> float:
    """Exact R-unit net return matching ``lifecycle.Execution.quote`` friction plus signed funding."""
    if scale_r == 0.0:
        return 0.0
    impact = float(cost.total_impact_bps) / 10_000.0
    fee_rate = float(cost.taker_fee_bps) / 10_000.0
    px_in = entry_price * (1.0 + side * impact)
    px_out = exit_price * (1.0 - side * impact)
    fee_in = px_in * fee_rate
    fee_out = px_out * fee_rate
    return scale_r * (side * (px_out - px_in) - fee_in - fee_out) + funding_r


@dataclass(frozen=True)
class AssetPathTable:
    """Precomputed unstopped & stopped path arrays for both sides across all OOS clocks."""

    asset: str
    stop_atr_mult: Decimal
    allow_perp_mark_fallback: bool
    times: np.ndarray  # int64 (N,)
    years: np.ndarray  # int64 (N,)
    valid: np.ndarray  # bool (N,)
    mark_gap_overlap: np.ndarray  # bool (N,)
    feasible: np.ndarray  # bool (N, 2)
    filled: np.ndarray  # bool (N, 2)
    partial_fill: np.ndarray  # bool (N, 2)
    nonfill: np.ndarray  # bool (N, 2)
    scale_r: np.ndarray  # float64 (N, 2)
    stop_px: np.ndarray  # float64 (N, 2)
    drift_d: np.ndarray  # float64 (N, 2, H)
    mfe_f: np.ndarray  # float64 (N, 2, H)
    mae_a: np.ndarray  # float64 (N, 2, H)
    t_mfe_h: np.ndarray  # float64 (N, 2, H)
    t_mae_h: np.ndarray  # float64 (N, 2, H)
    stopped: np.ndarray  # bool (N, 2, H)
    t_stop_h: np.ndarray  # float64 (N, 2, H)
    funding_r: np.ndarray  # float64 (N, 2, H)
    net_adv: np.ndarray  # float64 (N, 2, H)
    net_base: np.ndarray  # float64 (N, 2, H)
    stopped_adv: np.ndarray  # float64 (N, 2, 2) for STOP_BASELINE_HORIZONS (12, 24)
    stopped_base: np.ndarray  # float64 (N, 2, 2)


def _find_tradable_exit_index(
    volume: np.ndarray,
    nominal_idx: int,
    *,
    outage_bars: int = OUTAGE_BARS,
) -> int:
    limit = min(len(volume) - 1, nominal_idx + outage_bars)
    for k in range(nominal_idx, limit + 1):
        if volume[k] > 0.0:
            return k
    raise ResearchError(f"Exit outage beyond {outage_bars}-bar allowance at index {nominal_idx}")


def precompute_asset_path_table(
    inputs: AssetInputs,
    *,
    stop_atr_mult: Decimal = V15_STOP_ATR_MULT,
    allow_perp_mark_fallback: bool = False,
) -> AssetPathTable:
    """Compute exact unstopped path metrics and stopped baseline proxies across all OOS clocks."""
    tape = inputs.tape
    time_arr = np.asarray(tape["time"], dtype=np.int64)
    open_arr = np.asarray(tape["open"], dtype=np.float64)
    high_arr = np.asarray(tape["high"], dtype=np.float64)
    low_arr = np.asarray(tape["low"], dtype=np.float64)
    close_arr = np.asarray(tape["close"], dtype=np.float64)
    vol_arr = np.asarray(tape["volume"], dtype=np.float64)
    m_open = np.asarray(tape["m_open"], dtype=np.float64)
    m_high = np.asarray(tape["m_high"], dtype=np.float64)
    m_low = np.asarray(tape["m_low"], dtype=np.float64)
    m_close = np.asarray(tape["m_close"], dtype=np.float64)
    ft_arr = np.asarray(tape["ft"], dtype=np.int64)
    fr_arr = np.asarray(tape["f_funding_rate"], dtype=np.float64)

    marked = (
        np.isfinite(m_open)
        & np.isfinite(m_high)
        & np.isfinite(m_low)
        & np.isfinite(m_close)
    )
    t0 = int(time_arr[0])

    n = len(inputs.oos_times)
    nh = len(PATH_HORIZONS_HOURS)
    nb = len(STOP_BASELINE_HORIZONS)
    baseline_h_indices = tuple(PATH_HORIZONS_HOURS.index(h) for h in STOP_BASELINE_HORIZONS)

    valid = np.ones(n, dtype=bool)
    mark_gap_overlap = np.zeros(n, dtype=bool)
    feasible = np.zeros((n, 2), dtype=bool)
    filled = np.zeros((n, 2), dtype=bool)
    partial_fill = np.zeros((n, 2), dtype=bool)
    nonfill = np.zeros((n, 2), dtype=bool)
    scale_r_arr = np.zeros((n, 2), dtype=np.float64)
    stop_px_arr = np.full((n, 2), np.nan, dtype=np.float64)

    drift_d = np.zeros((n, 2, nh), dtype=np.float64)
    mfe_f = np.zeros((n, 2, nh), dtype=np.float64)
    mae_a = np.zeros((n, 2, nh), dtype=np.float64)
    t_mfe_h = np.full((n, 2, nh), np.nan, dtype=np.float64)
    t_mae_h = np.full((n, 2, nh), np.nan, dtype=np.float64)
    stopped = np.zeros((n, 2, nh), dtype=bool)
    t_stop_h = np.full((n, 2, nh), np.nan, dtype=np.float64)
    funding_r = np.zeros((n, 2, nh), dtype=np.float64)
    net_adv = np.zeros((n, 2, nh), dtype=np.float64)
    net_base = np.zeros((n, 2, nh), dtype=np.float64)
    stopped_adv = np.zeros((n, 2, nb), dtype=np.float64)
    stopped_base = np.zeros((n, 2, nb), dtype=np.float64)

    for row_i, (row, tape_i) in enumerate(
        zip(inputs.mech_rows_oos, inputs.oos_tape_idx, strict=True)
    ):
        i = int(tape_i)
        e = i + 1  # First subsequent 5m open after 1s activation at decision_ms
        exit_indices = [
            _find_tradable_exit_index(vol_arr, e + h * 12) for h in PATH_HORIZONS_HOURS
        ]
        x_max = exit_indices[-1]

        has_mark_gap = not bool(marked[i - 1 : x_max + 1].all())
        mark_gap_overlap[row_i] = has_mark_gap
        if has_mark_gap and not allow_perp_mark_fallback:
            valid[row_i] = False

        mc_val = float(m_close[i - 1])
        if not math.isfinite(mc_val):
            mc_dec = _dec_from_float(float(close_arr[i - 1])) if allow_perp_mark_fallback else None
        else:
            mc_dec = _dec_from_float(mc_val)

        t_in = int(time_arr[e])
        p_in = float(open_arr[e])
        t_max = int(time_arr[x_max])

        # Pre-fetch funding settlements strictly in (t_in, t_max]
        j_lo = int(np.searchsorted(ft_arr, t_in, side="right"))
        j_hi = int(np.searchsorted(ft_arr, t_max, side="right"))
        if j_hi > j_lo:
            f_times = ft_arr[j_lo:j_hi]
            f_rates = fr_arr[j_lo:j_hi]
            f_bars = (f_times - t0) // MS_5M
            f_marks = m_close[f_bars - 1]
            if allow_perp_mark_fallback:
                f_marks = np.where(np.isfinite(f_marks), f_marks, close_arr[f_bars - 1])
            # Unit funding cost per +1R long scale: -mark * rate
            f_unit_long = -(f_marks * f_rates)
        else:
            f_times = None
            f_unit_long = None

        vol_pos_max = vol_arr[e:x_max] > 0.0

        for s_idx, side in enumerate((1, -1)):
            sizing = size_v15_order(
                asset=inputs.asset,
                decision_ms=row.decision_ms,
                side=side,
                perp_close=row.perp_close,
                mark_close=mc_dec,
                atr_4h=row.atr_4h,
                prior_bar_volume=float(vol_arr[i]),
                entry_bar_volume=float(vol_arr[e]),
                stop_atr_mult=stop_atr_mult,
            )
            feasible[row_i, s_idx] = sizing.feasible
            if sizing.stop_px is not None:
                stop_px_arr[row_i, s_idx] = float(sizing.stop_px)
            if sizing.status == "NONFILL":
                nonfill[row_i, s_idx] = True
                continue
            if not sizing.feasible or sizing.scale_r == 0.0:
                continue

            filled[row_i, s_idx] = True
            if sizing.status == "PARTIAL":
                partial_fill[row_i, s_idx] = True
            sc = sizing.scale_r
            scale_r_arr[row_i, s_idx] = sc
            stop_f = float(sizing.stop_px)  # type: ignore[arg-type]

            # First protective stop crossing on tradable bars in [e, x_max)
            if side == 1:
                crossed = (low_arr[e:x_max] <= stop_f) & vol_pos_max
            else:
                crossed = (high_arr[e:x_max] >= stop_f) & vol_pos_max
            hits = np.flatnonzero(crossed)
            first_stop_bar = (e + int(hits[0])) if len(hits) else -1

            # Evaluate each horizon k in {1, 2, 4, 8, 12, 24, 48}H
            for h_idx, x in enumerate(exit_indices):
                p_out = float(open_arr[x])
                t_out = int(time_arr[x])
                d_val = sc * side * (p_out - p_in)
                drift_d[row_i, s_idx, h_idx] = d_val

                hi_slice = high_arr[e:x]
                lo_slice = low_arr[e:x]
                max_hi_rel = int(np.argmax(hi_slice))
                max_hi_val = float(hi_slice[max_hi_rel])
                min_lo_rel = int(np.argmin(lo_slice))
                min_lo_val = float(lo_slice[min_lo_rel])
                exit_elapsed_h = (t_out - t_in) / MS_1H

                if side == 1:
                    if max_hi_val >= p_out and max_hi_val > p_in:
                        fav_px = max_hi_val
                        tmfe = (max_hi_rel + 1) / 12.0
                    elif p_out > p_in:
                        fav_px = p_out
                        tmfe = exit_elapsed_h
                    else:
                        fav_px = p_in
                        tmfe = 0.0

                    if min_lo_val <= p_out and min_lo_val < p_in:
                        adv_px = min_lo_val
                        tmae = (min_lo_rel + 1) / 12.0
                    elif p_out < p_in:
                        adv_px = p_out
                        tmae = exit_elapsed_h
                    else:
                        adv_px = p_in
                        tmae = 0.0

                    mfe_f[row_i, s_idx, h_idx] = sc * (fav_px - p_in)
                    mae_a[row_i, s_idx, h_idx] = sc * (p_in - adv_px)
                else:
                    if min_lo_val <= p_out and min_lo_val < p_in:
                        fav_px = min_lo_val
                        tmfe = (min_lo_rel + 1) / 12.0
                    elif p_out < p_in:
                        fav_px = p_out
                        tmfe = exit_elapsed_h
                    else:
                        fav_px = p_in
                        tmfe = 0.0

                    if max_hi_val >= p_out and max_hi_val > p_in:
                        adv_px = max_hi_val
                        tmae = (max_hi_rel + 1) / 12.0
                    elif p_out > p_in:
                        adv_px = p_out
                        tmae = exit_elapsed_h
                    else:
                        adv_px = p_in
                        tmae = 0.0

                    mfe_f[row_i, s_idx, h_idx] = sc * (p_in - fav_px)
                    mae_a[row_i, s_idx, h_idx] = sc * (adv_px - p_in)

                t_mfe_h[row_i, s_idx, h_idx] = tmfe
                t_mae_h[row_i, s_idx, h_idx] = tmae

                if first_stop_bar != -1 and first_stop_bar < x:
                    stopped[row_i, s_idx, h_idx] = True
                    t_stop_h[row_i, s_idx, h_idx] = (first_stop_bar - e + 1) / 12.0

                if f_times is not None and f_unit_long is not None:
                    f_cut = int(np.searchsorted(f_times, t_out, side="right"))
                    f_val = float(side * sc * np.sum(f_unit_long[:f_cut])) if f_cut > 0 else 0.0
                else:
                    f_val = 0.0
                funding_r[row_i, s_idx, h_idx] = f_val
                net_adv[row_i, s_idx, h_idx] = net_trade_r(
                    side, sc, p_in, p_out, f_val, PRIMARY_COST
                )
                net_base[row_i, s_idx, h_idx] = net_trade_r(
                    side, sc, p_in, p_out, f_val, BASE_COST
                )

            # Stopped baseline proxies S(H) for H in {12, 24}
            for b_idx, h_idx in enumerate(baseline_h_indices):
                x = exit_indices[h_idx]
                if first_stop_bar != -1 and first_stop_bar < x:
                    p_stop_out = (
                        float(low_arr[first_stop_bar])
                        if side == 1
                        else float(high_arr[first_stop_bar])
                    )
                    # PROTECTIVE_FIRST: include settlements strictly <= bar open (before intrabar stop)
                    if f_times is not None and f_unit_long is not None:
                        bar_open_t = int(time_arr[first_stop_bar])
                        f_cut = int(np.searchsorted(f_times, bar_open_t, side="right"))
                        f_stop = (
                            float(side * sc * np.sum(f_unit_long[:f_cut])) if f_cut > 0 else 0.0
                        )
                    else:
                        f_stop = 0.0
                    stopped_adv[row_i, s_idx, b_idx] = net_trade_r(
                        side, sc, p_in, p_stop_out, f_stop, PRIMARY_COST
                    )
                    stopped_base[row_i, s_idx, b_idx] = net_trade_r(
                        side, sc, p_in, p_stop_out, f_stop, BASE_COST
                    )
                else:
                    stopped_adv[row_i, s_idx, b_idx] = net_adv[row_i, s_idx, h_idx]
                    stopped_base[row_i, s_idx, b_idx] = net_base[row_i, s_idx, h_idx]

    return AssetPathTable(
        asset=inputs.asset,
        stop_atr_mult=stop_atr_mult,
        allow_perp_mark_fallback=allow_perp_mark_fallback,
        times=inputs.oos_times,
        years=inputs.oos_years,
        valid=valid,
        mark_gap_overlap=mark_gap_overlap,
        feasible=feasible,
        filled=filled,
        partial_fill=partial_fill,
        nonfill=nonfill,
        scale_r=scale_r_arr,
        stop_px=stop_px_arr,
        drift_d=drift_d,
        mfe_f=mfe_f,
        mae_a=mae_a,
        t_mfe_h=t_mfe_h,
        t_mae_h=t_mae_h,
        stopped=stopped,
        t_stop_h=t_stop_h,
        funding_r=funding_r,
        net_adv=net_adv,
        net_base=net_base,
        stopped_adv=stopped_adv,
        stopped_base=stopped_base,
    )


# ---------------------------------------------------------------------------
# Contiguous-Block Cluster SE & Giveback Helpers
# ---------------------------------------------------------------------------


def cluster_mean_se(
    times_ms: np.ndarray,
    values: np.ndarray,
    *,
    block_ms: int = BLOCK_MS_PRIMARY,
) -> dict[str, Any]:
    """Mean and contiguous UTC block-cluster SE: ``sqrt[G/(G-1) * sum((block_sum_centered)^2)] / n``."""
    vals = np.asarray(values, dtype=np.float64)
    ts = np.asarray(times_ms, dtype=np.int64)
    n = len(vals)
    if n == 0:
        return {
            "n": 0,
            "blocks": 0,
            "mean": None,
            "se": None,
            "L": None,
            "U": None,
            "t_stat": None,
        }
    if len(ts) != n:
        raise ResearchError("times_ms and values length mismatch")
    mean = float(np.mean(vals))
    _, inv = np.unique(ts // block_ms, return_inverse=True)
    block_sums = np.bincount(inv, weights=vals - mean)
    g = len(block_sums)
    if g > 1:
        se = float(math.sqrt(g / (g - 1.0) * float(np.sum(block_sums**2))) / n)
        low = mean - se
        high = mean + se
        t_stat = (mean / se) if se > 0.0 else None
    else:
        se = low = high = t_stat = None
    return {
        "n": n,
        "blocks": g,
        "mean": mean,
        "se": se,
        "L": low,
        "U": high,
        "t_stat": t_stat,
    }


def cluster_summary_with_14d(times_ms: np.ndarray, values: np.ndarray) -> dict[str, Any]:
    """Primary 7-day UTC-week cluster summary plus 14-day sensitivity."""
    primary = cluster_mean_se(times_ms, values, block_ms=BLOCK_MS_PRIMARY)
    wide = cluster_mean_se(times_ms, values, block_ms=BLOCK_MS_WIDE)
    return {
        **primary,
        "blocks_14d": wide["blocks"],
        "se_14d": wide["se"],
        "L_14d": wide["L"],
        "U_14d": wide["U"],
        "t_stat_14d": wide["t_stat"],
    }


def compute_giveback_ratio(f_vals: np.ndarray, d_vals: np.ndarray) -> float | None:
    """Exact Q1 giveback ratio: ``sum(F(k) - D(k)) / sum(F(k))`` (None when denominator is zero)."""
    f_arr = np.asarray(f_vals, dtype=np.float64)
    d_arr = np.asarray(d_vals, dtype=np.float64)
    if len(f_arr) == 0:
        return None
    denom = float(np.sum(f_arr))
    if denom <= 0.0:
        return None
    return float(np.sum(f_arr - d_arr) / denom)


def _finite_mean_median(vals: np.ndarray) -> dict[str, float | int | None]:
    arr = np.asarray(vals, dtype=np.float64)
    finite = arr[np.isfinite(arr)]
    if len(finite) == 0:
        return {"n": 0, "mean": None, "median": None}
    return {
        "n": len(finite),
        "mean": float(np.mean(finite)),
        "median": float(np.median(finite)),
    }


# ---------------------------------------------------------------------------
# Q1 Stream Evaluation, 19-Shift Same-Side Paired Null & Attribution
# ---------------------------------------------------------------------------


def _build_fold_slices(years: np.ndarray) -> list[tuple[int, np.ndarray]]:
    slices: list[tuple[int, np.ndarray]] = []
    for yr in sorted({int(y) for y in years}):
        idx = np.flatnonzero(years == yr)
        if len(idx) == 0:
            continue
        if len(idx) % CLOCKS_PER_DAY != 0:
            raise ResearchError(
                f"Fold {yr} length {len(idx)} is not an integer multiple of {CLOCKS_PER_DAY}"
            )
        slices.append((yr, idx))
    return slices


def _evaluate_full_clock_l2_null_sensitivity(
    table: AssetPathTable,
    signals: np.ndarray,
    h_idx: int,
    *,
    shifts_days: Sequence[int] = SHIFT_DAYS,
) -> dict[str, Any]:
    """Full-clock calendar-paired 19-shift sensitivity (Formulation B cross-check).

    Rotates the entire signal vector (including flats) within each fold by ``d`` UTC days and
    pairs at each destination clock ``t`` on complete valid support, scaling by active rate so
    units remain R per active origin for direct comparison with original-clock pairing.
    """
    fold_slices = _build_fold_slices(table.years)
    n_shifts = len(shifts_days)
    d_orig_list: list[float] = []
    d_null_list: list[float] = []
    fa_orig_list: list[float] = []
    fa_null_list: list[float] = []
    t_list: list[int] = []
    active_count = 0

    d_mat = table.drift_d[:, :, h_idx]
    fa_mat = table.mfe_f[:, :, h_idx] - table.mae_a[:, :, h_idx]

    for _, f_idx in fold_slices:
        m = len(f_idx)
        f_sig = signals[f_idx]
        f_val = table.valid[f_idx]
        for loc in range(m):
            g = int(f_idx[loc])
            if not f_val[loc]:
                continue
            a = int(f_sig[loc])
            if a != 0:
                active_count += 1
            s_orig_d = float(d_mat[g, 0 if a == 1 else 1]) if a != 0 else 0.0
            s_orig_fa = float(fa_mat[g, 0 if a == 1 else 1]) if a != 0 else 0.0

            null_d_sum = 0.0
            null_fa_sum = 0.0
            for d_days in shifts_days:
                src_loc = (loc - d_days * CLOCKS_PER_DAY) % m
                a_sh = int(f_sig[src_loc])
                if a_sh != 0:
                    s_i = 0 if a_sh == 1 else 1
                    null_d_sum += float(d_mat[g, s_i])
                    null_fa_sum += float(fa_mat[g, s_i])
            t_list.append(int(table.times[g]))
            d_orig_list.append(s_orig_d)
            d_null_list.append(null_d_sum / n_shifts)
            fa_orig_list.append(s_orig_fa)
            fa_null_list.append(null_fa_sum / n_shifts)

    if not t_list or active_count == 0:
        return {"supported_clocks": len(t_list), "active_count": active_count}

    scale = len(t_list) / active_count
    ts = np.asarray(t_list, dtype=np.int64)
    delta_d_scaled = (np.asarray(d_orig_list) - np.asarray(d_null_list)) * scale
    delta_fa_scaled = (np.asarray(fa_orig_list) - np.asarray(fa_null_list)) * scale
    return {
        "supported_clocks": len(t_list),
        "active_count": active_count,
        "delta_D_active_scaled": cluster_summary_with_14d(ts, delta_d_scaled),
        "delta_FA_active_scaled": cluster_summary_with_14d(ts, delta_fa_scaled),
    }


def evaluate_stream_q1(
    table: AssetPathTable,
    signals: np.ndarray,
    spec: PathStreamSpec,
    *,
    shifts_days: Sequence[int] = SHIFT_DAYS,
    mech_rows_oos: Sequence[MechClockRow] | None = None,
) -> dict[str, Any]:
    """Run complete Q1 exit-free path diagnostics, 19-shift same-side nulls, and attribution."""
    sig = np.asarray(signals, dtype=np.int8)
    if len(sig) != len(table.times):
        raise ResearchError("signals length does not match AssetPathTable")

    fold_slices = _build_fold_slices(table.years)
    n_shifts = len(shifts_days)
    nh = len(PATH_HORIZONS_HOURS)
    nb = len(STOP_BASELINE_HORIZONS)

    intended_active = int(np.count_nonzero(sig))
    long_intended = int(np.sum(sig == 1))
    short_intended = int(np.sum(sig == -1))

    paired_orig_idx: list[int] = []
    paired_side_idx: list[int] = []
    paired_dest_idx: list[list[int]] = []
    excluded_origin_mark_gap = 0
    excluded_shift_mark_gap = 0
    valid_origin_active = 0

    for _, f_idx in fold_slices:
        m = len(f_idx)
        for loc in range(m):
            g = int(f_idx[loc])
            a = int(sig[g])
            if a == 0:
                continue
            if not table.valid[g]:
                excluded_origin_mark_gap += 1
                continue
            valid_origin_active += 1
            dests = [int(f_idx[(loc + d_days * CLOCKS_PER_DAY) % m]) for d_days in shifts_days]
            if not all(bool(table.valid[dg]) for dg in dests):
                excluded_shift_mark_gap += 1
                continue
            paired_orig_idx.append(g)
            paired_side_idx.append(0 if a == 1 else 1)
            paired_dest_idx.append(dests)

    n_paired = len(paired_orig_idx)
    orig_g = np.asarray(paired_orig_idx, dtype=np.int64)
    s_idx = np.asarray(paired_side_idx, dtype=np.int64)
    dest_g = (
        np.asarray(paired_dest_idx, dtype=np.int64)
        if n_paired > 0
        else np.empty((0, n_shifts), dtype=np.int64)
    )
    paired_times = table.times[orig_g]
    paired_years = table.years[orig_g]

    # Funding-phase balance audit (00/08/16 settlement clocks vs 04/12/20 mid-cycle clocks)
    if n_paired > 0:
        orig_hours = (paired_times // MS_1H) % 24
        orig_settle_share = float(np.mean(np.isin(orig_hours, (0, 8, 16))))
        dest_hours = (table.times[dest_g] // MS_1H) % 24
        dest_settle_share = float(np.mean(np.isin(dest_hours, (0, 8, 16))))
        max_utc_hour_mismatch = int(np.max(np.abs(dest_hours - orig_hours[:, None])))
        non_8h_cadence_count = 0
        if mech_rows_oos is not None:
            for g in orig_g:
                ih = mech_rows_oos[int(g)].features.get("m3_funding_interval_hours")
                if ih is not None and ih != 8.0:
                    non_8h_cadence_count += 1
        funding_phase_balance = {
            "settlement_clock_00_08_16_share": orig_settle_share,
            "mid_cycle_clock_04_12_20_share": 1.0 - orig_settle_share,
            "shifted_settlement_clock_share": dest_settle_share,
            "max_utc_hour_mismatch_vs_shifts": max_utc_hour_mismatch,
            "utc_hour_counts": {
                str(h): int(np.sum(orig_hours == h)) for h in (0, 4, 8, 12, 16, 20)
            },
            "non_8h_cadence_count": non_8h_cadence_count,
        }
    else:
        funding_phase_balance = {
            "settlement_clock_00_08_16_share": None,
            "mid_cycle_clock_04_12_20_share": None,
            "shifted_settlement_clock_share": None,
            "max_utc_hour_mismatch_vs_shifts": 0,
            "utc_hour_counts": {},
            "non_8h_cadence_count": 0,
        }

    # Execution support counts on complete paired set
    filled_mask = table.filled[orig_g, s_idx] if n_paired > 0 else np.zeros(0, dtype=bool)
    nonfill_count = int(np.sum(table.nonfill[orig_g, s_idx])) if n_paired > 0 else 0
    infeasible_count = int(np.sum(~table.feasible[orig_g, s_idx])) if n_paired > 0 else 0
    partial_fill_count = int(np.sum(table.partial_fill[orig_g, s_idx])) if n_paired > 0 else 0

    support = {
        "total_oos_clocks": len(table.times),
        "intended_active": intended_active,
        "intended_long": long_intended,
        "intended_short": short_intended,
        "valid_origin_active": valid_origin_active,
        "complete_paired_support": n_paired,
        "excluded_origin_mark_gap": excluded_origin_mark_gap,
        "excluded_shift_mark_gap": excluded_shift_mark_gap,
        "filled_count": int(np.sum(filled_mask)),
        "partial_fill_count": partial_fill_count,
        "nonfill_count": nonfill_count,
        "infeasible_count": infeasible_count,
        "paired_long": int(np.sum(s_idx == 0)),
        "paired_short": int(np.sum(s_idx == 1)),
    }

    # Slice complete paired arrays: shape (n_paired, nh)
    if n_paired > 0:
        d_orig = table.drift_d[orig_g, s_idx, :]
        f_orig = table.mfe_f[orig_g, s_idx, :]
        a_orig = table.mae_a[orig_g, s_idx, :]
        fa_orig = f_orig - a_orig
        tmfe_orig = table.t_mfe_h[orig_g, s_idx, :]
        tmae_orig = table.t_mae_h[orig_g, s_idx, :]
        stop_orig = table.stopped[orig_g, s_idx, :]
        tstop_orig = table.t_stop_h[orig_g, s_idx, :]
        fund_orig = table.funding_r[orig_g, s_idx, :]
        n_adv_orig = table.net_adv[orig_g, s_idx, :]
        n_base_orig = table.net_base[orig_g, s_idx, :]
        s_adv_orig = table.stopped_adv[orig_g, s_idx, :]
        s_base_orig = table.stopped_base[orig_g, s_idx, :]

        # Destination same-side shifted paths: shape (n_paired, n_shifts, nh)
        s_broadcast = np.broadcast_to(s_idx[:, None], dest_g.shape)
        d_shift = table.drift_d[dest_g, s_broadcast, :]
        fa_shift = (
            table.mfe_f[dest_g, s_broadcast, :] - table.mae_a[dest_g, s_broadcast, :]
        )
        n_adv_shift = table.net_adv[dest_g, s_broadcast, :]
    else:
        d_orig = np.zeros((0, nh))
        f_orig = np.zeros((0, nh))
        a_orig = np.zeros((0, nh))
        fa_orig = np.zeros((0, nh))
        tmfe_orig = np.zeros((0, nh))
        tmae_orig = np.zeros((0, nh))
        stop_orig = np.zeros((0, nh), dtype=bool)
        tstop_orig = np.zeros((0, nh))
        fund_orig = np.zeros((0, nh))
        n_adv_orig = np.zeros((0, nh))
        n_base_orig = np.zeros((0, nh))
        s_adv_orig = np.zeros((0, nb))
        s_base_orig = np.zeros((0, nb))
        d_shift = np.zeros((0, n_shifts, nh))
        fa_shift = np.zeros((0, n_shifts, nh))
        n_adv_shift = np.zeros((0, n_shifts, nh))

    horizons_out: dict[str, Any] = {}
    for h_idx, h in enumerate(PATH_HORIZONS_HOURS):
        hk = f"{h}H"
        d_k = d_orig[:, h_idx]
        f_k = f_orig[:, h_idx]
        a_k = a_orig[:, h_idx]
        fa_k = fa_orig[:, h_idx]
        n_adv_k = n_adv_orig[:, h_idx]
        n_base_k = n_base_orig[:, h_idx]
        fund_k = fund_orig[:, h_idx]

        # Paired difference per original clock against mean of 19 same-side shifted paths
        shift_d_k = d_shift[:, :, h_idx]  # (n_paired, 19)
        shift_fa_k = fa_shift[:, :, h_idx]
        shift_n_k = n_adv_shift[:, :, h_idx]

        delta_d_k = d_k - np.mean(shift_d_k, axis=1) if n_paired > 0 else np.zeros(0)
        delta_fa_k = fa_k - np.mean(shift_fa_k, axis=1) if n_paired > 0 else np.zeros(0)
        delta_n_k = n_adv_k - np.mean(shift_n_k, axis=1) if n_paired > 0 else np.zeros(0)

        # 19 individual shift means for null range and empirical rank
        if n_paired > 0:
            per_shift_d = np.mean(shift_d_k, axis=0)
            per_shift_fa = np.mean(shift_fa_k, axis=0)
            mean_d_k = float(np.mean(d_k))
            mean_fa_k = float(np.mean(fa_k))
            null_range_d = {
                "min": float(np.min(per_shift_d)),
                "median": float(np.median(per_shift_d)),
                "max": float(np.max(per_shift_d)),
                "mean": float(np.mean(per_shift_d)),
                "rank_above_shifts": int(np.sum(mean_d_k > per_shift_d)),
                "rank_pct": float(np.mean(mean_d_k > per_shift_d)),
            }
            null_range_fa = {
                "min": float(np.min(per_shift_fa)),
                "median": float(np.median(per_shift_fa)),
                "max": float(np.max(per_shift_fa)),
                "mean": float(np.mean(per_shift_fa)),
                "rank_above_shifts": int(np.sum(mean_fa_k > per_shift_fa)),
                "rank_pct": float(np.mean(mean_fa_k > per_shift_fa)),
            }
        else:
            null_range_d = None
            null_range_fa = None

        n_filled = int(np.sum(filled_mask))
        stop_rate = float(np.sum(stop_orig[:, h_idx] & filled_mask) / n_filled) if n_filled > 0 else None

        yearly_n: dict[str, Any] = {}
        for yr in OOS_FOLD_YEARS:
            ym = paired_years == yr
            cnt = int(np.sum(ym))
            yearly_n[str(yr)] = {
                "n": cnt,
                "mean_D": float(np.mean(d_k[ym])) if cnt else None,
                "mean_N_adv": float(np.mean(n_adv_k[ym])) if cnt else None,
                "mean_N_base": float(np.mean(n_base_k[ym])) if cnt else None,
            }

        horizons_out[hk] = {
            "horizon_hours": h,
            "D": {
                **cluster_summary_with_14d(paired_times, d_k),
                "median": float(np.median(d_k)) if n_paired > 0 else None,
            },
            "F": cluster_summary_with_14d(paired_times, f_k),
            "A": cluster_summary_with_14d(paired_times, a_k),
            "F_minus_A": cluster_summary_with_14d(paired_times, fa_k),
            "t_MFE_h": _finite_mean_median(tmfe_orig[:, h_idx]),
            "t_MAE_h": _finite_mean_median(tmae_orig[:, h_idx]),
            "stop_crossing_rate": stop_rate,
            "t_stop_h": _finite_mean_median(tstop_orig[:, h_idx]),
            "giveback": compute_giveback_ratio(f_k, d_k),
            "funding_r_mean": float(np.mean(fund_k)) if n_paired > 0 else None,
            "N_adverse": {
                **cluster_summary_with_14d(paired_times, n_adv_k),
                "median": float(np.median(n_adv_k)) if n_paired > 0 else None,
            },
            "N_base": cluster_summary_with_14d(paired_times, n_base_k),
            "Delta_D": {
                **cluster_summary_with_14d(paired_times, delta_d_k),
                "null_range": null_range_d,
            },
            "Delta_F_minus_A": {
                **cluster_summary_with_14d(paired_times, delta_fa_k),
                "null_range": null_range_fa,
            },
            "Delta_N_adverse": cluster_summary_with_14d(paired_times, delta_n_k),
            "yearly": yearly_n,
        }
        if h in (12, 24):
            horizons_out[hk]["full_clock_l2_null_sensitivity"] = (
                _evaluate_full_clock_l2_null_sensitivity(
                    table, sig, h_idx, shifts_days=shifts_days
                )
            )

    # Stopped baseline S(H) and Attribution split: N(k) - S(H) == (N(k) - N(H)) + (N(H) - S(H))
    baselines_out: dict[str, Any] = {}
    lead_cells: list[dict[str, Any]] = []
    two_atr_triggers_strict: list[int] = []
    two_atr_triggers_broad: list[int] = []

    for b_idx, base_h in enumerate(STOP_BASELINE_HORIZONS):
        bhk = f"{base_h}H"
        base_h_idx = PATH_HORIZONS_HOURS.index(base_h)
        s_adv_h = s_adv_orig[:, b_idx]
        s_base_h = s_base_orig[:, b_idx]
        n_adv_h = n_adv_orig[:, base_h_idx]
        n_base_h = n_base_orig[:, base_h_idx]

        stop_dmg_vec = n_adv_h - s_adv_h
        stop_dmg_stats = cluster_summary_with_14d(paired_times, stop_dmg_vec)
        stop_dmg_base_stats = cluster_summary_with_14d(paired_times, n_base_h - s_base_h)

        by_k: dict[str, Any] = {}
        has_lead_this_h = False
        any_early_decay_gt_1se = False

        for k in PATH_HORIZONS_HOURS:
            if k > base_h:
                continue
            kk = f"{k}H"
            k_idx = PATH_HORIZONS_HOURS.index(k)
            n_adv_k = n_adv_orig[:, k_idx]
            total_gap_vec = n_adv_k - s_adv_h
            early_decay_vec = n_adv_k - n_adv_h

            # Exact mathematical identity check on every observation
            if n_paired > 0:
                max_id_err = float(
                    np.max(np.abs((early_decay_vec + stop_dmg_vec) - total_gap_vec))
                )
                if max_id_err > 1e-11:
                    raise ResearchError(
                        f"Attribution identity violation for {spec.stream_id} k={k} H={base_h}: {max_id_err}"
                    )
            else:
                max_id_err = 0.0

            total_gap_stats = cluster_summary_with_14d(paired_times, total_gap_vec)
            early_decay_stats = cluster_summary_with_14d(paired_times, early_decay_vec)

            if k < base_h and early_decay_stats["L"] is not None and early_decay_stats["L"] > 0.0:
                any_early_decay_gt_1se = True

            # Q1 Exit-sensitive lead rule
            hk_res = horizons_out[kk]
            n_mean = hk_res["N_adverse"]["mean"]
            l_dd = hk_res["Delta_D"]["L"]
            l_dfa = hk_res["Delta_F_minus_A"]["L"]
            l_gap = total_gap_stats["L"]
            is_lead = bool(
                n_mean is not None
                and n_mean > 0.0
                and ((l_dd is not None and l_dd > 0.0) or (l_dfa is not None and l_dfa > 0.0))
                and (l_gap is not None and l_gap > 0.0)
            )
            if is_lead:
                has_lead_this_h = True
                lead_cells.append(
                    {
                        "H": base_h,
                        "k": k,
                        "mean_N_adv": n_mean,
                        "L_Delta_D": l_dd,
                        "L_Delta_FA": l_dfa,
                        "L_N_minus_S": l_gap,
                        "early_decay_mean": early_decay_stats["mean"],
                        "early_decay_L": early_decay_stats["L"],
                        "stop_damage_mean": stop_dmg_stats["mean"],
                        "stop_damage_L": stop_dmg_stats["L"],
                    }
                )

            by_k[kk] = {
                "k": k,
                "N_minus_S": total_gap_stats,
                "early_decay": early_decay_stats,
                "stop_damage": stop_dmg_stats,
                "identity_max_abs_err": max_id_err,
                "exit_sensitive_lead": is_lead,
            }

        stop_dmg_gt_1se = bool(stop_dmg_stats["L"] is not None and stop_dmg_stats["L"] > 0.0)
        only_stop_dmg = stop_dmg_gt_1se and not any_early_decay_gt_1se
        if only_stop_dmg:
            two_atr_triggers_broad.append(base_h)
            if has_lead_this_h:
                two_atr_triggers_strict.append(base_h)

        n_filled = int(np.sum(filled_mask))
        baselines_out[bhk] = {
            "baseline_horizon_hours": base_h,
            "S_adverse": cluster_summary_with_14d(paired_times, s_adv_h),
            "S_base": cluster_summary_with_14d(paired_times, s_base_h),
            "stop_rate_at_H": (
                float(np.sum(stop_orig[:, base_h_idx] & filled_mask) / n_filled)
                if n_filled > 0
                else None
            ),
            "stop_damage_adverse": stop_dmg_stats,
            "stop_damage_base": stop_dmg_base_stats,
            "stop_damage_clears_1se": stop_dmg_gt_1se,
            "any_early_decay_clears_1se": any_early_decay_gt_1se,
            "only_stop_damage_clears_1se": only_stop_dmg,
            "has_exit_sensitive_lead": has_lead_this_h,
            "two_atr_trigger_strict": only_stop_dmg and has_lead_this_h,
            "two_atr_trigger_broad": only_stop_dmg,
            "by_k": by_k,
        }

    # Q1 Disposition Rule
    u_checks = []
    for h in PATH_HORIZONS_HOURS:
        hr = horizons_out[f"{h}H"]
        u_dd = hr["Delta_D"]["U"]
        u_dfa = hr["Delta_F_minus_A"]["U"]
        u_n = hr["N_adverse"]["U"]
        u_checks.append(
            u_dd is not None
            and u_dfa is not None
            and u_n is not None
            and u_dd <= 0.0
            and u_dfa <= 0.0
            and u_n <= 0.0
        )
    all_u_nonpos = bool(u_checks) and all(u_checks)
    has_any_lead = len(lead_cells) > 0

    if all_u_nonpos:
        q1_disposition = "DEFERRED_OR_RETIRED"
    elif has_any_lead:
        q1_disposition = "ACTIVE_EXPLORE"
    else:
        q1_disposition = "FEATURE_OR_INTERACTION_ONLY"

    # M2 stays feature/control (or retired if all U <= 0) unless a direction clears Q1 exit-sensitive lead.
    # Named M1 & BTC contrasts are always retained for V1.5 downstream contrasts per ADJUDICATION_V15.md.
    v15_disposition = q1_disposition
    if spec.is_m2 and not has_any_lead and not all_u_nonpos:
        v15_disposition = "FEATURE_OR_INTERACTION_ONLY"

    return {
        "stream_id": spec.stream_id,
        "asset": table.asset,
        "family": spec.family,
        "role": spec.role,
        "description": spec.description,
        "is_m2": spec.is_m2,
        "is_named_contrast": spec.is_named_contrast,
        "stop_atr_mult": str(table.stop_atr_mult),
        "support": support,
        "funding_phase_balance": funding_phase_balance,
        "horizons": horizons_out,
        "stopped_baselines": baselines_out,
        "exit_sensitive_lead": has_any_lead,
        "lead_cells": lead_cells,
        "all_U_nonpositive_across_grid": all_u_nonpos,
        "two_atr_trigger_strict_horizons": two_atr_triggers_strict,
        "two_atr_trigger_broad_horizons": two_atr_triggers_broad,
        "q1_disposition": q1_disposition,
        "v15_disposition": v15_disposition,
        "_paired_orig_indices": orig_g.tolist(),
    }


def compare_streams_paired_all_clocks(
    table: AssetPathTable,
    sig_a: np.ndarray,
    sig_b: np.ndarray,
    *,
    label_a: str,
    label_b: str,
) -> dict[str, Any]:
    """Paired common-clock comparison (including flats = 0) between two streams on one asset."""
    valid = table.valid
    t_val = table.times[valid]
    a_val = np.asarray(sig_a, dtype=np.int8)[valid]
    b_val = np.asarray(sig_b, dtype=np.int8)[valid]
    n = len(t_val)

    def _pick(mat: np.ndarray, s: np.ndarray) -> np.ndarray:
        out = np.zeros(len(s), dtype=np.float64)
        pos = s == 1
        neg = s == -1
        out[pos] = mat[pos, 0]
        out[neg] = mat[neg, 1]
        return out

    by_h: dict[str, Any] = {}
    for h_idx, h in enumerate(PATH_HORIZONS_HOURS):
        d_mat = table.drift_d[valid, :, h_idx]
        n_mat = table.net_adv[valid, :, h_idx]
        da = _pick(d_mat, a_val)
        db = _pick(d_mat, b_val)
        na = _pick(n_mat, a_val)
        nb = _pick(n_mat, b_val)
        by_h[f"{h}H"] = {
            "D_diff_per_clock": cluster_summary_with_14d(t_val, da - db),
            "N_adv_diff_per_clock": cluster_summary_with_14d(t_val, na - nb),
        }

    by_s: dict[str, Any] = {}
    for b_idx, base_h in enumerate(STOP_BASELINE_HORIZONS):
        s_mat = table.stopped_adv[valid, :, b_idx]
        sa = _pick(s_mat, a_val)
        sb = _pick(s_mat, b_val)
        by_s[f"{base_h}H"] = {
            "S_adv_diff_per_clock": cluster_summary_with_14d(t_val, sa - sb),
        }

    same_active = (a_val != 0) & (b_val != 0)
    return {
        "asset": table.asset,
        "stream_a": label_a,
        "stream_b": label_b,
        "valid_clocks": int(n),
        "active_a": int(np.count_nonzero(a_val)),
        "active_b": int(np.count_nonzero(b_val)),
        "overlap_active": int(np.sum(same_active)),
        "same_side_overlap": int(np.sum(same_active & (a_val == b_val))),
        "opposite_side_overlap": int(np.sum(same_active & (a_val == -b_val))),
        "by_horizon": by_h,
        "by_stopped_baseline": by_s,
    }


def evaluate_two_atr_sensitivity(
    table_15: AssetPathTable,
    table_20: AssetPathTable,
    signals: np.ndarray,
    spec: PathStreamSpec,
    *,
    triggered_horizons: Sequence[int],
    trigger_mode: str,
    active_indices: Sequence[int] | None = None,
) -> dict[str, Any]:
    """Equal-risk (1% / 100 USDT budget) 2.0x ATR X0 sensitivity paired against 1.5x ATR."""
    if table_20.stop_atr_mult != V15_WIDE_STOP_ATR_MULT:
        raise ResearchError("table_20 must use stop_atr_mult == 2.0")
    sig = np.asarray(signals, dtype=np.int8)
    valid = table_15.valid & table_20.valid
    if active_indices is not None:
        raw_idx = np.asarray(active_indices, dtype=np.int64)
        active_idx = raw_idx[valid[raw_idx] & (sig[raw_idx] != 0)]
    else:
        active_idx = np.flatnonzero((sig != 0) & valid)
    s_idx = np.where(sig[active_idx] == 1, 0, 1)
    times = table_15.times[active_idx]

    scale_15 = table_15.scale_r[active_idx, s_idx]
    scale_20 = table_20.scale_r[active_idx, s_idx]
    filled_15 = table_15.filled[active_idx, s_idx]
    filled_20 = table_20.filled[active_idx, s_idx]
    both_filled = filled_15 & filled_20
    size_ratio = (
        float(np.mean(scale_20[both_filled] / scale_15[both_filled]))
        if np.any(both_filled)
        else None
    )

    by_h: dict[str, Any] = {}
    for b_idx, base_h in enumerate(STOP_BASELINE_HORIZONS):
        h_idx = PATH_HORIZONS_HOURS.index(base_h)
        s15_adv = table_15.stopped_adv[active_idx, s_idx, b_idx]
        s20_adv = table_20.stopped_adv[active_idx, s_idx, b_idx]
        s15_base = table_15.stopped_base[active_idx, s_idx, b_idx]
        s20_base = table_20.stopped_base[active_idx, s_idx, b_idx]
        n20_adv = table_20.net_adv[active_idx, s_idx, h_idx]

        stop_rate_15 = (
            float(np.mean(table_15.stopped[active_idx, s_idx, h_idx][filled_15]))
            if np.any(filled_15)
            else None
        )
        stop_rate_20 = (
            float(np.mean(table_20.stopped[active_idx, s_idx, h_idx][filled_20]))
            if np.any(filled_20)
            else None
        )
        by_h[f"{base_h}H"] = {
            "triggered": base_h in triggered_horizons,
            "S_1p5atr_adverse": cluster_summary_with_14d(times, s15_adv),
            "S_2p0atr_adverse": cluster_summary_with_14d(times, s20_adv),
            "S_2p0_minus_1p5_adverse": cluster_summary_with_14d(times, s20_adv - s15_adv),
            "S_1p5atr_base": cluster_summary_with_14d(times, s15_base),
            "S_2p0atr_base": cluster_summary_with_14d(times, s20_base),
            "S_2p0_minus_1p5_base": cluster_summary_with_14d(times, s20_base - s15_base),
            "stop_damage_2p0atr_adverse": cluster_summary_with_14d(times, n20_adv - s20_adv),
            "stop_rate_1p5atr": stop_rate_15,
            "stop_rate_2p0atr": stop_rate_20,
        }

    return {
        "stream_id": spec.stream_id,
        "asset": table_15.asset,
        "trigger_mode": trigger_mode,
        "triggered_horizons": list(triggered_horizons),
        "risk_budget_usdt": str(V15_INITIAL_CAPITAL * V15_RISK_FRACTION),
        "n_valid_active": len(active_idx),
        "mean_qty_ratio_2atr_over_1p5atr": size_ratio,
        "by_horizon": by_h,
    }


def audit_mark_gap_windows(
    inputs: AssetInputs,
    table_strict: AssetPathTable,
    signals_map: dict[str, np.ndarray],
) -> dict[str, Any]:
    """Explicitly audit mark-gap clocks (especially SOL Nov 2023) and fallback sensitivity."""
    gap_idx = np.flatnonzero(table_strict.mark_gap_overlap)
    gap_times = [int(table_strict.times[i]) for i in gap_idx]
    affected_by_stream: dict[str, dict[str, Any]] = {}
    for sid, sig in signals_map.items():
        if len(gap_idx) == 0:
            affected_by_stream[sid] = {"active_in_mark_gap": 0, "times_ms": []}
        else:
            hit_g = [int(i) for i in gap_idx if int(sig[int(i)]) != 0]
            affected_by_stream[sid] = {
                "active_in_mark_gap": len(hit_g),
                "times_ms": [int(table_strict.times[i]) for i in hit_g],
                "sides": [int(sig[i]) for i in hit_g],
            }

    sensitivity: dict[str, Any] | None = None
    if len(gap_idx) > 0:
        table_fb = precompute_asset_path_table(
            inputs,
            stop_atr_mult=table_strict.stop_atr_mult,
            allow_perp_mark_fallback=True,
        )
        sens_streams: dict[str, Any] = {}
        for sid, sig in signals_map.items():
            if affected_by_stream[sid]["active_in_mark_gap"] == 0:
                continue
            hit_g = np.asarray([int(i) for i in gap_idx if int(sig[int(i)]) != 0], dtype=np.int64)
            s_i = np.where(sig[hit_g] == 1, 0, 1)
            h12 = PATH_HORIZONS_HOURS.index(12)
            h24 = PATH_HORIZONS_HOURS.index(24)
            h48 = PATH_HORIZONS_HOURS.index(48)
            sens_streams[sid] = {
                "affected_count": len(hit_g),
                "fallback_mean_N12_adv": float(np.mean(table_fb.net_adv[hit_g, s_i, h12])),
                "fallback_mean_N24_adv": float(np.mean(table_fb.net_adv[hit_g, s_i, h24])),
                "fallback_mean_N48_adv": float(np.mean(table_fb.net_adv[hit_g, s_i, h48])),
                "fallback_mean_S12_adv": float(np.mean(table_fb.stopped_adv[hit_g, s_i, 0])),
                "fallback_mean_S24_adv": float(np.mean(table_fb.stopped_adv[hit_g, s_i, 1])),
            }
        sensitivity = {
            "mode": "contemporaneous_perp_close_fallback_diagnostic_only",
            "affected_streams": sens_streams,
        }

    h6_parity_mismatch = (
        int(np.sum(table_strict.valid != inputs.h6_valid))
        if inputs.h6_valid is not None
        else None
    )
    return {
        "asset": inputs.asset,
        "mark_gap_clock_count": len(gap_idx),
        "mark_gap_clock_ms": gap_times,
        "h6_valid_mask_mismatches": h6_parity_mismatch,
        "affected_by_stream": affected_by_stream,
        "fallback_sensitivity": sensitivity,
    }
