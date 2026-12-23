"""Step 4 L3 / MEGA COOK causal multi-sleeve hourly MTM portfolio simulator.

Additive module (does not modify `eval_harness.py` exports or behavior).
Features:
- Multi-sleeve, multi-asset hourly mark-to-market simulation with k+1 open fills, exact
  `mark_klines` funding, <=21d hold cap, configurable max concurrent legs (default <=4),
  10bp/s base + 15bp/20bp cost stress & 2x adverse-only funding stress, causal vol sizing,
  and deterministic stop-loss / take-profit / trailing-stop hooks.
- Realistic 500 USDT Binance USD-M Perp execution feasibility mode (step size floor rounding,
  min_notional checks, clipped/skipped order log, peak leverage, margin usage, zero-liquidation
  safety audit).
- L3 diagnostics: hourly MTM R/DD, MaxDD, Sharpe/Sortino, worst 30d/90d rolling DD, sleeve
  co-drawdown matrix, moving-block bootstrap 5th/10th pct lower-tail CIs, 2x2 collision-invariance
  probe (tie-break x intrabar order), M_eff estimator, and Bailey-Lopez de Prado DSR.
"""

from __future__ import annotations

import hashlib
import json
import math
import sys
from bisect import bisect_right
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from decimal import ROUND_DOWN, ROUND_FLOOR, Decimal
from functools import cache
from types import MappingProxyType
from typing import Any, Literal

import numpy as np
import pandas as pd

from ...dev_loader import DEV_CUTOFF_MS, HoldoutBoundaryError
from ...universe import (
    MAX_ACCOUNT_SLOT_PARTICIPATION,
    FeatureReadinessSnapshot,
    VenueSettlementSpec,
    VenueStatusRegistry,
    VenueStatusSnapshot,
    assert_dev_24_symbol,
    default_instrument_id,
    evaluate_slot_execution_validity,
    hard_ceiling_for_symbol,
    is_after_hard_ceiling,
)
from .eval_harness import (
    DEFAULT_COST_BP_PER_SIDE,
    DISCOVERY_YEARS,
    FIVE_MIN_MS,
    HOUR_MS,
    MAX_HOLD_MS,
    V2_BAR_FRAMES_MS,
    FundingLedger,
    FundingLedgerV2,
    _compute_causal_daily_vol,
    _prepare_bars,
    build_causal_bars_v2,
)

V2_ENGINE_VERSION: str = "step42_v2.0"
V2_LEDGER_TOLERANCE_USDT: float = 1e-8

DEFAULT_ACCOUNT_EQUITY_USDT: float = 500.0
DEFAULT_MAX_CONCURRENT_LEGS: int = 4
DEFAULT_COST_STRESS_BPS: tuple[float, ...] = (10.0, 15.0, 20.0)
EULER_GAMMA: float = 0.5772156649015329
HOURS_PER_YEAR: float = 8760.0
DAYS_PER_YEAR: float = 365.0

TieBreakMode = Literal[
    "priority_desc",
    "priority_asc",
    "symbol_asc",
    "symbol_desc",
    "sleeve_asc",
    "sleeve_desc",
]
IntrabarOrder = Literal["adverse_first", "favorable_first"]
SizingMode = Literal["fixed_notional", "vol_target", "fixed_risk_pct"]


@dataclass(frozen=True, slots=True)
class SymbolFilter:
    """Binance USD-M Perp order filter and maintenance margin approximation."""

    step_size: float
    min_notional: float
    maint_margin_rate: float = 0.01


DEFAULT_ALT_FILTER = SymbolFilter(step_size=0.01, min_notional=5.0, maint_margin_rate=0.02)
BINANCE_USDM_FILTERS: dict[str, SymbolFilter] = {
    "BTCUSDT": SymbolFilter(step_size=0.001, min_notional=100.0, maint_margin_rate=0.004),
    "ETHUSDT": SymbolFilter(step_size=0.001, min_notional=20.0, maint_margin_rate=0.005),
    "SOLUSDT": SymbolFilter(step_size=0.01, min_notional=5.0, maint_margin_rate=0.010),
}


@dataclass(frozen=True, slots=True)
class L3SimulationResult:
    """Container for hourly MTM L3 simulation outputs."""

    trades: pd.DataFrame
    hourly_mtm: pd.DataFrame
    sleeve_mtm: pd.DataFrame
    skipped_orders: pd.DataFrame
    metrics: dict[str, Any]
    feasibility: dict[str, Any]


def _floor_to_step(qty: float, step_size: float) -> float:
    """Floor quantity to an exact multiple of step_size without float rounding artifacts."""
    if qty <= 0.0 or step_size <= 0.0:
        return 0.0
    d_qty = Decimal(f"{qty:.12f}")
    d_step = Decimal(f"{step_size:.12f}")
    units = (d_qty / d_step).to_integral_value(rounding=ROUND_FLOOR)
    return float(units * d_step)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    """Acklam inverse standard normal CDF approximation (max abs error < 1.15e-9)."""
    if p <= 0.0 or p >= 1.0:
        raise ValueError(f"p must be strictly in (0, 1), got {p}")
    a = (
        -3.969683028665376e01,
        2.209460984245205e02,
        -2.759285104469687e02,
        1.383577518672690e02,
        -3.066479806614716e01,
        2.506628277459239e00,
    )
    b = (
        -5.447609879822406e01,
        1.615858368580409e02,
        -1.556989798598866e02,
        6.680131188771972e01,
        -1.328068155288572e01,
    )
    c = (
        -7.784894002430293e-03,
        -3.223964580411365e-01,
        -2.400758277161838e00,
        -2.549732539343734e00,
        4.374664141464968e00,
        2.938163982698783e00,
    )
    d = (
        7.784695709041462e-03,
        3.224671290700398e-01,
        2.445134137142996e00,
        3.754408661907416e00,
    )
    p_low = 0.02425
    p_high = 1.0 - p_low
    if p < p_low:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
        )
    if p <= p_high:
        q = p - 0.5
        r = q * q
        return (
            (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q
            / (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)
        )
    q = math.sqrt(-2.0 * math.log(1.0 - p))
    return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
        (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
    )


def _prepare_ohlc_bars(bars_df: pd.DataFrame) -> pd.DataFrame:
    b = _prepare_bars(bars_df)
    if "high" in b.columns:
        b["high"] = pd.to_numeric(b["high"], errors="raise").astype("float64")
    else:
        b["high"] = np.maximum(b["open"], b["close"])
    if "low" in b.columns:
        b["low"] = pd.to_numeric(b["low"], errors="raise").astype("float64")
    else:
        b["low"] = np.minimum(b["open"], b["close"])
    return b


def signals_to_intents(
    sleeve: str,
    symbol: str,
    signals_df: pd.DataFrame,
    *,
    bars_df: pd.DataFrame | None = None,
    decision_col: str = "decision_ms",
    signal_col: str = "signal",
    hold_bars: int | None = None,
    max_hold_ms: int = MAX_HOLD_MS,
    exit_on_flat: bool = True,
    exit_on_flip: bool = True,
    raw_weight: float = 1.0,
    priority: float = 0.0,
    stop_loss_pct: float | None = None,
    take_profit_pct: float | None = None,
    trailing_stop_pct: float | None = None,
) -> pd.DataFrame:
    """Convert `(decision_ms, signal)` rows into L3 trade intents (causal, k+1 open ready)."""
    cols = [
        "intent_id",
        "sleeve",
        "symbol",
        "decision_ms",
        "exit_decision_ms",
        "side",
        "raw_weight",
        "priority",
        "stop_loss_pct",
        "take_profit_pct",
        "trailing_stop_pct",
    ]
    if signals_df.empty:
        return pd.DataFrame(columns=cols)
    if decision_col not in signals_df.columns or signal_col not in signals_df.columns:
        raise ValueError(f"signals_df requires '{decision_col}' and '{signal_col}'")

    s = signals_df[[decision_col, signal_col]].copy()
    s[decision_col] = pd.to_numeric(s[decision_col], errors="raise").astype("int64")
    s["sig"] = np.sign(pd.to_numeric(s[signal_col], errors="coerce").fillna(0.0)).astype("int64")
    s = (
        s.sort_values(decision_col, kind="mergesort")
        .drop_duplicates(subset=[decision_col], keep="last")
        .reset_index(drop=True)
    )

    bar_ms = HOUR_MS
    if bars_df is not None and len(bars_df) > 1:
        oms = np.sort(pd.to_numeric(bars_df["open_ms"], errors="raise").to_numpy(dtype="int64"))
        bar_ms = int(np.median(np.diff(oms)))

    eff_hold_ms = int(max_hold_ms)
    if hold_bars is not None:
        eff_hold_ms = min(eff_hold_ms, int(hold_bars) * bar_ms)

    rows: list[dict[str, Any]] = []
    active_side = 0
    active_entry_dec = -1
    idx = 0

    def _emit(entry_dec: int, exit_dec: int | None, side: int) -> None:
        nonlocal idx
        rows.append(
            {
                "intent_id": f"{sleeve}:{symbol}:{idx}",
                "sleeve": sleeve,
                "symbol": symbol,
                "decision_ms": int(entry_dec),
                "exit_decision_ms": np.nan if exit_dec is None else int(exit_dec),
                "side": int(side),
                "raw_weight": float(raw_weight),
                "priority": float(priority),
                "stop_loss_pct": np.nan if stop_loss_pct is None else float(stop_loss_pct),
                "take_profit_pct": np.nan if take_profit_pct is None else float(take_profit_pct),
                "trailing_stop_pct": np.nan if trailing_stop_pct is None else float(trailing_stop_pct),
            }
        )
        idx += 1

    for row in s.itertuples(index=False):
        dec = int(getattr(row, decision_col))
        sig = int(row.sig)
        if active_side != 0 and dec >= active_entry_dec + eff_hold_ms:
            _emit(active_entry_dec, active_entry_dec + eff_hold_ms, active_side)
            active_side = 0

        if active_side == 0:
            if sig != 0:
                active_side = sig
                active_entry_dec = dec
        elif sig == 0 and exit_on_flat:
            _emit(active_entry_dec, dec, active_side)
            active_side = 0
        elif sig == -active_side and exit_on_flip:
            _emit(active_entry_dec, dec, active_side)
            active_side = sig
            active_entry_dec = dec

    if active_side != 0:
        _emit(active_entry_dec, active_entry_dec + eff_hold_ms, active_side)
    return pd.DataFrame(rows, columns=cols)


def _check_intrabar_triggers(
    *,
    ep: float,
    side: int,
    b_high: float,
    b_low: float,
    peak_ref: float,
    sl_pct: float | None,
    tp_pct: float | None,
    tr_pct: float | None,
) -> tuple[float | None, str | None, float | None, str | None]:
    stop_px: float | None = None
    stop_lbl: str | None = None
    tp_px: float | None = None
    tp_lbl: str | None = None
    candidates_stop: list[tuple[float, str]] = []
    if sl_pct is not None:
        raw_sl = ep * (1.0 - sl_pct) if side == 1 else ep * (1.0 + sl_pct)
        candidates_stop.append((raw_sl, "stop_loss"))
    if tr_pct is not None:
        raw_tr = peak_ref * (1.0 - tr_pct) if side == 1 else peak_ref * (1.0 + tr_pct)
        candidates_stop.append((raw_tr, "trailing_stop"))
    if candidates_stop:
        pick = (
            max(candidates_stop, key=lambda x: x[0])
            if side == 1
            else min(candidates_stop, key=lambda x: x[0])
        )
        if (side == 1 and b_low <= pick[0]) or (side == -1 and b_high >= pick[0]):
            stop_px, stop_lbl = pick
    if tp_pct is not None:
        raw_tp = ep * (1.0 + tp_pct) if side == 1 else ep * (1.0 - tp_pct)
        if (side == 1 and b_high >= raw_tp) or (side == -1 and b_low <= raw_tp):
            tp_px, tp_lbl = raw_tp, "take_profit"
    return stop_px, stop_lbl, tp_px, tp_lbl


def _to_ledger(obj: FundingLedger | pd.DataFrame | None) -> FundingLedger | None:
    if obj is None:
        return None
    return obj if isinstance(obj, FundingLedger) else FundingLedger(obj)


def _sort_tie_break(cands: list[dict[str, Any]], mode: TieBreakMode) -> list[dict[str, Any]]:
    if mode == "priority_desc":
        return sorted(cands, key=lambda c: (-c["priority"], c["sleeve"], c["symbol"], c["intent_id"]))
    if mode == "priority_asc":
        return sorted(cands, key=lambda c: (c["priority"], c["sleeve"], c["symbol"], c["intent_id"]))
    if mode == "symbol_asc":
        return sorted(cands, key=lambda c: (c["symbol"], -c["priority"], c["sleeve"], c["intent_id"]))
    if mode == "symbol_desc":
        return sorted(
            cands, key=lambda c: (c["symbol"], c["priority"], c["sleeve"], c["intent_id"]), reverse=True
        )
    if mode == "sleeve_asc":
        return sorted(cands, key=lambda c: (c["sleeve"], -c["priority"], c["symbol"], c["intent_id"]))
    if mode == "sleeve_desc":
        return sorted(
            cands, key=lambda c: (c["sleeve"], c["priority"], c["symbol"], c["intent_id"]), reverse=True
        )
    raise ValueError(f"Unknown tie_break_mode: {mode!r}")


def _max_drawdown_pair(eq_delta: np.ndarray) -> tuple[float, int]:
    if len(eq_delta) == 0:
        return 0.0, 0
    eq = np.concatenate(([0.0], np.cumsum(eq_delta)))
    peak = np.maximum.accumulate(eq)
    dd = peak - eq
    idx = int(np.argmax(dd))
    return float(dd[idx]), idx


def _worst_rolling_dd(bar_returns: np.ndarray, window_bars: int) -> float:
    n = len(bar_returns)
    if n == 0 or window_bars <= 0:
        return 0.0
    if n <= window_bars:
        dd, _ = _max_drawdown_pair(bar_returns)
        return dd
    # Stride every 6 bars for speed on long hourly histories, then refine around worst window.
    cum = np.concatenate(([0.0], np.cumsum(bar_returns)))
    worst = 0.0
    worst_start = 0
    step = max(1, window_bars // 120)
    for start in range(0, n - window_bars + 1, step):
        seg = cum[start : start + window_bars + 1]
        peak = np.maximum.accumulate(seg)
        dd = float(np.max(peak - seg))
        if dd > worst:
            worst = dd
            worst_start = start
    lo = max(0, worst_start - step)
    hi = min(n - window_bars + 1, worst_start + step + 1)
    for start in range(lo, hi):
        seg = cum[start : start + window_bars + 1]
        peak = np.maximum.accumulate(seg)
        dd = float(np.max(peak - seg))
        worst = max(worst, dd)
    return worst


def _ann_sharpe_sortino(returns: np.ndarray, ann_factor: float) -> tuple[float, float]:
    if len(returns) < 2:
        return 0.0, 0.0
    mean = float(np.mean(returns))
    std = float(np.std(returns, ddof=1))
    sharpe = (mean / std) * math.sqrt(ann_factor) if std > 0.0 else 0.0
    downside = returns[returns < 0.0]
    if len(downside) == 0:
        return sharpe, 0.0 if mean <= 0.0 else float("inf")
    down_dev = math.sqrt(float(np.mean(downside * downside)))
    sortino = (mean / down_dev) * math.sqrt(ann_factor) if down_dev > 0.0 else 0.0
    return sharpe, sortino


def compute_mtm_diagnostics(
    hourly_mtm: pd.DataFrame,
    sleeve_mtm: pd.DataFrame,
    *,
    account_equity_usdt: float = DEFAULT_ACCOUNT_EQUITY_USDT,
    unit_risk_usdt: float | None = None,
) -> dict[str, Any]:
    """Compute hourly MTM portfolio metrics, rolling DDs, yearly splits, and co-drawdown matrix."""
    if hourly_mtm.empty:
        return {
            "hours": 0,
            "net_pnl_usdt": 0.0,
            "net_pct": 0.0,
            "max_dd_usdt": 0.0,
            "max_dd_pct": 0.0,
            "net_over_dd": None,
            "net_R": 0.0,
            "max_dd_R": 0.0,
            "R_over_DD": None,
            "sharpe_hourly_ann": 0.0,
            "sortino_hourly_ann": 0.0,
            "sharpe_daily_ann": 0.0,
            "sortino_daily_ann": 0.0,
            "worst_30d_rolling_dd_pct": 0.0,
            "worst_90d_rolling_dd_pct": 0.0,
            "by_year": {
                str(y): {"net_pct": 0.0, "max_dd_pct": 0.0, "sharpe_daily_ann": 0.0}
                for y in DISCOVERY_YEARS
            },
            "co_drawdown_matrix": {},
            "co_drawdown_overlap_0p5pct": {},
        }

    eq_base = float(account_equity_usdt)
    bar_pnl = hourly_mtm["bar_pnl_usdt"].to_numpy(dtype="float64")
    bar_pct = bar_pnl / eq_base
    if unit_risk_usdt is not None and unit_risk_usdt > 0.0:
        bar_r = bar_pnl / float(unit_risk_usdt)
    elif "bar_R" in hourly_mtm.columns:
        bar_r = hourly_mtm["bar_R"].to_numpy(dtype="float64")
    else:
        bar_r = bar_pct / 0.01

    net_pnl = float(np.sum(bar_pnl))
    net_pct = net_pnl / eq_base
    max_dd_usdt, _ = _max_drawdown_pair(bar_pnl)
    max_dd_pct = max_dd_usdt / eq_base
    net_over_dd = (net_pct / max_dd_pct) if max_dd_pct > 0.0 else None

    net_r = float(np.sum(bar_r))
    max_dd_r, _ = _max_drawdown_pair(bar_r)
    r_over_dd = (net_r / max_dd_r) if max_dd_r > 0.0 else None

    sh_h, so_h = _ann_sharpe_sortino(bar_pct, HOURS_PER_YEAR)
    ts_utc = pd.to_datetime(hourly_mtm["close_ms"].to_numpy(dtype="int64"), unit="ms", utc=True)
    daily_pct = pd.Series(bar_pct, index=ts_utc).resample("1D").sum().to_numpy(dtype="float64")
    sh_d, so_d = _ann_sharpe_sortino(daily_pct, DAYS_PER_YEAR)

    dd_30d = _worst_rolling_dd(bar_pct, 30 * 24)
    dd_90d = _worst_rolling_dd(bar_pct, 90 * 24)

    years_arr = ts_utc.year.to_numpy(dtype="int64")
    all_years = sorted(set(DISCOVERY_YEARS) | set(years_arr.tolist()))
    by_year: dict[str, dict[str, Any]] = {}
    for yr in all_years:
        mask = years_arr == yr
        if not mask.any():
            by_year[str(yr)] = {
                "net_pct": 0.0,
                "net_R": 0.0,
                "max_dd_pct": 0.0,
                "sharpe_daily_ann": 0.0,
            }
            continue
        yr_pct = bar_pct[mask]
        yr_r = bar_r[mask]
        yr_dd, _ = _max_drawdown_pair(yr_pct)
        yr_daily = (
            pd.Series(yr_pct, index=ts_utc[mask]).resample("1D").sum().to_numpy(dtype="float64")
        )
        yr_sh_d, _ = _ann_sharpe_sortino(yr_daily, DAYS_PER_YEAR)
        by_year[str(yr)] = {
            "net_pct": float(np.sum(yr_pct)),
            "net_R": float(np.sum(yr_r)),
            "max_dd_pct": yr_dd,
            "sharpe_daily_ann": yr_sh_d,
        }

    co_dd_corr: dict[str, dict[str, float]] = {}
    co_dd_overlap: dict[str, dict[str, float]] = {}
    if not sleeve_mtm.empty:
        sl_cols = list(sleeve_mtm.columns)
        dd_frame = pd.DataFrame(index=sleeve_mtm.index)
        for col in sl_cols:
            cum = sleeve_mtm[col].to_numpy(dtype="float64").cumsum() / eq_base
            peak = np.maximum(0.0, np.maximum.accumulate(cum))
            dd_frame[col] = peak - cum
        corr_mat = dd_frame.corr()
        for c1 in sl_cols:
            co_dd_corr[c1] = {}
            co_dd_overlap[c1] = {}
            in_dd1 = dd_frame[c1].to_numpy(dtype="float64") > 0.005
            for c2 in sl_cols:
                val = corr_mat.loc[c1, c2]
                co_dd_corr[c1][c2] = 0.0 if pd.isna(val) else float(val)
                in_dd2 = dd_frame[c2].to_numpy(dtype="float64") > 0.005
                denom = int(np.sum(in_dd1 | in_dd2))
                co_dd_overlap[c1][c2] = (
                    float(np.sum(in_dd1 & in_dd2) / denom) if denom > 0 else 0.0
                )

    return {
        "hours": len(hourly_mtm),
        "net_pnl_usdt": net_pnl,
        "net_pct": net_pct,
        "max_dd_usdt": max_dd_usdt,
        "max_dd_pct": max_dd_pct,
        "net_over_dd": net_over_dd,
        "net_R": net_r,
        "max_dd_R": max_dd_r,
        "R_over_DD": r_over_dd,
        "sharpe_hourly_ann": sh_h,
        "sortino_hourly_ann": so_h,
        "sharpe_daily_ann": sh_d,
        "sortino_daily_ann": so_d,
        "worst_30d_rolling_dd_pct": dd_30d,
        "worst_90d_rolling_dd_pct": dd_90d,
        "by_year": by_year,
        "co_drawdown_matrix": co_dd_corr,
        "co_drawdown_overlap_0p5pct": co_dd_overlap,
    }


def simulate_l3_portfolio(
    bars_by_symbol: dict[str, pd.DataFrame],
    intents_df: pd.DataFrame,
    *,
    funding_by_symbol: dict[str, FundingLedger | pd.DataFrame] | None = None,
    account_equity_usdt: float = DEFAULT_ACCOUNT_EQUITY_USDT,
    base_notional_usdt: float | None = None,
    cost_bp_per_side: float = DEFAULT_COST_BP_PER_SIDE,
    adverse_funding_mult: float = 1.0,
    max_hold_ms: int = MAX_HOLD_MS,
    max_concurrent_legs: int = DEFAULT_MAX_CONCURRENT_LEGS,
    tie_break_mode: TieBreakMode = "priority_desc",
    intrabar_order: IntrabarOrder = "adverse_first",
    sizing_mode: SizingMode = "fixed_notional",
    target_daily_vol_pct: float = 0.02,
    raw_risk_pct: float = 0.01,
    vol_lookback_bars: int = 168,
    vol_floor_pct: float = 0.002,
    max_leg_leverage: float = 1.0,
    max_gross_leverage: float = 2.0,
    max_margin_leverage: float = 5.0,
    feasible_500_mode: bool = False,
    symbol_filters: dict[str, SymbolFilter] | None = None,
    allow_same_sleeve_symbol_overlap: bool = False,
    stop_loss_pct: float | None = None,
    take_profit_pct: float | None = None,
    trailing_stop_pct: float | None = None,
) -> L3SimulationResult:
    """Run causal multi-sleeve hourly MTM portfolio simulation with exact funding & costs."""
    if max_hold_ms > MAX_HOLD_MS:
        raise ValueError(f"max_hold_ms={max_hold_ms} exceeds hard 21d cap ({MAX_HOLD_MS})")
    if max_concurrent_legs < 1:
        raise ValueError("max_concurrent_legs must be >= 1")
    if account_equity_usdt <= 0.0:
        raise ValueError("account_equity_usdt must be > 0")

    eq_base = float(account_equity_usdt)
    base_notional = eq_base if base_notional_usdt is None else float(base_notional_usdt)
    cost_rate = float(cost_bp_per_side) / 10_000.0
    filters = BINANCE_USDM_FILTERS if symbol_filters is None else symbol_filters

    # Prepare bar arrays and strictly causal trailing daily vol per symbol.
    sym_data: dict[str, dict[str, Any]] = {}
    grid_parts: list[np.ndarray] = []
    for sym, raw_b in bars_by_symbol.items():
        b = _prepare_ohlc_bars(raw_b)
        if b.empty:
            continue
        oms = b["open_ms"].to_numpy(dtype="int64")
        cms = b["close_ms"].to_numpy(dtype="int64")
        opn = b["open"].to_numpy(dtype="float64")
        hig = b["high"].to_numpy(dtype="float64")
        low = b["low"].to_numpy(dtype="float64")
        cls = b["close"].to_numpy(dtype="float64")
        vol = _compute_causal_daily_vol(
            cls, oms, lookback_bars=vol_lookback_bars, vol_floor_pct=vol_floor_pct
        )
        sym_data[sym] = {
            "open_ms": oms,
            "close_ms": cms,
            "open": opn,
            "high": hig,
            "low": low,
            "close": cls,
            "vol": vol,
            "ts_to_idx": {int(t): i for i, t in enumerate(oms)},
        }
        grid_parts.append(oms)

    ledgers: dict[str, FundingLedger] = {}
    if funding_by_symbol is not None:
        for sym, obj in funding_by_symbol.items():
            led = _to_ledger(obj)
            if led is not None:
                ledgers[sym] = led

    if not grid_parts or intents_df.empty:
        empty_t = pd.DataFrame()
        empty_h = pd.DataFrame()
        empty_s = pd.DataFrame()
        empty_sk = pd.DataFrame()
        return L3SimulationResult(
            trades=empty_t,
            hourly_mtm=empty_h,
            sleeve_mtm=empty_s,
            skipped_orders=empty_sk,
            metrics=compute_mtm_diagnostics(empty_h, empty_s, account_equity_usdt=eq_base),
            feasibility={
                "feasible_500_mode": bool(feasible_500_mode),
                "account_equity_usdt": eq_base,
                "n_orders_submitted": 0,
                "n_orders_filled": 0,
                "n_orders_skipped": 0,
                "n_orders_clipped": 0,
                "skip_reasons": {},
                "peak_concurrent_legs": 0,
                "peak_gross_notional_usdt": 0.0,
                "peak_gross_leverage": 0.0,
                "peak_mtm_gross_leverage": 0.0,
                "peak_init_margin_usdt": 0.0,
                "peak_margin_usage_pct": 0.0,
                "min_equity_usdt": eq_base,
                "min_maint_margin_buffer_usdt": eq_base,
                "liquidation_breached": False,
            },
        )

    grid_open_ms = np.unique(np.concatenate(grid_parts))
    sleeves = sorted(intents_df["sleeve"].astype(str).unique().tolist())

    # Index intents by their exact k+1 open fill timestamp (`open_ms >= decision_ms`).
    required_cols = {"sleeve", "symbol", "decision_ms", "side"}
    missing = required_cols - set(intents_df.columns)
    if missing:
        raise ValueError(f"intents_df missing required columns: {sorted(missing)}")

    pending_by_open: dict[int, list[dict[str, Any]]] = {}
    skipped_records: list[dict[str, Any]] = []
    n_submitted = len(intents_df)

    for pos, row in enumerate(intents_df.itertuples(index=False)):
        sym = str(row.symbol)
        slv = str(row.sleeve)
        dec_ms = int(row.decision_ms)
        side = int(np.sign(float(row.side)))
        if side == 0 or sym not in sym_data:
            skipped_records.append(
                {"sleeve": slv, "symbol": sym, "decision_ms": dec_ms, "reason": "invalid_or_missing_symbol"}
            )
            continue
        oms = sym_data[sym]["open_ms"]
        fill_idx = int(np.searchsorted(oms, dec_ms, side="left"))
        if fill_idx >= len(oms):
            skipped_records.append(
                {"sleeve": slv, "symbol": sym, "decision_ms": dec_ms, "reason": "past_end_of_data"}
            )
            continue
        fill_open_ms = int(oms[fill_idx])
        assert fill_open_ms >= dec_ms, "Causal fill violated: fill_open_ms < decision_ms"

        raw_exit_dec = getattr(row, "exit_decision_ms", np.nan)
        planned_exit_ms = fill_open_ms + int(max_hold_ms)
        if pd.notna(raw_exit_dec):
            ex_dec = int(raw_exit_dec)
            ex_idx = int(np.searchsorted(oms, ex_dec, side="left"))
            if ex_idx < len(oms):
                planned_exit_ms = min(planned_exit_ms, int(oms[ex_idx]))
            else:
                planned_exit_ms = min(planned_exit_ms, int(sym_data[sym]["close_ms"][-1]))
        if planned_exit_ms <= fill_open_ms:
            planned_exit_ms = fill_open_ms + (
                int(sym_data[sym]["close_ms"][fill_idx] - fill_open_ms)
            )

        def _opt_float(row_obj: Any, attr: str, default: float | None) -> float | None:
            val = getattr(row_obj, attr, np.nan)
            if pd.notna(val):
                fval = float(val)
                return fval if fval > 0.0 else None
            return default

        ev_raw = getattr(row, "entry_vol_pct", np.nan)
        intent = {
            "intent_id": str(getattr(row, "intent_id", f"{slv}:{sym}:{pos}")),
            "sleeve": slv,
            "symbol": sym,
            "decision_ms": dec_ms,
            "fill_open_ms": fill_open_ms,
            "planned_exit_ms": int(planned_exit_ms),
            "side": side,
            "raw_weight": float(getattr(row, "raw_weight", 1.0)),
            "priority": float(getattr(row, "priority", 0.0)),
            "entry_vol_pct": float(ev_raw) if pd.notna(ev_raw) and float(ev_raw) > 0.0 else None,
            "stop_loss_pct": _opt_float(row, "stop_loss_pct", stop_loss_pct),
            "take_profit_pct": _opt_float(row, "take_profit_pct", take_profit_pct),
            "trailing_stop_pct": _opt_float(row, "trailing_stop_pct", trailing_stop_pct),
        }
        pending_by_open.setdefault(fill_open_ms, []).append(intent)

    # Simulation state.
    active: list[dict[str, Any]] = []
    closed_trades: list[dict[str, Any]] = []
    n_filled = 0
    n_clipped = 0

    n_grid = len(grid_open_ms)
    mtm_close_ms = np.empty(n_grid, dtype="int64")
    mtm_bar_pnl = np.zeros(n_grid, dtype="float64")
    mtm_bar_r = np.zeros(n_grid, dtype="float64")
    mtm_gross_notional = np.zeros(n_grid, dtype="float64")
    mtm_concurrent = np.zeros(n_grid, dtype="int32")
    mtm_init_margin = np.zeros(n_grid, dtype="float64")
    mtm_maint_margin = np.zeros(n_grid, dtype="float64")
    sleeve_pnl_mat = np.zeros((n_grid, len(sleeves)), dtype="float64")
    slv_to_col = {s: i for i, s in enumerate(sleeves)}

    def _funding_for(sym: str, side: int, start_ms: int, end_ms: int, entry_px: float, notional: float) -> float:
        led = ledgers.get(sym)
        if led is None or end_ms <= start_ms:
            return 0.0
        cf_pct, _, _ = led.cashflow(
            side=side,
            entry_ms=start_ms,
            exit_ms=end_ms,
            entry_price=entry_px,
            adverse_funding_mult=adverse_funding_mult,
        )
        return float(cf_pct * notional)

    def _finalize_trade(pos_obj: dict[str, Any], exit_ms: int, exit_px: float, reason: str, step_idx: int) -> None:
        hold_ms = int(exit_ms - pos_obj["entry_ms"])
        assert hold_ms <= max_hold_ms, f"Hold cap exceeded: {hold_ms / HOUR_MS:.2f}h"
        price_pnl = float(pos_obj["side"] * pos_obj["qty"] * (exit_px - pos_obj["entry_price"]))
        gross_pnl = price_pnl + float(pos_obj["cum_funding_usdt"])
        total_cost = float(pos_obj["entry_cost_usdt"] + pos_obj["exit_cost_usdt"])
        net_pnl = gross_pnl - total_cost
        unit_risk_usdt = float(pos_obj["unit_risk_usdt"])
        closed_trades.append(
            {
                "intent_id": pos_obj["intent_id"],
                "sleeve": pos_obj["sleeve"],
                "symbol": pos_obj["symbol"],
                "decision_ms": int(pos_obj["decision_ms"]),
                "entry_ms": int(pos_obj["entry_ms"]),
                "exit_ms": int(exit_ms),
                "side": int(pos_obj["side"]),
                "qty": float(pos_obj["qty"]),
                "notional_usdt": float(pos_obj["notional_usdt"]),
                "clipped": bool(pos_obj["clipped"]),
                "entry_price": float(pos_obj["entry_price"]),
                "exit_price": float(exit_px),
                "hold_h": float(hold_ms / HOUR_MS),
                "entry_vol_pct": float(pos_obj["entry_vol_pct"]),
                "unit_risk_usdt": unit_risk_usdt,
                "price_pnl_usdt": price_pnl,
                "funding_usdt": float(pos_obj["cum_funding_usdt"]),
                "cost_usdt": total_cost,
                "gross_pnl_usdt": gross_pnl,
                "net_pnl_usdt": net_pnl,
                "net_pct_on_notional": net_pnl / float(pos_obj["notional_usdt"]),
                "net_pct_on_equity": net_pnl / eq_base,
                "net_R": net_pnl / unit_risk_usdt if unit_risk_usdt > 0.0 else 0.0,
                "exit_reason": reason,
                "exit_grid_idx": int(step_idx),
            }
        )

    def _compute_size(intent: dict[str, Any], entry_vol: float) -> float:
        w = max(0.0, float(intent["raw_weight"]))
        cap = float(max_leg_leverage) * base_notional
        if sizing_mode == "fixed_notional":
            return min(cap, base_notional * w)
        if sizing_mode == "vol_target":
            denom = max(entry_vol, float(vol_floor_pct))
            return min(cap, base_notional * w * (float(target_daily_vol_pct) / denom))
        if sizing_mode == "fixed_risk_pct":
            stop = intent["stop_loss_pct"]
            denom = max(float(stop) if stop is not None else entry_vol, float(vol_floor_pct))
            return min(cap, base_notional * float(raw_risk_pct) * w / denom)
        raise ValueError(f"Unknown sizing_mode: {sizing_mode!r}")

    for t_idx, t_open in enumerate(grid_open_ms):
        t_open_i = int(t_open)
        bar_close_guess = t_open_i + HOUR_MS
        bar_pnl = 0.0
        bar_r = 0.0

        # 1) Exits at bar open (planned exit or 21d hard cap).
        still_open: list[dict[str, Any]] = []
        for pos_obj in active:
            sym = pos_obj["symbol"]
            sd = sym_data[sym]
            b_idx = sd["ts_to_idx"].get(t_open_i)
            cap_ms = pos_obj["entry_ms"] + int(max_hold_ms)
            if b_idx is not None and t_open_i >= min(pos_obj["planned_exit_ms"], cap_ms):
                ex_px = float(sd["open"][b_idx])
                ex_ms = t_open_i
                d_px = float(pos_obj["side"] * pos_obj["qty"] * (ex_px - pos_obj["last_mark_price"]))
                d_fund = _funding_for(
                    sym, pos_obj["side"], pos_obj["last_mark_ms"], ex_ms,
                    pos_obj["entry_price"], pos_obj["notional_usdt"],
                )
                ex_cost = float(pos_obj["notional_usdt"] * cost_rate)
                pos_obj["cum_funding_usdt"] += d_fund
                pos_obj["exit_cost_usdt"] = ex_cost
                delta = d_px + d_fund - ex_cost
                bar_pnl += delta
                bar_r += delta / pos_obj["unit_risk_usdt"]
                sleeve_pnl_mat[t_idx, slv_to_col[pos_obj["sleeve"]]] += delta
                reason = "max_hold" if t_open_i >= cap_ms else "planned_exit"
                _finalize_trade(pos_obj, ex_ms, ex_px, reason, t_idx)
            else:
                still_open.append(pos_obj)
        active = still_open

        # 2) Entries at bar open (k+1 open fill, deterministic tie-breaking).
        cands = pending_by_open.get(t_open_i)
        if cands:
            for intent in _sort_tie_break(cands, tie_break_mode):
                sym = intent["symbol"]
                slv = intent["sleeve"]
                if not allow_same_sleeve_symbol_overlap and any(
                    p["sleeve"] == slv and p["symbol"] == sym for p in active
                ):
                    skipped_records.append(
                        {"sleeve": slv, "symbol": sym, "decision_ms": intent["decision_ms"], "reason": "duplicate_open"}
                    )
                    continue
                if len(active) >= max_concurrent_legs:
                    skipped_records.append(
                        {"sleeve": slv, "symbol": sym, "decision_ms": intent["decision_ms"], "reason": "max_concurrent_legs"}
                    )
                    continue
                sd = sym_data[sym]
                b_idx = sd["ts_to_idx"][t_open_i]
                entry_px = float(sd["open"][b_idx])
                entry_vol = (
                    intent["entry_vol_pct"]
                    if intent["entry_vol_pct"] is not None
                    else float(sd["vol"][b_idx])
                )
                target_notional = _compute_size(intent, entry_vol)
                if target_notional <= 0.0:
                    skipped_records.append(
                        {"sleeve": slv, "symbol": sym, "decision_ms": intent["decision_ms"], "reason": "zero_size"}
                    )
                    continue

                clipped = False
                active_gross = sum(float(p["qty"] * p["last_mark_price"]) for p in active)
                headroom = float(max_gross_leverage) * eq_base - active_gross
                if headroom <= 0.0:
                    skipped_records.append(
                        {"sleeve": slv, "symbol": sym, "decision_ms": intent["decision_ms"], "reason": "max_gross_leverage"}
                    )
                    continue
                if target_notional > headroom:
                    target_notional = headroom
                    clipped = True

                flt = filters.get(sym, DEFAULT_ALT_FILTER)
                if feasible_500_mode:
                    raw_qty = target_notional / entry_px
                    qty = _floor_to_step(raw_qty, flt.step_size)
                    notional = qty * entry_px
                    if qty <= 0.0 or notional < flt.min_notional:
                        skipped_records.append(
                            {
                                "sleeve": slv,
                                "symbol": sym,
                                "decision_ms": intent["decision_ms"],
                                "reason": "below_min_notional",
                                "target_notional_usdt": target_notional,
                                "rounded_notional_usdt": notional,
                                "min_notional_usdt": flt.min_notional,
                            }
                        )
                        continue
                    if notional < target_notional * (1.0 - 1e-6):
                        clipped = True
                else:
                    qty = target_notional / entry_px
                    notional = target_notional

                if clipped:
                    n_clipped += 1
                en_cost = float(notional * cost_rate)
                unit_risk_usdt = max(notional * entry_vol, eq_base * float(vol_floor_pct) * 0.1)
                bar_pnl -= en_cost
                bar_r -= en_cost / unit_risk_usdt
                sleeve_pnl_mat[t_idx, slv_to_col[slv]] -= en_cost
                n_filled += 1
                active.append(
                    {
                        "intent_id": intent["intent_id"],
                        "sleeve": slv,
                        "symbol": sym,
                        "decision_ms": intent["decision_ms"],
                        "entry_ms": t_open_i,
                        "planned_exit_ms": intent["planned_exit_ms"],
                        "side": intent["side"],
                        "qty": qty,
                        "notional_usdt": notional,
                        "clipped": clipped,
                        "entry_price": entry_px,
                        "last_mark_price": entry_px,
                        "last_mark_ms": t_open_i,
                        "peak_fav_price": entry_px,
                        "entry_vol_pct": entry_vol,
                        "unit_risk_usdt": unit_risk_usdt,
                        "entry_cost_usdt": en_cost,
                        "exit_cost_usdt": 0.0,
                        "cum_funding_usdt": 0.0,
                        "maint_margin_rate": flt.maint_margin_rate,
                        "stop_loss_pct": intent["stop_loss_pct"],
                        "take_profit_pct": intent["take_profit_pct"],
                        "trailing_stop_pct": intent["trailing_stop_pct"],
                    }
                )

        # 3) Intrabar stop/target/trailing checks & 4) end-of-bar MTM.
        survivors: list[dict[str, Any]] = []
        gross_end = 0.0
        maint_end = 0.0
        for pos_obj in active:
            sym = pos_obj["symbol"]
            sd = sym_data[sym]
            b_idx = sd["ts_to_idx"].get(t_open_i)
            if b_idx is None:
                # Symbol missing on this grid timestamp: carry last mark flat.
                cur_notional = float(pos_obj["qty"] * pos_obj["last_mark_price"])
                gross_end += cur_notional
                maint_end += cur_notional * pos_obj["maint_margin_rate"]
                survivors.append(pos_obj)
                continue

            b_close_ms = int(sd["close_ms"][b_idx])
            bar_close_guess = b_close_ms
            b_high = float(sd["high"][b_idx])
            b_low = float(sd["low"][b_idx])
            b_close = float(sd["close"][b_idx])
            side = pos_obj["side"]
            ep = pos_obj["entry_price"]

            sl_pct = pos_obj["stop_loss_pct"]
            tp_pct = pos_obj["take_profit_pct"]
            tr_pct = pos_obj["trailing_stop_pct"]

            fav_ext = b_high if side == 1 else b_low
            if intrabar_order == "adverse_first":
                stop_px, stop_lbl, tp_px, tp_lbl = _check_intrabar_triggers(
                    ep=ep, side=side, b_high=b_high, b_low=b_low,
                    peak_ref=pos_obj["peak_fav_price"],
                    sl_pct=sl_pct, tp_pct=tp_pct, tr_pct=tr_pct,
                )
                trig_px, trig_lbl = (stop_px, stop_lbl) if stop_px is not None else (tp_px, tp_lbl)
                pos_obj["peak_fav_price"] = max(pos_obj["peak_fav_price"], fav_ext) if side == 1 else min(pos_obj["peak_fav_price"], fav_ext)
            elif intrabar_order == "favorable_first":
                new_peak = max(pos_obj["peak_fav_price"], fav_ext) if side == 1 else min(pos_obj["peak_fav_price"], fav_ext)
                stop_px, stop_lbl, tp_px, tp_lbl = _check_intrabar_triggers(
                    ep=ep, side=side, b_high=b_high, b_low=b_low,
                    peak_ref=new_peak,
                    sl_pct=sl_pct, tp_pct=tp_pct, tr_pct=tr_pct,
                )
                trig_px, trig_lbl = (tp_px, tp_lbl) if tp_px is not None else (stop_px, stop_lbl)
                pos_obj["peak_fav_price"] = new_peak
            else:
                raise ValueError(f"Unknown intrabar_order: {intrabar_order!r}")

            if trig_px is not None and trig_lbl is not None:
                ex_ms = t_open_i + max(1, (b_close_ms - t_open_i) // 2)
                d_px = float(side * pos_obj["qty"] * (trig_px - pos_obj["last_mark_price"]))
                d_fund = _funding_for(
                    sym, side, pos_obj["last_mark_ms"], ex_ms, ep, pos_obj["notional_usdt"]
                )
                ex_cost = float(pos_obj["notional_usdt"] * cost_rate)
                pos_obj["cum_funding_usdt"] += d_fund
                pos_obj["exit_cost_usdt"] = ex_cost
                delta = d_px + d_fund - ex_cost
                bar_pnl += delta
                bar_r += delta / pos_obj["unit_risk_usdt"]
                sleeve_pnl_mat[t_idx, slv_to_col[pos_obj["sleeve"]]] += delta
                _finalize_trade(pos_obj, ex_ms, trig_px, trig_lbl, t_idx)
                continue

            # Still open at bar close: mark to close & settle exact funding over (last_mark_ms, b_close_ms].
            d_px = float(side * pos_obj["qty"] * (b_close - pos_obj["last_mark_price"]))
            d_fund = _funding_for(
                sym, side, pos_obj["last_mark_ms"], b_close_ms, ep, pos_obj["notional_usdt"]
            )
            pos_obj["cum_funding_usdt"] += d_fund
            pos_obj["last_mark_price"] = b_close
            pos_obj["last_mark_ms"] = b_close_ms
            delta = d_px + d_fund
            bar_pnl += delta
            bar_r += delta / pos_obj["unit_risk_usdt"]
            sleeve_pnl_mat[t_idx, slv_to_col[pos_obj["sleeve"]]] += delta
            cur_notional = float(pos_obj["qty"] * b_close)
            gross_end += cur_notional
            maint_end += cur_notional * pos_obj["maint_margin_rate"]
            survivors.append(pos_obj)

        # Force-close remaining positions at end of unified grid.
        if t_idx == n_grid - 1 and survivors:
            for pos_obj in survivors:
                ex_cost = float(pos_obj["notional_usdt"] * cost_rate)
                pos_obj["exit_cost_usdt"] = ex_cost
                bar_pnl -= ex_cost
                bar_r -= ex_cost / pos_obj["unit_risk_usdt"]
                sleeve_pnl_mat[t_idx, slv_to_col[pos_obj["sleeve"]]] -= ex_cost
                _finalize_trade(
                    pos_obj,
                    pos_obj["last_mark_ms"],
                    pos_obj["last_mark_price"],
                    "end_of_data",
                    t_idx,
                )
            survivors = []
            gross_end = 0.0
            maint_end = 0.0

        active = survivors
        mtm_close_ms[t_idx] = bar_close_guess
        mtm_bar_pnl[t_idx] = bar_pnl
        mtm_bar_r[t_idx] = bar_r
        mtm_gross_notional[t_idx] = gross_end
        mtm_concurrent[t_idx] = len(active)
        mtm_init_margin[t_idx] = gross_end / max(float(max_margin_leverage), 1e-9)
        mtm_maint_margin[t_idx] = maint_end

    equity_curve = eq_base + np.cumsum(mtm_bar_pnl)
    hourly_mtm = pd.DataFrame(
        {
            "open_ms": grid_open_ms,
            "close_ms": mtm_close_ms,
            "bar_pnl_usdt": mtm_bar_pnl,
            "bar_pct": mtm_bar_pnl / eq_base,
            "bar_R": mtm_bar_r,
            "equity_usdt": equity_curve,
            "gross_notional_usdt": mtm_gross_notional,
            "concurrent_legs": mtm_concurrent,
            "init_margin_usdt": mtm_init_margin,
            "maint_margin_usdt": mtm_maint_margin,
        }
    )
    sleeve_mtm = pd.DataFrame(sleeve_pnl_mat, columns=sleeves)
    trades_df = pd.DataFrame(closed_trades)
    skipped_df = pd.DataFrame(skipped_records)

    metrics = compute_mtm_diagnostics(hourly_mtm, sleeve_mtm, account_equity_usdt=eq_base)
    metrics["trades"] = len(trades_df)
    metrics["cost_bp_per_side"] = float(cost_bp_per_side)
    metrics["adverse_funding_mult"] = float(adverse_funding_mult)
    metrics["tie_break_mode"] = tie_break_mode
    metrics["intrabar_order"] = intrabar_order
    metrics["sizing_mode"] = sizing_mode

    eq_safe = np.maximum(equity_curve, 1e-9)
    maint_buffer = equity_curve - mtm_maint_margin
    skip_reasons = (
        skipped_df["reason"].value_counts().to_dict() if not skipped_df.empty else {}
    )
    feasibility = {
        "feasible_500_mode": bool(feasible_500_mode),
        "account_equity_usdt": eq_base,
        "base_notional_usdt": base_notional,
        "n_orders_submitted": int(n_submitted),
        "n_orders_filled": int(n_filled),
        "n_orders_skipped": len(skipped_df),
        "n_orders_clipped": int(n_clipped),
        "skip_reasons": {str(k): int(v) for k, v in skip_reasons.items()},
        "peak_concurrent_legs": int(mtm_concurrent.max()) if len(mtm_concurrent) else 0,
        "peak_gross_notional_usdt": float(mtm_gross_notional.max()) if len(mtm_gross_notional) else 0.0,
        "peak_gross_leverage": float(mtm_gross_notional.max() / eq_base) if len(mtm_gross_notional) else 0.0,
        "peak_mtm_gross_leverage": float(np.max(mtm_gross_notional / eq_safe)) if len(mtm_gross_notional) else 0.0,
        "peak_init_margin_usdt": float(mtm_init_margin.max()) if len(mtm_init_margin) else 0.0,
        "peak_margin_usage_pct": float(np.max(mtm_init_margin / eq_safe)) if len(mtm_init_margin) else 0.0,
        "min_equity_usdt": float(equity_curve.min()) if len(equity_curve) else eq_base,
        "min_maint_margin_buffer_usdt": float(maint_buffer.min()) if len(maint_buffer) else eq_base,
        "liquidation_breached": bool((maint_buffer <= 0.0).any()) if len(maint_buffer) else False,
    }
    return L3SimulationResult(
        trades=trades_df,
        hourly_mtm=hourly_mtm,
        sleeve_mtm=sleeve_mtm,
        skipped_orders=skipped_df,
        metrics=metrics,
        feasibility=feasibility,
    )


def block_bootstrap_tail_ci(
    returns: Sequence[float] | np.ndarray,
    *,
    block_size: int = 168,
    n_boot: int = 1000,
    seed: int = 42,
    percentiles: Sequence[float] = (5.0, 10.0, 50.0, 95.0),
) -> dict[str, Any]:
    """Moving-block bootstrap lower-tail CIs on cumulative Net% and Net/DD (R/DD proxy)."""
    rets = np.asarray(returns, dtype="float64")
    n = len(rets)
    if n < 2 or n_boot < 1:
        return {
            "n_obs": int(n),
            "n_boot": 0,
            "block_size": int(block_size),
            "net_pct_quantiles": {},
            "r_over_dd_quantiles": {},
            "lower_tail_5_net_pct": 0.0,
            "lower_tail_10_net_pct": 0.0,
            "lower_tail_5_r_over_dd": 0.0,
            "lower_tail_10_r_over_dd": 0.0,
            "prob_net_pct_positive": 0.0,
        }

    blk = max(1, min(int(block_size), n))
    n_blocks = math.ceil(n / blk)
    max_start = max(1, n - blk + 1)
    rng = np.random.default_rng(seed)

    boot_net = np.empty(n_boot, dtype="float64")
    boot_rdd = np.empty(n_boot, dtype="float64")
    for b in range(n_boot):
        starts = rng.integers(0, max_start, size=n_blocks)
        idx = np.concatenate([np.arange(s, s + blk) for s in starts])[:n]
        sample = rets[idx]
        total = float(np.sum(sample))
        dd, _ = _max_drawdown_pair(sample)
        boot_net[b] = total
        boot_rdd[b] = (total / dd) if dd > 0.0 else (0.0 if total <= 0.0 else float("inf"))

    net_q = {f"p{int(p)}": float(np.quantile(boot_net, p / 100.0)) for p in percentiles}
    finite_rdd = boot_rdd[np.isfinite(boot_rdd)]
    rdd_q = (
        {f"p{int(p)}": float(np.quantile(finite_rdd, p / 100.0)) for p in percentiles}
        if len(finite_rdd)
        else {f"p{int(p)}": 0.0 for p in percentiles}
    )
    return {
        "n_obs": int(n),
        "n_boot": int(n_boot),
        "block_size": int(blk),
        "observed_net_pct": float(np.sum(rets)),
        "net_pct_quantiles": net_q,
        "r_over_dd_quantiles": rdd_q,
        "lower_tail_5_net_pct": float(np.quantile(boot_net, 0.05)),
        "lower_tail_10_net_pct": float(np.quantile(boot_net, 0.10)),
        "lower_tail_5_r_over_dd": float(np.quantile(finite_rdd, 0.05)) if len(finite_rdd) else 0.0,
        "lower_tail_10_r_over_dd": float(np.quantile(finite_rdd, 0.10)) if len(finite_rdd) else 0.0,
        "prob_net_pct_positive": float(np.mean(boot_net > 0.0)),
    }


def run_collision_invariance_2x2(
    bars_by_symbol: dict[str, pd.DataFrame],
    intents_df: pd.DataFrame,
    *,
    tie_break_pair: tuple[TieBreakMode, TieBreakMode] = ("priority_desc", "priority_asc"),
    **sim_kwargs: Any,
) -> dict[str, Any]:
    """2x2 collision-invariance test: tie-break order x intrabar stop/target ordering."""
    cells: dict[str, dict[str, Any]] = {}
    nets: list[float] = []
    rdds: list[float] = []
    for tb in tie_break_pair:
        for io in ("adverse_first", "favorable_first"):
            res = simulate_l3_portfolio(
                bars_by_symbol,
                intents_df,
                tie_break_mode=tb,
                intrabar_order=io,  # type: ignore[arg-type]
                **sim_kwargs,
            )
            key = f"{tb}|{io}"
            m = res.metrics
            cells[key] = {
                "trades": m["trades"],
                "net_pct": m["net_pct"],
                "net_R": m["net_R"],
                "R_over_DD": m["R_over_DD"],
                "max_dd_pct": m["max_dd_pct"],
                "sharpe_daily_ann": m["sharpe_daily_ann"],
            }
            nets.append(float(m["net_pct"]))
            if m["R_over_DD"] is not None:
                rdds.append(float(m["R_over_DD"]))

    min_net, max_net = min(nets), max(nets)
    denom = max(abs(max_net), abs(min_net), 1e-9)
    return {
        "cells": cells,
        "delta_net_pct": float(max_net - min_net),
        "delta_r_over_dd": float(max(rdds) - min(rdds)) if rdds else 0.0,
        "relative_spread_pct": float((max_net - min_net) / denom),
        "all_cells_positive": bool(all(x > 0.0 for x in nets)),
        "sign_invariant": bool(all(x > 0.0 for x in nets) or all(x < 0.0 for x in nets)),
    }


def estimate_effective_trials_meff(
    returns_df: pd.DataFrame | np.ndarray,
) -> dict[str, Any]:
    """Estimate effective number of independent trials (M_eff) from strategy return matrix."""
    arr = (
        returns_df.to_numpy(dtype="float64")
        if isinstance(returns_df, pd.DataFrame)
        else np.asarray(returns_df, dtype="float64")
    )
    if arr.ndim == 1:
        return {"n_strategies": 1, "m_eff": 1.0, "m_eff_avg_corr": 1.0, "mean_offdiag_corr": 0.0}
    n_obs, n_strat = arr.shape
    if n_strat <= 1 or n_obs < 2:
        return {
            "n_strategies": int(n_strat),
            "m_eff": float(max(1, n_strat)),
            "m_eff_avg_corr": float(max(1, n_strat)),
            "mean_offdiag_corr": 0.0,
        }
    # Drop zero-variance columns so correlation matrix is well-defined.
    stds = np.nanstd(arr, axis=0)
    keep = stds > 1e-12
    clean = arr[:, keep]
    m = clean.shape[1]
    if m <= 1:
        return {
            "n_strategies": int(n_strat),
            "m_eff": 1.0,
            "m_eff_avg_corr": 1.0,
            "mean_offdiag_corr": 1.0,
        }
    corr = np.corrcoef(clean, rowvar=False)
    corr = np.nan_to_num(corr, nan=0.0)
    np.fill_diagonal(corr, 1.0)
    eigs = np.maximum(np.linalg.eigvalsh(corr), 0.0)
    eig_sum = float(np.sum(eigs))
    eig_sq = float(np.sum(eigs * eigs))
    m_eff_pr = (eig_sum * eig_sum) / eig_sq if eig_sq > 0.0 else 1.0

    off_idx = ~np.eye(m, dtype=bool)
    mean_corr = float(np.mean(corr[off_idx]))
    m_eff_corr = 1.0 + (m - 1.0) * (1.0 - max(0.0, mean_corr))
    return {
        "n_strategies": int(n_strat),
        "n_non_constant": int(m),
        "m_eff": float(max(1.0, min(float(m), m_eff_pr))),
        "m_eff_avg_corr": float(max(1.0, min(float(m), m_eff_corr))),
        "mean_offdiag_corr": mean_corr,
    }


def compute_deflated_sharpe_ratio(
    observed_sr: float,
    *,
    n_obs: int,
    n_trials: int = 1,
    skew: float = 0.0,
    excess_kurtosis: float = 0.0,
    sr_trials_var: float | None = None,
    annualization_factor: float = 1.0,
    effective_trials_m_eff: float | None = None,
) -> dict[str, Any]:
    """Bailey & Lopez de Prado (2014) Deflated Sharpe Ratio (DSR).

    Args:
        observed_sr: Sharpe ratio in annualized units when `annualization_factor != 1.0`,
            else per-period Sharpe.
        n_obs: Number of return observations (T) in the evaluation sample.
        n_trials: Total trial count N (overridden by `effective_trials_m_eff` if provided).
        skew: Sample skewness (gamma_3; 0.0 for normal).
        excess_kurtosis: Sample excess kurtosis (gamma_4 - 3; 0.0 for normal).
        sr_trials_var: Variance of per-period Sharpe ratios across trials. Defaults to the
            theoretical null variance `1 / (T - 1)` if omitted.
        annualization_factor: Periods per year (e.g. 365 for daily crypto, 1 if per-period SR).
        effective_trials_m_eff: Effective independent trials M_eff (overrides `n_trials`).
    """
    if n_obs < 3:
        raise ValueError("n_obs must be >= 3")
    if annualization_factor <= 0.0:
        raise ValueError("annualization_factor must be > 0")
    m_eff = float(effective_trials_m_eff if effective_trials_m_eff is not None else n_trials)
    m_eff = max(1.0, m_eff)

    sqrt_ann = math.sqrt(float(annualization_factor))
    sr = float(observed_sr) / sqrt_ann
    kurt = 3.0 + float(excess_kurtosis)

    if sr_trials_var is not None:
        sr_var = max(0.0, float(sr_trials_var))
        sr_var_source = "provided"
    else:
        sr_var = 1.0 / float(n_obs - 1)
        sr_var_source = "null_theoretical"

    if m_eff <= 1.0 or sr_var == 0.0:
        sr_star = 0.0
    else:
        p1 = min(1.0 - 1e-12, max(1e-12, 1.0 - 1.0 / m_eff))
        p2 = min(1.0 - 1e-12, max(1e-12, 1.0 - 1.0 / (m_eff * math.e)))
        z_max = (1.0 - EULER_GAMMA) * _norm_ppf(p1) + EULER_GAMMA * _norm_ppf(p2)
        sr_star = math.sqrt(sr_var) * z_max

    denom_var = (1.0 - float(skew) * sr + ((kurt - 1.0) / 4.0) * sr * sr) / float(n_obs - 1)
    sigma_sr = math.sqrt(max(denom_var, 1e-18))
    z_stat = (sr - sr_star) / sigma_sr
    dsr = _norm_cdf(z_stat)
    return {
        "dsr": float(dsr),
        "z_stat": float(z_stat),
        "sr_per_period": float(sr),
        "sr_star_per_period": float(sr_star),
        "sr_star_annualized": float(sr_star * sqrt_ann),
        "observed_sr_annualized": float(observed_sr),
        "m_eff_used": float(m_eff),
        "n_obs": int(n_obs),
        "skew": float(skew),
        "excess_kurtosis": float(excess_kurtosis),
        "sr_var_used": float(sr_var),
        "sr_var_source": sr_var_source,
    }


def run_cost_and_funding_stress_suite(
    bars_by_symbol: dict[str, pd.DataFrame],
    intents_df: pd.DataFrame,
    *,
    cost_bps: Sequence[float] = DEFAULT_COST_STRESS_BPS,
    funding_mults: Sequence[float] = (1.0, 2.0),
    **sim_kwargs: Any,
) -> dict[str, dict[str, Any]]:
    """Evaluate portfolio across cost stress (10/15/20 bp/s) x funding stress (1x/2x)."""
    grid: dict[str, dict[str, Any]] = {}
    for cbp in cost_bps:
        for fm in funding_mults:
            res = simulate_l3_portfolio(
                bars_by_symbol,
                intents_df,
                cost_bp_per_side=float(cbp),
                adverse_funding_mult=float(fm),
                **sim_kwargs,
            )
            key = f"cost_{cbp:g}bp_fund_{fm:g}x"
            grid[key] = {
                "trades": res.metrics["trades"],
                "net_pct": res.metrics["net_pct"],
                "net_R": res.metrics["net_R"],
                "R_over_DD": res.metrics["R_over_DD"],
                "max_dd_pct": res.metrics["max_dd_pct"],
                "sharpe_daily_ann": res.metrics["sharpe_daily_ann"],
                "liquidation_breached": res.feasibility["liquidation_breached"],
            }
    return grid


# =============================================================================
# V2 Shared Event-Driven Replay Engine, Risk Bound, Dual Accounts & E/G/O/X
# =============================================================================

AccountMode = Literal["ECONOMIC", "EXECUTION"]
IntentRole = Literal["alpha", "hedge", "safety", "terminal"]
RulePrecisionStatus = Literal["EXACT_HISTORICAL", "APPROXIMATE_SCENARIO"]
MarginProvenanceStatus = Literal[
    "EVIDENCED_HISTORICAL", "DOCUMENTED_DOMINATING_BOUND", "UNVERIFIED"
]


def _to_dec(value: float | str | Decimal) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _dec_floor_abs_toward_zero(signed_qty: Decimal, step_size: Decimal) -> Decimal:
    """Round signed target quantity toward zero on an exact Decimal step grid."""
    if signed_qty == 0 or step_size <= 0:
        return Decimal("0")
    sign = Decimal("1") if signed_qty > 0 else Decimal("-1")
    steps = (abs(signed_qty) / step_size).to_integral_value(rounding=ROUND_DOWN)
    return sign * steps * step_size


def _dec_round_tick(price: Decimal, tick_size: Decimal) -> Decimal:
    if tick_size <= 0:
        return price
    steps = (price / tick_size).to_integral_value(rounding=ROUND_DOWN)
    return steps * tick_size


def first_slot_strictly_after(release_ms: int) -> int:
    """Return the first scheduled UTC 5m grid open strictly greater than release_ms."""
    return ((int(release_ms) // FIVE_MIN_MS) + 1) * FIVE_MIN_MS


def can_complete_before_end(
    decision_ms: int,
    *,
    latency_ms: int = 0,
    hold_ms: int = 0,
    authorized_end_ms: int = DEV_CUTOFF_MS,
) -> bool:
    """Ex-ante calendar check that entry, hold, terminal exit slot, and bar availability < end."""
    cap = min(int(authorized_end_ms), DEV_CUTOFF_MS)
    entry_rel = int(decision_ms) + max(0, int(latency_ms))
    entry_slot = first_slot_strictly_after(entry_rel)
    if entry_slot + FIVE_MIN_MS >= cap:
        return False
    exit_dec = entry_slot + max(0, int(hold_ms))
    exit_rel = exit_dec + max(0, int(latency_ms))
    exit_slot = first_slot_strictly_after(exit_rel)
    return (exit_slot + FIVE_MIN_MS) < cap


@dataclass(frozen=True, slots=True)
class ModelRef:
    """Optional causal model timing envelope validated by the engine before Alpha decisions."""

    model_id: str
    model_version: str
    fit_cutoff_ms: int
    fit_completed_ms: int
    valid_from_ms: int
    max_label_end_ms: int
    max_label_available_ms: int
    max_training_input_available_ms: int
    model_digest: str
    expires_at_ms: int | None = None

    def validate_envelope(self) -> tuple[bool, tuple[str, ...]]:
        reasons: list[str] = []
        ts_fields = (
            ("fit_cutoff_ms", self.fit_cutoff_ms),
            ("fit_completed_ms", self.fit_completed_ms),
            ("valid_from_ms", self.valid_from_ms),
            ("max_label_end_ms", self.max_label_end_ms),
            ("max_label_available_ms", self.max_label_available_ms),
            ("max_training_input_available_ms", self.max_training_input_available_ms),
        )
        for name, val in ts_fields:
            if int(val) >= DEV_CUTOFF_MS:
                reasons.append(f"model_envelope_wall_violation:{name}")
        max_train = max(
            int(self.max_label_end_ms),
            int(self.max_label_available_ms),
            int(self.max_training_input_available_ms),
        )
        if max_train > int(self.fit_cutoff_ms):
            reasons.append("model_training_leak_past_fit_cutoff")
        if int(self.fit_cutoff_ms) > int(self.fit_completed_ms):
            reasons.append("model_completed_before_fit_cutoff")
        if int(self.fit_completed_ms) > int(self.valid_from_ms):
            reasons.append("model_valid_before_fit_completed")
        if self.expires_at_ms is not None and int(self.expires_at_ms) < int(self.valid_from_ms):
            reasons.append("model_expires_before_valid_from")
        return len(reasons) == 0, tuple(reasons)

    def validate_at_decision(self, decision_ms: int) -> tuple[bool, tuple[str, ...]]:
        ok_env, env_reasons = self.validate_envelope()
        reasons = list(env_reasons)
        dec = int(decision_ms)
        if dec >= DEV_CUTOFF_MS:
            reasons.append("decision_at_or_after_wall")
        if dec < int(self.fit_completed_ms) or dec < int(self.valid_from_ms):
            reasons.append("late_model_use")
        if self.expires_at_ms is not None and dec > int(self.expires_at_ms):
            reasons.append("expired_model_use")
        return (ok_env and len(reasons) == 0), tuple(dict.fromkeys(reasons))


@dataclass(frozen=True, slots=True)
class MarketFilterRule:
    """Explicit time-bounded market execution filter rule with full provenance (no generic guess)."""

    symbol: str
    step_size: Decimal
    tick_size: Decimal
    min_qty: Decimal
    max_qty: Decimal
    min_notional: Decimal
    effective_start_ms: int
    effective_end_ms: int
    published_ms: int
    rule_source: str
    rule_hash: str
    precision_status: RulePrecisionStatus = "EXACT_HISTORICAL"
    contract_multiplier: Decimal = Decimal("1")
    price_ref_convention: Literal["asof_known_close", "tick_rounded_known_close"] = (
        "asof_known_close"
    )
    dust_policy: Literal["close_residual_to_zero", "reject_dust_residual"] = (
        "close_residual_to_zero"
    )
    reduce_only_bypasses_min_notional: bool = True

    def __post_init__(self) -> None:
        assert_dev_24_symbol(self.symbol)
        for attr in ("step_size", "tick_size", "min_qty", "max_qty", "min_notional", "contract_multiplier"):
            val = _to_dec(getattr(self, attr))
            object.__setattr__(self, attr, val)
        if self.step_size <= 0 or self.tick_size <= 0 or self.max_qty <= 0 or self.contract_multiplier <= 0:
            raise ValueError(f"Non-positive market filter parameter on {self.symbol}")
        if self.min_qty < 0 or self.min_notional < 0:
            raise ValueError(f"Negative min_qty or min_notional on {self.symbol}")
        if int(self.effective_start_ms) >= int(self.effective_end_ms):
            raise ValueError(f"Empty effective window on MarketFilterRule for {self.symbol}")
        if int(self.published_ms) >= DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(
                f"MarketFilterRule published_ms={self.published_ms} >= W={DEV_CUTOFF_MS}"
            )
        if not self.rule_source or not self.rule_hash:
            raise ValueError(f"MarketFilterRule for {self.symbol} requires rule_source and rule_hash")


class MarketRuleSchedule:
    """Time-varying market filter schedule with causal publication and gap disclosure."""

    def __init__(self, rules: Sequence[MarketFilterRule] = ()) -> None:
        grouped: dict[str, list[MarketFilterRule]] = {}
        for r in rules:
            grouped.setdefault(r.symbol, []).append(r)
        self._by_symbol: dict[str, tuple[MarketFilterRule, ...]] = {}
        for sym, lst in grouped.items():
            lst.sort(key=lambda r: (r.effective_start_ms, r.published_ms, r.rule_hash))
            self._by_symbol[sym] = tuple(lst)

    def rule_at(
        self, symbol: str, effective_ms: int, *, asof_ms: int | None = None
    ) -> MarketFilterRule | None:
        """Return effective published rule at effective_ms known <= asof_ms, or None (no fallback)."""
        eff = int(effective_ms)
        asof = eff if asof_ms is None else int(asof_ms)
        candidates = [
            r
            for r in self._by_symbol.get(str(symbol), ())
            if r.published_ms <= asof and r.effective_start_ms <= eff < r.effective_end_ms
        ]
        if not candidates:
            return None
        return candidates[-1]

    def multiplier_for(self, symbol: str, at_ms: int) -> float:
        r = self.rule_at(symbol, at_ms, asof_ms=at_ms)
        return float(r.contract_multiplier) if r is not None else 1.0

    def coverage_gaps(self, symbol: str, start_ms: int, end_ms: int) -> list[tuple[int, int]]:
        """Report exact [start, end) intervals lacking an effective market filter rule."""
        rules = [
            r
            for r in self._by_symbol.get(str(symbol), ())
            if r.effective_end_ms > int(start_ms) and r.effective_start_ms < int(end_ms)
        ]
        if not rules:
            return [(int(start_ms), int(end_ms))]
        cursor = int(start_ms)
        gaps: list[tuple[int, int]] = []
        for r in rules:
            if r.effective_start_ms > cursor:
                gaps.append((cursor, min(r.effective_start_ms, int(end_ms))))
            cursor = max(cursor, min(r.effective_end_ms, int(end_ms)))
        if cursor < int(end_ms):
            gaps.append((cursor, int(end_ms)))
        return gaps

    def schedule_digest(self) -> str:
        payload = {
            sym: [
                {
                    **{k: str(v) if isinstance(v, Decimal) else v for k, v in asdict(r).items()}
                }
                for r in rules
            ]
            for sym, rules in sorted(self._by_symbol.items())
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class MarginTierSpec:
    """Single notional bracket tier for initial and maintenance margin."""

    max_notional_usdt: float
    init_margin_rate: float
    maint_margin_rate: float
    maint_amount_usdt: float = 0.0

    def __post_init__(self) -> None:
        if self.max_notional_usdt <= 0.0:
            raise ValueError("max_notional_usdt must be > 0")
        if not (0.0 < self.maint_margin_rate <= self.init_margin_rate <= 1.0):
            raise ValueError(
                f"Require 0 < maint_margin_rate ({self.maint_margin_rate}) <= "
                f"init_margin_rate ({self.init_margin_rate}) <= 1"
            )
        if self.maint_amount_usdt < 0.0:
            raise ValueError("maint_amount_usdt must be >= 0")


@dataclass(frozen=True, slots=True)
class SymbolMarginSchedule:
    """Tiered margin schedule with explicit provenance (no unverified margin may certify)."""

    symbol: str
    tiers: tuple[MarginTierSpec, ...]
    provenance_status: MarginProvenanceStatus
    source_id: str
    source_hash: str
    effective_start_ms: int = 0
    effective_end_ms: int = DEV_CUTOFF_MS

    def __post_init__(self) -> None:
        assert_dev_24_symbol(self.symbol)
        if not self.tiers:
            raise ValueError(f"SymbolMarginSchedule for {self.symbol} requires >= 1 tier")
        if int(self.effective_start_ms) >= int(self.effective_end_ms):
            raise ValueError(
                f"SymbolMarginSchedule for {self.symbol} requires "
                f"effective_start_ms ({self.effective_start_ms}) < effective_end_ms ({self.effective_end_ms})"
            )
        ordered = tuple(sorted(self.tiers, key=lambda t: t.max_notional_usdt))
        object.__setattr__(self, "tiers", ordered)

    def is_effective_at(self, at_ms: int) -> bool:
        """Return True iff at_ms lies within [effective_start_ms, effective_end_ms)."""
        t = int(at_ms)
        return int(self.effective_start_ms) <= t < int(self.effective_end_ms)

    def worst_tier_margin(
        self,
        eval_notional_usdt: float,
        *,
        interval_min_notional_usdt: float | None = None,
        interval_max_notional_usdt: float | None = None,
    ) -> tuple[float, float, int]:
        """Compute conservative (init_margin, maint_margin, tier_idx) across worst applicable tier."""
        n_eval = max(0.0, float(eval_notional_usdt))
        if n_eval <= 0.0:
            return 0.0, 0.0, 0
        n_lo = n_eval if interval_min_notional_usdt is None else max(0.0, float(interval_min_notional_usdt))
        n_hi = n_eval if interval_max_notional_usdt is None else max(n_eval, float(interval_max_notional_usdt))

        # Find all brackets intersecting [n_lo, n_hi], defaulting to top tier if notional exceeds max.
        spanned: list[tuple[int, MarginTierSpec]] = []
        prev_cap = 0.0
        for idx, tier in enumerate(self.tiers):
            if n_hi > prev_cap and n_lo <= tier.max_notional_usdt:
                spanned.append((idx, tier))
            prev_cap = tier.max_notional_usdt
        if not spanned or n_hi > self.tiers[-1].max_notional_usdt:
            spanned.append((len(self.tiers) - 1, self.tiers[-1]))

        worst_idx = max(idx for idx, _ in spanned)
        worst_im = max(n_hi * t.init_margin_rate for _, t in spanned)
        worst_mm = max(
            max(0.0, n_hi * t.maint_margin_rate - t.maint_amount_usdt)
            for _, t in spanned
        )
        return float(worst_im), float(worst_mm), int(worst_idx)


@dataclass(frozen=True, slots=True)
class TargetOrderIntent:
    """Minimal V2 policy decision output: precommitted signed target units + metadata."""

    intent_id: str
    group_id: str
    symbol: str
    target_units: float
    decision_ms: int
    release_ms: int
    reason: str
    expiry_ms: int | None = None
    role: IntentRole = "alpha"
    sleeve: str = "default"
    cohort_id: str | None = None
    reduction_fraction: float | None = None
    reference_price: float | None = None
    initial_risk_usdt: float | None = None
    priority: float = 0.0
    supersedes_intent_id: str | None = None

    def __post_init__(self) -> None:
        assert_dev_24_symbol(self.symbol)
        if not math.isfinite(float(self.target_units)):
            raise ValueError(f"Non-finite target_units={self.target_units}")
        if int(self.decision_ms) >= DEV_CUTOFF_MS or int(self.release_ms) >= DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(
                f"TargetOrderIntent violates strict < W: decision={self.decision_ms}, release={self.release_ms}"
            )
        if int(self.release_ms) < int(self.decision_ms):
            raise ValueError(
                f"release_ms ({self.release_ms}) < decision_ms ({self.decision_ms})"
            )
        if self.reduction_fraction is not None and not (0.0 < float(self.reduction_fraction) <= 1.0):
            raise ValueError(
                f"reduction_fraction must be in (0, 1], got {self.reduction_fraction}"
            )


@dataclass(frozen=True, slots=True)
class PositionSnapshot:
    """Read-only snapshot of one symbol's confirmed filled position exposed to decide()."""

    symbol: str
    instrument_id: str
    signed_units: float
    avg_entry_price: float
    multiplier: float
    asof_mark_price: float
    unrealized_pnl_usdt: float
    continuous_exposure_start_ms: int | None
    exposure_age_ms: int
    role: str
    cohort_id: str | None


@dataclass(frozen=True, slots=True)
class MarginSnapshot:
    """Read-only as-of margin snapshot exposed to decide()."""

    asof_ms: int
    equity_usdt: float
    confirmed_cash_usdt: float
    usable_cash_usdt: float
    gross_notional_usdt: float
    init_margin_usdt: float
    maint_margin_usdt: float
    close_reserve_usdt: float
    maint_headroom_usdt: float
    leverage: float


@dataclass(frozen=True, slots=True)
class FilledAccountState:
    """Read-only account state exposed to decide() (strictly this account's own fills)."""

    run_id: str
    account_id: str
    account_mode: AccountMode
    asof_ms: int
    initial_capital_usdt: float
    confirmed_cash_usdt: float
    usable_cash_usdt: float
    pending_funding_debits_usdt: float
    unreleased_funding_credits_usdt: float
    positions: Mapping[str, PositionSnapshot]
    pending_targets: tuple[TargetOrderIntent, ...]
    margin_snapshot: MarginSnapshot


@dataclass(frozen=True, slots=True)
class AsofMarketView:
    """Strictly causal market snapshot exposed to decide() at decision_ms (< W)."""

    decision_ms: int
    authorized_end_ms: int
    bars_5m: Mapping[str, pd.DataFrame]
    bars_by_frame: Mapping[str, Mapping[str, pd.DataFrame]]
    reference_prices: Mapping[str, float]
    venue_status: Mapping[str, VenueStatusSnapshot]
    feature_readiness: Mapping[str, FeatureReadinessSnapshot]
    funding_features: Mapping[str, pd.DataFrame]


DecisionFn = Callable[
    [AsofMarketView, FilledAccountState, ModelRef | None],
    Sequence[TargetOrderIntent],
]
SafetyDecisionFn = Callable[
    [AsofMarketView, FilledAccountState],
    Sequence[TargetOrderIntent],
]


@dataclass(frozen=True, slots=True)
class V2ReplayConfig:
    """Configuration for one V2 shared event-driven replay."""

    run_id: str
    account_id: str
    account_mode: AccountMode
    initial_capital_usdt: float
    authorized_start_ms: int
    authorized_end_ms: int
    cost_bp_per_side: float = DEFAULT_COST_BP_PER_SIDE
    close_reserve_bp: float | None = None
    adverse_funding_mult: float = 1.0
    funding_boundary_shift_ms: int = 0
    decision_clock_ms: int = HOUR_MS
    default_latency_ms: int = 0
    max_account_slot_participation: float = MAX_ACCOUNT_SLOT_PARTICIPATION
    require_terminal_flat: bool = True
    allow_approximate_filters: bool = True
    expose_frames: tuple[Literal["5m", "15m", "1h", "4h", "1d"], ...] = ("5m", "1h")
    data_digest: str = ""

    def __post_init__(self) -> None:
        if float(self.initial_capital_usdt) <= 0.0:
            raise ValueError("initial_capital_usdt must be > 0")
        if int(self.authorized_start_ms) >= int(self.authorized_end_ms):
            raise ValueError("authorized_start_ms must be < authorized_end_ms")
        if int(self.authorized_end_ms) > DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(
                f"authorized_end_ms={self.authorized_end_ms} > W={DEV_CUTOFF_MS}"
            )
        if float(self.cost_bp_per_side) < 0.0:
            raise ValueError("cost_bp_per_side must be >= 0")

    def effective_close_reserve_bp(self) -> float:
        if self.close_reserve_bp is not None:
            return float(self.close_reserve_bp)
        return max(float(self.cost_bp_per_side), DEFAULT_COST_BP_PER_SIDE)

    def config_digest(self) -> str:
        raw = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class TapeActionRecord:
    """Frozen intent tape entry emitted by E and replayed cleanly by G and O bridge arms."""

    tape_seq: int
    intent_id: str
    group_id: str
    symbol: str
    decision_ms: int
    release_ms: int
    expiry_ms: int | None
    role: IntentRole
    sleeve: str
    reason: str
    tape_kind: Literal["open_cohort", "add_cohort", "trim_cohort", "close_cohort", "flip_cohort"]
    cohort_id: str
    close_cohort_id: str | None
    target_units: float
    delta_units: float
    reduction_fraction: float | None
    reference_price: float | None
    initial_risk_usdt: float | None
    priority: float


@dataclass(frozen=True, slots=True)
class V2ReplayResult:
    """Complete chronological audit bundle emitted by one V2 replay."""

    engine_version: str
    run_id: str
    account_id: str
    account_mode: AccountMode
    verdict: Literal[
        "PASS", "INVALID", "UNPRICEABLE_INVALID", "SAFETY_UNVERIFIED", "UNVERIFIED_EXECUTION"
    ]
    replay_valid: bool
    certification_valid: bool
    execution_verification_status: str
    safety_verification_status: str
    terminal_status: str
    config_digest: str
    data_digest: str
    rules_digest: str
    venue_registry_digest: str
    intents: pd.DataFrame
    attempts: pd.DataFrame
    rejections: pd.DataFrame
    fills: pd.DataFrame
    funding_events: pd.DataFrame
    settlements: pd.DataFrame
    episodes: pd.DataFrame
    positions_end: pd.DataFrame
    risk_5m: pd.DataFrame
    hourly_mtm: pd.DataFrame
    violations: pd.DataFrame
    frozen_intent_tape: tuple[TapeActionRecord, ...]
    omitted_cohorts: frozenset[str]
    summary: dict[str, Any]
    reconciliation: dict[str, Any]


@dataclass(frozen=True, slots=True)
class DualAccountReplayResult:
    """Matched-capital Economic (continuous) and Execution (grid) twin replay bundle."""

    initial_capital_usdt: float
    economic: V2ReplayResult
    execution: V2ReplayResult
    first_divergent_state: dict[str, Any] | None
    comparison: dict[str, Any]


@dataclass(frozen=True, slots=True)
class AttributionBridgeResult:
    """Four-arm E / G / O / X attribution decomposition (O-E, G-O, X-G, X-E)."""

    initial_capital_usdt: float
    attribution_status: Literal["RESOLVED", "UNRESOLVED_COMBINED_RESIDUAL"]
    arm_E: V2ReplayResult
    arm_G: V2ReplayResult
    arm_O: V2ReplayResult
    arm_X: V2ReplayResult
    omission_usdt: float
    rounding_usdt: float
    state_feedback_usdt: float
    total_usdt: float
    omission_pts: float
    rounding_pts: float
    state_feedback_pts: float
    total_pts: float
    avoided_losses_usdt: float
    missed_winners_usdt: float
    reconcile_error_usdt: float
    omitted_cohorts: tuple[str, ...]


class _MutablePosition:
    """Internal mutable chronological position state for one symbol inside one account."""

    __slots__ = (
        "avg_entry_price",
        "cohort_id",
        "ep_entry_ms",
        "ep_fees",
        "ep_funding",
        "ep_initial_risk",
        "ep_max_abs_qty",
        "ep_realized_px_pnl",
        "ep_settlement_pnl",
        "ep_side",
        "ep_turnover",
        "episode_id",
        "funding_spell_violations",
        "instrument_id",
        "last_accounting_mark",
        "last_fill_price",
        "last_funding_ms",
        "multiplier",
        "qty",
        "quarantine_ms",
        "quarantined_unpriceable",
        "role",
        "role_history",
        "sleeve",
        "spell_start_ms",
        "symbol",
    )

    def __init__(self, symbol: str, instrument_id: str, multiplier: float) -> None:
        self.symbol = symbol
        self.instrument_id = instrument_id
        self.qty: float = 0.0
        self.avg_entry_price: float = 0.0
        self.multiplier: float = multiplier
        self.last_funding_ms: int = 0
        self.last_accounting_mark: float = 0.0
        self.last_fill_price: float = 0.0
        self.spell_start_ms: int | None = None
        self.quarantined_unpriceable: bool = False
        self.quarantine_ms: int | None = None
        self.funding_spell_violations: set[str] = set()
        self.role: str = "flat"
        self.role_history: list[tuple[int, str]] = []
        self.cohort_id: str | None = None
        self.sleeve: str = "default"
        self.episode_id: str | None = None
        self.ep_realized_px_pnl: float = 0.0
        self.ep_settlement_pnl: float = 0.0
        self.ep_funding: float = 0.0
        self.ep_fees: float = 0.0
        self.ep_turnover: float = 0.0
        self.ep_initial_risk: float | None = None
        self.ep_entry_ms: int | None = None
        self.ep_side: int = 0
        self.ep_max_abs_qty: float = 0.0


def _index_raw_5m_table(
    df: pd.DataFrame, *, label: str
) -> tuple[pd.DataFrame, _Indexed5mSeries, list[tuple[int, str]]]:
    """Validate strict < W and raw clock consistency on 5m table, indexing exact open_ms -> row."""
    if df.empty:
        return df.copy(), _Indexed5mSeries(df, []), []
    required = {"open_ms", "open", "high", "low", "close"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"{label} missing required columns (no synthetic extrema): {sorted(missing)}")
    work = df.copy()
    work["open_ms"] = pd.to_numeric(work["open_ms"], errors="raise").astype("int64")
    if "close_ms" not in work.columns:
        work["close_ms"] = work["open_ms"] + FIVE_MIN_MS
    else:
        work["close_ms"] = pd.to_numeric(work["close_ms"], errors="raise").astype("int64")
    if "available_ms" not in work.columns:
        work["available_ms"] = work["close_ms"]
    else:
        work["available_ms"] = pd.to_numeric(work["available_ms"], errors="raise").astype("int64")

    if bool((work["open_ms"] >= DEV_CUTOFF_MS).any()):
        raise HoldoutBoundaryError(f"{label} has open_ms >= W={DEV_CUTOFF_MS}")
    if bool((work["available_ms"] >= DEV_CUTOFF_MS).any()):
        raise HoldoutBoundaryError(
            f"{label} has available_ms >= W={DEV_CUTOFF_MS} (strict < W required)"
        )

    work = work.sort_values(["open_ms", "available_ms"], kind="mergesort").reset_index(drop=True)
    # Validate raw bar clock consistency: exact 5m grid, close_ms == open_ms + 5m, available_ms >= close_ms.
    bad_grid = (work["open_ms"] % FIVE_MIN_MS) != 0
    bad_span = work["close_ms"] != (work["open_ms"] + FIVE_MIN_MS)
    bad_avail = work["available_ms"] < work["close_ms"]
    bad_clock = bad_grid | bad_span | bad_avail
    work["_clock_valid"] = ~bad_clock

    anomalies: list[tuple[int, str]] = []
    if bool(bad_clock.any()):
        for row in work.loc[bad_clock, ["open_ms", "close_ms", "available_ms"]].to_dict(orient="records"):
            oms = int(row["open_ms"])
            cms = int(row["close_ms"])
            ams = int(row["available_ms"])
            anomalies.append(
                (oms, f"{label} malformed raw bar clock open_ms={oms} close_ms={cms} available_ms={ams}")
            )

    # Flag duplicate open_ms rows so they cannot silently pass as clean slots.
    dup_mask = work["open_ms"].duplicated(keep=False)
    return work, _Indexed5mSeries(work, dup_mask), anomalies


class _Indexed5mSeries:
    """Dense grid offset -> first source row. Irregular clocks use a sparse fallback."""

    def __init__(self, frame, duplicates=None):
        self.columns = {}
        for name, column in frame.items():
            values = np.ascontiguousarray(column.to_numpy()).view()
            values.flags.writeable = False
            self.columns[name] = values
        self.columns["_is_duplicate"] = np.asarray(duplicates, dtype=bool)
        self.columns["_is_duplicate"].flags.writeable = False
        self.columns = MappingProxyType(self.columns)
        self.offset = 0
        self.rows = None
        self.sparse = {}
        if frame.empty:
            self.times = np.empty(0, dtype=np.int64)
            return
        opens = self.columns["open_ms"]
        self.offset = int(opens[0])
        span = (int(opens[-1]) - self.offset) // FIVE_MIN_MS + 1
        if span <= 4 * len(opens) and not (opens % FIVE_MIN_MS).any():
            self.rows = np.full(span, -1, dtype=np.int32)
            first = np.flatnonzero(~frame.open_ms.duplicated())
            self.rows[(opens[first] - self.offset) // FIVE_MIN_MS] = first
            self.rows.flags.writeable = False
        else:
            for i, t in enumerate(opens):
                self.sparse.setdefault(int(t), i)
        valid = np.flatnonzero(self.columns["_clock_valid"])
        release = self.columns["available_ms"][valid]
        order = release.argsort(kind="stable")
        self.times = release[order]
        # R2 selects the last visible row in open order, even with delayed publications.
        self.latest = np.maximum.accumulate(valid[order])
        self.times.flags.writeable = self.latest.flags.writeable = False

    def get(self, t):
        if self.rows is None:
            i = self.sparse.get(t, -1)
        else:
            k, remainder = divmod(t - self.offset, FIVE_MIN_MS)
            i = self.rows[k] if not remainder and 0 <= k < len(self.rows) else -1
        if i < 0:
            return None
        return {
            key: a[i].item() if isinstance(a[i], np.generic) else a[i]
            for key, a in self.columns.items()
        }

    def ready(self, t):
        return bool(self.times.size and self.times[0] <= t)

    def price(self, t):
        k = self.times.searchsorted(t, side="right")
        if k:
            px = float(self.columns["close"][self.latest[k - 1]])
            if math.isfinite(px) and px > 0:
                return px
        return None


class _LazyCausalFrameMapping(Mapping):
    def __init__(self, symbols, read):
        self._symbols = tuple(symbols)
        self._read = read

    def __len__(self):
        return len(self._symbols)

    def __iter__(self):
        return iter(self._symbols)

    def __getitem__(self, symbol):
        if symbol not in self._symbols:
            raise KeyError(symbol)
        return self._read(symbol)


class _LazyCausalFundingMapping(_LazyCausalFrameMapping):
    pass


@dataclass(frozen=True, slots=True)
class PreparedMarketTape:
    """Owned snapshot. Reuse the original, unchanged DataFrames across arms.

    Identity is checked per symbol without reading rows. Copies (even equal ones)
    require a new tape. In-place changes never refresh an existing snapshot.
    """

    _sources: tuple
    _mismatches: frozenset
    _tables: Mapping
    _frame: Callable

    def _check(self, perp, mark):
        for expected, actual in zip(self._sources, (perp, mark), strict=True):
            if len(expected) != len(actual) or any(
                actual.get(k) is not v for k, v in expected.items()
            ):
                raise ValueError(
                    "prepared tape requires original source frames; prepare a new tape for copies"
                )


class _VisibleBars:
    """Release-ordered prefix index. Restore source order only for delayed rows."""

    def __init__(self, df, raw):
        self.frame = df
        self.raw = raw
        if df.empty:
            return
        valid = df["_clock_valid" if raw else "bar_valid"].to_numpy(dtype=bool)
        rows = np.flatnonzero(valid)
        times = np.maximum(df.close_ms.to_numpy()[rows], df.available_ms.to_numpy()[rows])
        self.ordered = bool(np.all(times[1:] >= times[:-1]))
        if not self.ordered:
            order = times.argsort(kind="stable")
            times, rows = times[order], rows[order]
        self.times = times
        self.rows = None if self.ordered and len(rows) == len(df) else rows

    def visible(self, t):
        if self.frame.empty:
            return self.frame.copy()
        stop = self.times.searchsorted(t, side="right")
        if self.rows is None:
            sub = self.frame.iloc[:stop]
        else:
            rows = self.rows[:stop]
            sub = self.frame.iloc[rows if self.ordered else np.sort(rows, kind="stable")]
        if self.raw:
            sub = sub.drop(columns="_clock_valid")
        return sub.copy()


def prepare_market_tape(*, raw_5m_perp_by_symbol, raw_5m_mark_by_symbol):
    tables = {}
    mismatches = set()
    for kind, source in (("perp", raw_5m_perp_by_symbol), ("mark", raw_5m_mark_by_symbol)):
        for sym in source:
            assert_dev_24_symbol(sym)
        for sym in raw_5m_perp_by_symbol:
            raw = source.get(sym)
            if (
                raw is not None
                and "symbol" in raw
                and raw.symbol.dropna().astype(str).ne(sym).any()
            ):
                mismatches.add((kind, sym))
            tables[kind, sym] = _index_raw_5m_table(
                source.get(sym, pd.DataFrame()), label=f"{kind}_5m[{sym}]"
            )

    @cache
    def frame(sym, fr):
        df = tables["perp", sym][0]
        if fr is not None:
            df = build_causal_bars_v2(df, target_frame=fr)
        return _VisibleBars(df, fr is None)

    return PreparedMarketTape(
        tuple(
            MappingProxyType(dict(src)) for src in (raw_5m_perp_by_symbol, raw_5m_mark_by_symbol)
        ),
        frozenset(mismatches),
        MappingProxyType(tables),
        frame,
    )


class _CashJournal:
    """Cache released prefixes in insertion order. Delayed queries can rewind."""

    def __init__(self):
        self.events = []
        self.prefix = [0.0]
        self.times = []
        self.ordered = True
        self.positive = []
        self.known = True
        self.correction = 0.0
        self.running = 0.0

    def append(self, event):
        t, value = event
        if value > 0:
            self.positive.append(event)
            self.known &= t is not None
        if t is not None:
            self.ordered &= not self.times or t >= self.times[-1]
            self.times.append(t)
            self.events.append(event)
            # CPython 3.12+ uses compensated sum for floats.
            old = self.running
            self.running += value
            if sys.version_info >= (3, 12):
                self.correction += (
                    (old - self.running) + value
                    if abs(old) >= abs(value)
                    else (value - self.running) + old
                )
            self.prefix.append(self.running + self.correction)

    def released(self, t):
        if not self.ordered:
            return sum(v for r, v in self.events if r <= t)
        if not self.times or t >= self.times[-1]:
            return self.prefix[-1]
        return self.prefix[bisect_right(self.times, t)]

    def withheld(self, t):
        if self.ordered and self.known:
            if not self.positive or self.positive[-1][0] <= t:
                return 0.0
            start = bisect_right(self.positive, t, key=lambda x: x[0])
        else:
            start = 0
        return sum(v for r,v in self.positive[start:] if r is None or r > t)


def _mark_bar_valid_extrema(bar: Mapping[str, Any] | None) -> bool:
    if (
        bar is None
        or bool(bar.get("_is_duplicate", False))
        or not bool(bar.get("_clock_valid", True))
    ):
        return False
    op = float(bar.get("open", float("nan")))
    hi = float(bar.get("high", float("nan")))
    lo = float(bar.get("low", float("nan")))
    cl = float(bar.get("close", float("nan")))
    av = int(bar.get("available_ms", DEV_CUTOFF_MS))
    return (
        av < DEV_CUTOFF_MS
        and all(math.isfinite(x) and x > 0.0 for x in (op, hi, lo, cl))
        and hi >= max(op, cl) - 1e-12
        and lo <= min(op, cl) + 1e-12
        and hi >= lo - 1e-12
    )


def _evaluate_portfolio_risk_state(
    *,
    state_name: str,
    qtys: Mapping[str, float],
    avg_entries: Mapping[str, float],
    multipliers: Mapping[str, float],
    cash_usdt: float,
    eval_prices: Mapping[str, float],
    interval_lows: Mapping[str, float],
    interval_highs: Mapping[str, float],
    margin_schedules: Mapping[str, SymbolMarginSchedule],
    close_reserve_bp: float,
    asof_start_ms: int | None = None,
    asof_end_ms: int | None = None,
) -> dict[str, Any]:
    unrealized = 0.0
    gross = 0.0
    total_im = 0.0
    total_mm = 0.0
    total_reserve = 0.0
    worst_tier_idx = 0
    missing_margin_syms: list[str] = []
    unverified_margin_syms: list[str] = []
    expired_margin_syms: list[str] = []
    mismatched_margin_syms: list[str] = []

    for sym, q in qtys.items():
        if abs(q) <= 1e-12:
            continue
        m = multipliers[sym]
        px = eval_prices[sym]
        avg_p = avg_entries[sym]
        unrealized += q * m * (px - avg_p)
        notional = abs(q) * m * px
        n_lo = abs(q) * m * interval_lows[sym]
        n_hi = abs(q) * m * interval_highs[sym]
        gross += notional
        total_reserve += notional * (close_reserve_bp / 10_000.0)
        sched = margin_schedules.get(sym)
        if sched is None:
            missing_margin_syms.append(sym)
        elif sched.symbol != sym:
            mismatched_margin_syms.append(sym)
        elif (asof_start_ms is not None and not sched.is_effective_at(asof_start_ms)) or (
            asof_end_ms is not None and not sched.is_effective_at(asof_end_ms)
        ):
            expired_margin_syms.append(sym)
        else:
            if sched.provenance_status == "UNVERIFIED":
                unverified_margin_syms.append(sym)
            im, mm, t_idx = sched.worst_tier_margin(
                notional,
                interval_min_notional_usdt=min(n_lo, n_hi),
                interval_max_notional_usdt=max(n_lo, n_hi),
            )
            total_im += im
            total_mm += mm
            worst_tier_idx = max(worst_tier_idx, t_idx)

    eq = float(cash_usdt + unrealized)
    headroom = float(eq - (total_mm + total_reserve))
    lev = float(gross / max(eq, 1e-9)) if gross > 0.0 else 0.0
    return {
        "state_name": state_name,
        "equity_usdt": eq,
        "gross_notional_usdt": float(gross),
        "init_margin_usdt": float(total_im),
        "maint_margin_usdt": float(total_mm),
        "close_reserve_usdt": float(total_reserve),
        "maint_headroom_usdt": headroom,
        "leverage": lev,
        "worst_tier_idx": int(worst_tier_idx),
        "missing_margin_syms": tuple(missing_margin_syms),
        "unverified_margin_syms": tuple(unverified_margin_syms),
        "expired_margin_syms": tuple(expired_margin_syms),
        "mismatched_margin_syms": tuple(mismatched_margin_syms),
    }


def simulate_v2_replay(
    config: V2ReplayConfig,
    *,
    raw_5m_perp_by_symbol: Mapping[str, pd.DataFrame],
    raw_5m_mark_by_symbol: Mapping[str, pd.DataFrame],
    funding_by_symbol: Mapping[str, FundingLedgerV2],
    decide: DecisionFn,
    safety_decide: SafetyDecisionFn | None = None,
    model_ref: ModelRef | None = None,
    venue_registry: VenueStatusRegistry | None = None,
    rule_schedule: MarketRuleSchedule | None = None,
    margin_schedules: Mapping[str, SymbolMarginSchedule] | None = None,
    pit_status_by_symbol: Mapping[str, pd.DataFrame] | None = None,
    prepared_tape: PreparedMarketTape | None = None,
    decision_timestamps_ms: Sequence[int] | None = None,
    omitted_cohorts_mask: frozenset[str] | None = None,
    tape_replay_actions: Sequence[TapeActionRecord] | None = None,
) -> V2ReplayResult:
    """One versioned V2 shared event-driven replay engine for Economic and Execution accounts."""
    v_reg = venue_registry if venue_registry is not None else VenueStatusRegistry()
    r_sched = rule_schedule if rule_schedule is not None else MarketRuleSchedule()
    m_scheds = dict(margin_schedules or {})
    omit_mask = frozenset(omitted_cohorts_mask or ())

    # Validate symbols strictly in DEV_24_SYMBOLS (never HYPEUSDT).
    symbols = sorted(raw_5m_perp_by_symbol.keys())
    for sym in symbols:
        assert_dev_24_symbol(sym)
    for sym in raw_5m_mark_by_symbol:
        assert_dev_24_symbol(sym)
    for sym in funding_by_symbol:
        assert_dev_24_symbol(sym)

    tape = prepared_tape or prepare_market_tape(raw_5m_perp_by_symbol=raw_5m_perp_by_symbol,
                                                raw_5m_mark_by_symbol=raw_5m_mark_by_symbol)
    tape._check(raw_5m_perp_by_symbol, raw_5m_mark_by_symbol)
    for frame in config.expose_frames:
        if frame not in V2_BAR_FRAMES_MS:
            raise ValueError(f"Unsupported target_frame={frame!r}")
    perp_idx_by_sym = {}
    mark_idx_by_sym = {}

    violations: list[dict[str, Any]] = []
    replay_valid = True
    certification_valid = True
    unpriceable_invalid = False
    safety_unverified = False
    exec_verif_status = (
        "ECONOMIC_CONTINUOUS" if config.account_mode == "ECONOMIC" else "EXACT_HISTORICAL"
    )

    # Hard finite positive <= 1% participation ceiling validation in config.
    try:
        cfg_part = float(config.max_account_slot_participation)
    except (TypeError, ValueError):
        cfg_part = float("nan")
    if not math.isfinite(cfg_part) or cfg_part <= 0.0 or cfg_part > MAX_ACCOUNT_SLOT_PARTICIPATION + 1e-15:
        replay_valid = False
        certification_valid = False
        violations.append(
            {
                "timestamp_ms": int(config.authorized_start_ms),
                "symbol": "*",
                "code": "INVALID_PARTICIPATION_CEILING",
                "detail": (
                    f"max_account_slot_participation={config.max_account_slot_participation!r} "
                    f"violates hard finite positive ceiling <= {MAX_ACCOUNT_SLOT_PARTICIPATION}"
                ),
            }
        )

    for sym in symbols:
        if ("perp", sym) in tape._mismatches:
            replay_valid = False
            certification_valid = False
            violations.append(
                {
                    "timestamp_ms": int(config.authorized_start_ms),
                    "symbol": sym,
                    "code": "SOURCE_SYMBOL_MISMATCH",
                    "detail": f"raw_5m_perp_by_symbol[{sym!r}] contains mismatched symbol rows",
                }
            )
        _p_df, p_idx, p_anom = tape._tables["perp", sym]
        for oms, detail in p_anom:
            replay_valid = False
            certification_valid = False
            violations.append(
                {"timestamp_ms": oms, "symbol": sym, "code": "RAW_BAR_CLOCK_INCONSISTENCY", "detail": detail}
            )
        perp_idx_by_sym[sym] = p_idx
        if ("mark", sym) in tape._mismatches:
            replay_valid = False
            certification_valid = False
            violations.append(
                {
                    "timestamp_ms": int(config.authorized_start_ms),
                    "symbol": sym,
                    "code": "SOURCE_SYMBOL_MISMATCH",
                    "detail": f"raw_5m_mark_by_symbol[{sym!r}] contains mismatched symbol rows",
                }
            )
        _m_df, m_idx, m_anom = tape._tables["mark", sym]
        for oms, detail in m_anom:
            replay_valid = False
            certification_valid = False
            violations.append(
                {"timestamp_ms": oms, "symbol": sym, "code": "RAW_BAR_CLOCK_INCONSISTENCY", "detail": detail}
            )
        mark_idx_by_sym[sym] = m_idx

    # Bind funding ledgers and margin schedules strictly to their account symbol key.
    valid_funding_by_sym: dict[str, FundingLedgerV2] = {}
    for sym, led in funding_by_symbol.items():
        led_ok = True
        if str(led.symbol) != sym:
            led_ok = False
            replay_valid = False
            certification_valid = False
            violations.append(
                {
                    "timestamp_ms": int(config.authorized_start_ms),
                    "symbol": sym,
                    "code": "FUNDING_SYMBOL_MISMATCH",
                    "detail": f"funding_by_symbol[{sym!r}] bound to FundingLedgerV2(symbol={led.symbol!r})",
                }
            )
        if led.coverage_spec is not None and str(led.coverage_spec.symbol) != sym:
            led_ok = False
            replay_valid = False
            certification_valid = False
            violations.append(
                {
                    "timestamp_ms": int(config.authorized_start_ms),
                    "symbol": sym,
                    "code": "FUNDING_COVERAGE_SYMBOL_MISMATCH",
                    "detail": (
                        f"funding_by_symbol[{sym!r}] coverage_spec.symbol="
                        f"{led.coverage_spec.symbol!r} != {sym!r}"
                    ),
                }
            )
        if not led.df.empty and "symbol" in led.df.columns and bool((led.df["symbol"].astype(str) != sym).any()):
            led_ok = False
            replay_valid = False
            certification_valid = False
            violations.append(
                {
                    "timestamp_ms": int(config.authorized_start_ms),
                    "symbol": sym,
                    "code": "FUNDING_ROW_SYMBOL_MISMATCH",
                    "detail": f"funding_by_symbol[{sym!r}] contains rows for another symbol",
                }
            )
        if led_ok:
            valid_funding_by_sym[sym] = led

    valid_m_scheds: dict[str, SymbolMarginSchedule] = {}
    for sym, sched in m_scheds.items():
        if str(sched.symbol) != sym:
            safety_unverified = True
            replay_valid = False
            certification_valid = False
            violations.append(
                {
                    "timestamp_ms": int(config.authorized_start_ms),
                    "symbol": sym,
                    "code": "MARGIN_SCHEDULE_SYMBOL_MISMATCH",
                    "detail": f"margin_schedules[{sym!r}] bound to SymbolMarginSchedule(symbol={sched.symbol!r})",
                }
            )
        else:
            valid_m_scheds[sym] = sched

    # Validate optional model envelope upfront (fail closed if impossible timing envelope).
    if model_ref is not None:
        env_ok, env_reasons = model_ref.validate_envelope()
        if not env_ok:
            replay_valid = False
            certification_valid = False
            for r in env_reasons:
                violations.append(
                    {
                        "timestamp_ms": int(config.authorized_start_ms),
                        "symbol": "*",
                        "code": "MODEL_ENVELOPE_INVALID",
                        "detail": r,
                    }
                )

    # Build exact calendar 5m grid [start_slot, last_admissible_slot] rounding start UP to >= authorized_start_ms.
    auth_start = int(config.authorized_start_ms)
    end_cap = min(int(config.authorized_end_ms), DEV_CUTOFF_MS)
    start_slot = ((auth_start + FIVE_MIN_MS - 1) // FIVE_MIN_MS) * FIVE_MIN_MS
    last_slot = ((end_cap - 1) // FIVE_MIN_MS) * FIVE_MIN_MS
    # Exclude any 5m bar whose completion/availability reaches >= DEV_CUTOFF_MS (e.g. 23:55 Apr 30).
    while last_slot >= start_slot and (last_slot + FIVE_MIN_MS) >= DEV_CUTOFF_MS:
        last_slot -= FIVE_MIN_MS
    if last_slot >= start_slot and (last_slot + FIVE_MIN_MS) > end_cap:
        last_slot -= FIVE_MIN_MS

    slot_grid = (
        list(range(start_slot, last_slot + FIVE_MIN_MS, FIVE_MIN_MS))
        if last_slot >= start_slot
        else []
    )
    explicit_dec_set: set[int] | None = None
    if decision_timestamps_ms is not None:
        explicit_dec_set = set()
        for t_d in decision_timestamps_ms:
            t_di = int(t_d)
            if t_di >= DEV_CUTOFF_MS:
                raise HoldoutBoundaryError(
                    f"Explicit decision_ms={t_di} >= DEV_CUTOFF_MS={DEV_CUTOFF_MS}"
                )
            if t_di >= auth_start:
                explicit_dec_set.add(t_di)

    # Index optional PIT status tables (strictly < W, mandatory columns & strict booleans validated).
    def _parse_strict_bool(val: Any) -> tuple[bool, bool]:
        if val is None:
            return False, False
        if isinstance(val, (bool, np.bool_)):
            return True, bool(val)
        return False, False

    pit_tables: dict[str, pd.DataFrame] = {}
    pit_malformed_syms: set[str] = set()
    if pit_status_by_symbol is not None:
        for sym, pdf in pit_status_by_symbol.items():
            if not pdf.empty and "symbol" in pdf.columns and bool((pdf["symbol"].dropna().astype(str) != sym).any()):
                replay_valid = False
                certification_valid = False
                violations.append(
                    {
                        "timestamp_ms": auth_start,
                        "symbol": sym,
                        "code": "SOURCE_SYMBOL_MISMATCH",
                        "detail": f"pit_status_by_symbol[{sym!r}] contains mismatched symbol rows",
                    }
                )
            if pdf.empty:
                pit_malformed_syms.add(sym)
                replay_valid = False
                certification_valid = False
                violations.append(
                    {
                        "timestamp_ms": auth_start,
                        "symbol": sym,
                        "code": "MALFORMED_PIT_STATUS",
                        "detail": f"pit_status_by_symbol[{sym!r}] is empty",
                    }
                )
                continue
            if "available_ms" not in pdf.columns:
                pit_malformed_syms.add(sym)
                replay_valid = False
                certification_valid = False
                violations.append(
                    {
                        "timestamp_ms": auth_start,
                        "symbol": sym,
                        "code": "MALFORMED_PIT_STATUS",
                        "detail": f"pit_status_by_symbol[{sym!r}] missing mandatory 'available_ms' column",
                    }
                )
                continue
            av_raw = pd.to_numeric(pdf["available_ms"], errors="coerce")
            if bool(av_raw.isna().any()) or not bool(np.all(np.isfinite(av_raw.to_numpy(dtype="float64")))):
                pit_malformed_syms.add(sym)
                replay_valid = False
                certification_valid = False
                violations.append(
                    {
                        "timestamp_ms": auth_start,
                        "symbol": sym,
                        "code": "MALFORMED_PIT_STATUS",
                        "detail": f"pit_status_by_symbol[{sym!r}] contains null or non-finite available_ms",
                    }
                )
                continue
            if int(av_raw.max()) >= DEV_CUTOFF_MS:
                raise HoldoutBoundaryError(f"pit_status[{sym}] has available_ms >= W")

            status_cols = [c for c in ("venue_tradable", "tradable") if c in pdf.columns]
            if not status_cols:
                pit_malformed_syms.add(sym)
                replay_valid = False
                certification_valid = False
                violations.append(
                    {
                        "timestamp_ms": auth_start,
                        "symbol": sym,
                        "code": "MALFORMED_PIT_STATUS",
                        "detail": f"pit_status_by_symbol[{sym!r}] missing mandatory 'venue_tradable'/'tradable' column",
                    }
                )
                continue
            # Preserve all rows (NEVER drop NaN/malformed rows, so earlier stale True rows cannot override!).
            bad_status_rows = False
            for scol in status_cols:
                for val in pdf[scol].tolist():
                    ok_b, _ = _parse_strict_bool(val)
                    if not ok_b:
                        bad_status_rows = True
                        break
                if bad_status_rows:
                    break
            if bad_status_rows:
                replay_valid = False
                certification_valid = False
                violations.append(
                    {
                        "timestamp_ms": auth_start,
                        "symbol": sym,
                        "code": "MALFORMED_PIT_STATUS",
                        "detail": (
                            f"pit_status_by_symbol[{sym!r}] contains missing or non-boolean "
                            f"mandatory status in {status_cols}"
                        ),
                    }
                )
            p_sorted = pdf.copy()
            p_sorted["available_ms"] = av_raw.astype("int64")
            pit_tables[sym] = p_sorted.sort_values("available_ms", kind="mergesort").reset_index(drop=True)

    # Chronological account state (accounting journal separated from released policy-visible ledger).
    cash_usdt = float(config.initial_capital_usdt)
    policy_fill_cash_usdt = float(config.initial_capital_usdt)
    funding_cash_journal = _CashJournal()
    settlement_cash_journal = _CashJournal()
    consumed_settlements = set()
    cum_realized_px_pnl = 0.0
    cum_settlement_pnl = 0.0
    cum_funding = 0.0
    cum_fees = 0.0
    cum_turnover = 0.0
    event_cash_deltas: list[float] = []
    fill_signed_deltas: dict[str, float] = {sym: 0.0 for sym in symbols}

    positions: dict[str, _MutablePosition] = {
        sym: _MutablePosition(
            sym, default_instrument_id(sym), r_sched.multiplier_for(sym, start_slot)
        )
        for sym in symbols
    }
    settled_funding_ids: dict[str, set[str]] = {sym: set() for sym in symbols}
    pending_intents: list[tuple[int, TargetOrderIntent]] = []
    omitted_cohorts_local: set[str] = set(omit_mask)

    # Audit logs.
    intent_rows: list[dict[str, Any]] = []
    attempt_rows: list[dict[str, Any]] = []
    rejection_rows: list[dict[str, Any]] = []
    fill_rows: list[dict[str, Any]] = []
    funding_rows: list[dict[str, Any]] = []
    settlement_rows: list[dict[str, Any]] = []
    episode_rows: list[dict[str, Any]] = []
    risk_5m_rows: list[dict[str, Any]] = []
    hourly_mtm_rows: list[dict[str, Any]] = []
    tape_records: list[TapeActionRecord] = []

    event_seq = 0
    episode_seq = 0
    cohort_seq = 0
    tape_seq = 0
    close_reserve_bp = config.effective_close_reserve_bp()
    cost_rate = float(config.cost_bp_per_side) / 10_000.0

    # Group tape replay actions by decision_ms if replaying E's frozen tape (G/O arms).
    tape_by_slot: dict[int, list[TapeActionRecord]] = {}
    if tape_replay_actions is not None:
        for act in tape_replay_actions:
            s_open = first_slot_strictly_after(act.release_ms)
            tape_by_slot.setdefault(s_open, []).append(act)

    def _next_event_id(prefix: str) -> str:
        nonlocal event_seq
        event_seq += 1
        return f"{config.run_id}:{config.account_id}:{prefix}:{event_seq}"

    def _record_violation(ts_ms: int, sym: str, code: str, detail: str, *, fatal: bool = True) -> None:
        nonlocal replay_valid, certification_valid
        violations.append(
            {"timestamp_ms": int(ts_ms), "symbol": sym, "code": code, "detail": detail}
        )
        if fatal:
            replay_valid = False
            certification_valid = False

    def _pit_status_at(sym: str, asof_ms: int) -> tuple[bool, str, FeatureReadinessSnapshot]:
        if pit_status_by_symbol is not None and (
            sym in pit_malformed_syms or sym not in pit_tables or pit_tables[sym].empty
        ):
            reason_m = "malformed_pit_status" if sym in pit_malformed_syms else "missing_pit_status"
            return (
                False,
                reason_m,
                FeatureReadinessSnapshot(
                    symbol=sym,
                    asof_ms=asof_ms,
                    perp_bar_ready=False,
                    oi_ready=False,
                    spot_ready=False,
                    mark_ready=False,
                    funding_signal_ready=False,
                    missing_optional_features=("perp", "oi", "spot", "mark", "funding"),
                ),
            )
        pdf = pit_tables.get(sym)
        if pdf is None or pdf.empty:
            has_p = perp_idx_by_sym[sym].ready(asof_ms)
            has_m = mark_idx_by_sym[sym].ready(asof_ms)
            f_led = valid_funding_by_sym.get(sym)
            f_ready = bool(f_led is not None and f_led.audit.feature_release_verified)
            missing: list[str] = []
            if not f_ready:
                missing.append("funding_signal_unverified")
            return (
                True,
                "active",
                FeatureReadinessSnapshot(
                    symbol=sym,
                    asof_ms=asof_ms,
                    perp_bar_ready=has_p,
                    oi_ready=False,
                    spot_ready=False,
                    mark_ready=has_m,
                    funding_signal_ready=f_ready,
                    missing_optional_features=tuple(missing),
                ),
            )
        times = pdf["available_ms"].to_numpy()
        stop = times.searchsorted(asof_ms, side="right")
        if not stop:
            return (
                False,
                "pre_listing",
                FeatureReadinessSnapshot(
                    symbol=sym,
                    asof_ms=asof_ms,
                    perp_bar_ready=False,
                    oi_ready=False,
                    spot_ready=False,
                    mark_ready=False,
                    funding_signal_ready=False,
                    missing_optional_features=("perp", "oi", "spot", "mark", "funding"),
                ),
            )
        # Evaluate ALL rows at the latest available_ms (fail closed on NaN/non-bool/conflict).
        latest_av = int(times[stop-1])
        latest_rows = pdf.iloc[times.searchsorted(latest_av):stop]
        status_cols = [c for c in ("venue_tradable", "tradable") if c in latest_rows.columns]
        if not status_cols:
            v_ok = False
            v_reason = "missing_pit_tradable_field"
        else:
            v_ok = True
            v_reason = "active"
            for row_d in latest_rows.to_dict(orient="records"):
                row_reason_raw = row_d.get("venue_reason", row_d.get("reason"))
                row_reason = (
                    str(row_reason_raw)
                    if row_reason_raw is not None and not pd.isna(row_reason_raw) and str(row_reason_raw)
                    else "pit_untradable"
                )
                for scol in status_cols:
                    ok_b, val_b = _parse_strict_bool(row_d.get(scol))
                    if not ok_b:
                        v_ok = False
                        v_reason = f"malformed_or_missing_pit_{scol}"
                        break
                    if not val_b:
                        v_ok = False
                        v_reason = row_reason
                if not v_ok:
                    break
        last = latest_rows.iloc[-1]
        _, oi_r = _parse_strict_bool(last.get("oi_ready", False))
        _, sp_r = _parse_strict_bool(last.get("spot_ready", False))
        mk_ok, mk_r = _parse_strict_bool(last.get("mark_ready", True))
        mk_r = mk_ok and mk_r
        f_led = valid_funding_by_sym.get(sym)
        f_r = bool(f_led is not None and f_led.audit.feature_release_verified)
        miss_list: list[str] = []
        if not oi_r:
            miss_list.append("oi")
        if not sp_r:
            miss_list.append("spot")
        if not mk_r:
            miss_list.append("mark")
        if not f_r:
            miss_list.append("funding")
        return (
            v_ok,
            v_reason,
            FeatureReadinessSnapshot(
                symbol=sym,
                asof_ms=asof_ms,
                perp_bar_ready=True,
                oi_ready=oi_r,
                spot_ready=sp_r,
                mark_ready=mk_r,
                funding_signal_ready=f_r,
                missing_optional_features=tuple(miss_list),
            ),
        )

    def _causal_released_mark_for_position(sym: str, pos: _MutablePosition, asof_ms: int) -> float:
        """Strictly causal mark for policy-visible state (NEVER falls back to raw accounting mark)."""
        rel_mk = _latest_known_mark_close(sym, asof_ms)
        if rel_mk is not None:
            return float(rel_mk)
        if pos.last_fill_price > 0.0:
            return float(pos.last_fill_price)
        return float(pos.avg_entry_price)

    def _settlement_key(sym: str, spec: VenueSettlementSpec) -> tuple[str, str, int, str]:
        return (sym, spec.instrument_id, int(spec.settlement_ms), spec.provenance_id)

    def _policy_visible_cash_at(asof_ms: int) -> float:
        """Causal released cash balance visible to policy callbacks at <= asof_ms."""
        return float(policy_fill_cash_usdt + funding_cash_journal.released(asof_ms)
                     + settlement_cash_journal.released(asof_ms))

    def _unreleased_positive_credits_at(asof_ms: int) -> float:
        return funding_cash_journal.withheld(asof_ms) + settlement_cash_journal.withheld(asof_ms)

    def _latest_known_close(sym, asof_ms):
        return perp_idx_by_sym[sym].price(asof_ms)

    def _latest_known_mark_close(sym, asof_ms):
        return mark_idx_by_sym[sym].price(asof_ms) or _latest_known_close(sym, asof_ms)

    def _build_asof_and_state(decision_ms: int) -> tuple[AsofMarketView, FilledAccountState]:
        def visible(sym, fr=None):
            return tape._frame(sym,fr).visible(decision_ms)

        bars_5m_view = _LazyCausalFrameMapping(symbols, visible)
        frames_view = MappingProxyType({fr: _LazyCausalFrameMapping(
            symbols, lambda sym, f=fr: visible(sym, f)) for fr in config.expose_frames})
        ref_prices: dict[str, float] = {}
        venue_snaps: dict[str, VenueStatusSnapshot] = {}
        feat_snaps: dict[str, FeatureReadinessSnapshot] = {}
        fund_feats = _LazyCausalFundingMapping(symbols, lambda sym:
            valid_funding_by_sym[sym].visible_funding_features(decision_ms).copy()
            if sym in valid_funding_by_sym else pd.DataFrame())

        pos_snaps: dict[str, PositionSnapshot] = {}
        total_unrealized = 0.0
        total_gross = 0.0
        total_im = 0.0
        total_mm = 0.0
        total_res = 0.0

        for sym in symbols:
            rp = _latest_known_close(sym, decision_ms)
            if rp is not None:
                ref_prices[sym] = rp
            # Combine published venue registry status and PIT venue status at decision_ms (no ceiling signal!).
            reg_snap = v_reg.status_at(sym, decision_ms, asof_ms=decision_ms, check_ceiling=False)
            pit_dec_ok, pit_dec_reason, f_snap = _pit_status_at(sym, decision_ms)
            if not pit_dec_ok and reg_snap.venue_tradable:
                venue_snaps[sym] = VenueStatusSnapshot(
                    symbol=reg_snap.symbol,
                    instrument_id=reg_snap.instrument_id,
                    query_ms=reg_snap.query_ms,
                    asof_ms=reg_snap.asof_ms,
                    status=reg_snap.status,
                    venue_tradable=False,
                    notice_active=reg_snap.notice_active,
                    unwind_deadline_ms=reg_snap.unwind_deadline_ms,
                    hard_ceiling_vetoed=reg_snap.hard_ceiling_vetoed,
                    reason=f"pit:{pit_dec_reason}",
                    published_ms=reg_snap.published_ms,
                )
            else:
                venue_snaps[sym] = reg_snap
            feat_snaps[sym] = f_snap
            pos = positions[sym]
            if abs(pos.qty) > 1e-12:
                mk = _causal_released_mark_for_position(sym, pos, decision_ms)
                unr = pos.qty * pos.multiplier * (mk - pos.avg_entry_price)
                notional = abs(pos.qty) * pos.multiplier * mk
                total_unrealized += unr
                total_gross += notional
                total_res += notional * (close_reserve_bp / 10_000.0)
                ms = valid_m_scheds.get(sym)
                if ms is not None and ms.is_effective_at(decision_ms):
                    im, mm, _ = ms.worst_tier_margin(notional)
                    total_im += im
                    total_mm += mm
                age_ms = (
                    max(0, decision_ms - pos.spell_start_ms)
                    if pos.spell_start_ms is not None
                    else 0
                )
                pos_snaps[sym] = PositionSnapshot(
                    symbol=sym,
                    instrument_id=pos.instrument_id,
                    signed_units=float(pos.qty),
                    avg_entry_price=float(pos.avg_entry_price),
                    multiplier=float(pos.multiplier),
                    asof_mark_price=float(mk),
                    unrealized_pnl_usdt=float(unr),
                    continuous_exposure_start_ms=pos.spell_start_ms,
                    exposure_age_ms=int(age_ms),
                    role=pos.role,
                    cohort_id=pos.cohort_id,
                )

        # Strictly causal policy-visible cash: ONLY fills + released funding + published settlements.
        # Unreleased funding/settlement amounts are NEVER leaked into pending/unreleased callback fields.
        vis_cash = _policy_visible_cash_at(decision_ms)
        confirmed_cash = vis_cash
        usable_cash = vis_cash
        eq_vis = float(usable_cash + total_unrealized)
        m_snap = MarginSnapshot(
            asof_ms=decision_ms,
            equity_usdt=eq_vis,
            confirmed_cash_usdt=confirmed_cash,
            usable_cash_usdt=usable_cash,
            gross_notional_usdt=float(total_gross),
            init_margin_usdt=float(total_im),
            maint_margin_usdt=float(total_mm),
            close_reserve_usdt=float(total_res),
            maint_headroom_usdt=float(eq_vis - (total_mm + total_res)),
            leverage=float(total_gross / max(eq_vis, 1e-9)) if total_gross > 0.0 else 0.0,
        )
        asof_view = AsofMarketView(
            decision_ms=decision_ms,
            authorized_end_ms=end_cap,
            bars_5m=bars_5m_view,
            bars_by_frame=frames_view,
            reference_prices=ref_prices,
            venue_status=venue_snaps,
            feature_readiness=feat_snaps,
            funding_features=fund_feats,
        )
        state = FilledAccountState(
            run_id=config.run_id,
            account_id=config.account_id,
            account_mode=config.account_mode,
            asof_ms=decision_ms,
            initial_capital_usdt=float(config.initial_capital_usdt),
            confirmed_cash_usdt=confirmed_cash,
            usable_cash_usdt=usable_cash,
            pending_funding_debits_usdt=0.0,
            unreleased_funding_credits_usdt=0.0,
            positions=pos_snaps,
            pending_targets=tuple(it for _, it in pending_intents),
            margin_snapshot=m_snap,
        )
        return asof_view, state

    def _position_funding_cutoff_ms(sym: str, pos: _MutablePosition) -> int | None:
        """Return effective funding accrual cutoff respecting settlement terms or unpriceable quarantine."""
        if pos.quarantined_unpriceable and pos.quarantine_ms is not None:
            return int(pos.quarantine_ms)
        spell_start = int(pos.spell_start_ms or 0)
        spec = v_reg.next_settlement_for(sym, spell_start, instrument_id=pos.instrument_id)
        if spec is not None:
            if not spec.source_hash and "unknown_settlement_source_hash" not in pos.funding_spell_violations:
                pos.funding_spell_violations.add("unknown_settlement_source_hash")
                _record_violation(
                    int(spec.settlement_ms),
                    sym,
                    "UNKNOWN_SETTLEMENT_TERMS",
                    f"VenueSettlementSpec {spec.provenance_id!r} missing source_hash",
                )
            cutoff, err = v_reg.funding_cutoff_for_settlement(spec)
            if err is not None:
                if err not in pos.funding_spell_violations:
                    pos.funding_spell_violations.add(err)
                    _record_violation(int(spec.settlement_ms), sym, "UNKNOWN_SETTLEMENT_TERMS", err)
                return int(spec.settlement_ms)
            return cutoff
        # Without documented venue settlement, funding NEVER accrues past hard ceiling or delisting!
        cands: list[int] = []
        ceil = hard_ceiling_for_symbol(sym)
        if ceil is not None:
            cands.append(int(ceil))
        term_ms = v_reg.terminal_non_tradable_ms(sym, spell_start, instrument_id=pos.instrument_id)
        if term_ms is not None:
            cands.append(int(term_ms))
        return min(cands) if cands else None

    def _validate_full_funding_spell(sym: str, pos: _MutablePosition, horizon_ms: int) -> None:
        """Validate completeness, cadence, duplicates, and marks across the ENTIRE held exposure spell."""
        if pos.spell_start_ms is None:
            return
        led = valid_funding_by_sym.get(sym)
        if led is None:
            return
        cutoff = _position_funding_cutoff_ms(sym, pos)
        eff_end = min(int(horizon_ms), cutoff) if cutoff is not None else int(horizon_ms)
        if eff_end <= int(pos.spell_start_ms):
            return
        ok_cov, cov_reasons = led.validate_exposure_interval(int(pos.spell_start_ms), eff_end)
        if not ok_cov:
            for r in cov_reasons:
                if r not in pos.funding_spell_violations:
                    pos.funding_spell_violations.add(r)
                    _record_violation(eff_end, sym, "FUNDING_INTEGRITY_ERROR", r)

    def _settle_funding_window(sym: str, win_start_ms: int, win_end_ms: int) -> tuple[float, float]:
        """Settle raw funding events in (win_start_ms, eff_end]. Returns (total_cf, debits_only)."""
        nonlocal cash_usdt, cum_funding
        pos = positions[sym]
        if abs(pos.qty) <= 1e-12 or win_end_ms <= win_start_ms:
            return 0.0, 0.0
        led = valid_funding_by_sym.get(sym)
        if led is None:
            if sym not in funding_by_symbol:
                _record_violation(
                    win_end_ms, sym, "MISSING_FUNDING_LEDGER", "Held exposure without FundingLedgerV2"
                )
            return 0.0, 0.0

        cutoff = _position_funding_cutoff_ms(sym, pos)
        eff_end = min(int(win_end_ms), cutoff) if cutoff is not None else int(win_end_ms)
        _validate_full_funding_spell(sym, pos, eff_end)
        if eff_end <= win_start_ms:
            return 0.0, 0.0

        events = led.settlements_in(
            win_start_ms,
            eff_end,
            boundary_shift_ms=config.funding_boundary_shift_ms,
            exclude_event_ids=settled_funding_ids[sym],
        )
        tot_cf = 0.0
        debits_only = 0.0
        for ev in events:
            ev_id = str(ev["event_id"])
            if not bool(ev["mark_valid"]):
                _record_violation(
                    int(ev["funding_time_ms"]),
                    sym,
                    "INVALID_FUNDING_MARK",
                    f"Stale or missing mark for event {ev_id} (age_ms={ev.get('mark_age_ms')})",
                )
                settled_funding_ids[sym].add(ev_id)
                continue
            cf = led.cashflow_for_event(
                ev,
                signed_pre_fill_units=pos.qty,
                multiplier=pos.multiplier,
                adverse_funding_mult=config.adverse_funding_mult,
            )
            settled_funding_ids[sym].add(ev_id)
            cash_usdt += cf
            cum_funding += cf
            pos.ep_funding += cf
            event_cash_deltas.append(cf)
            tot_cf += cf
            if cf < 0.0:
                debits_only += cf
            pol_rel_ms = (
                int(ev["feature_release_ms"])
                if (led.audit.feature_release_verified and pd.notna(ev.get("feature_release_ms")))
                else None
            )
            funding_cash_journal.append((pol_rel_ms, float(cf)))
            funding_rows.append(
                {
                    "run_id": config.run_id,
                    "account_id": config.account_id,
                    "event_id": _next_event_id("fund"),
                    "funding_event_id": ev_id,
                    "symbol": sym,
                    "funding_time_ms": int(ev["funding_time_ms"]),
                    "pre_fill_units": float(pos.qty),
                    "multiplier": float(pos.multiplier),
                    "mark_price": float(ev["mark_price"]),
                    "mark_end_ms": int(ev["mark_end_ms"]),
                    "mark_available_ms": int(ev["mark_available_ms"]),
                    "mark_age_ms": int(ev["mark_age_ms"]),
                    "mark_source": str(ev["mark_source"]),
                    "mark_status": str(ev["mark_status"]),
                    "funding_rate": float(ev["funding_rate"]),
                    "cashflow_usdt": float(cf),
                    "cash_after_usdt": float(cash_usdt),
                }
            )
        return float(tot_cf), float(debits_only)

    def _apply_venue_settlement(sym: str, pos: _MutablePosition, spec: VenueSettlementSpec) -> None:
        """Apply documented non-fill venue settlement once chronologically with publication-gated cash."""
        nonlocal cash_usdt, cum_settlement_pnl
        s_key = _settlement_key(sym, spec)
        if s_key in consumed_settlements:
            _record_violation(
                int(spec.settlement_ms),
                sym,
                "DUPLICATE_VENUE_SETTLEMENT",
                f"Documented settlement {spec.provenance_id!r} at {spec.settlement_ms} already consumed",
            )
            return
        if pos.spell_start_ms is not None and int(spec.settlement_ms) < int(pos.spell_start_ms):
            _record_violation(
                int(pos.spell_start_ms),
                sym,
                "BACKDATED_VENUE_SETTLEMENT",
                f"Cannot apply settlement at {spec.settlement_ms} to exposure opened at {pos.spell_start_ms}",
            )
            return
        if not spec.source_hash:
            _record_violation(
                int(spec.settlement_ms),
                sym,
                "UNKNOWN_SETTLEMENT_TERMS",
                f"VenueSettlementSpec {spec.provenance_id!r} missing source_hash",
            )
        cutoff, err = v_reg.funding_cutoff_for_settlement(spec)
        if err is not None:
            _record_violation(int(spec.settlement_ms), sym, "UNKNOWN_SETTLEMENT_TERMS", err)
            eff_cutoff = int(spec.settlement_ms)
        else:
            eff_cutoff = int(cutoff) if cutoff is not None else int(spec.settlement_ms)
        if eff_cutoff > pos.last_funding_ms:
            _settle_funding_window(sym, pos.last_funding_ms, eff_cutoff)
            pos.last_funding_ms = eff_cutoff
        else:
            _validate_full_funding_spell(sym, pos, eff_cutoff)

        consumed_settlements.add(s_key)
        realized_s = pos.qty * pos.multiplier * (spec.settlement_price - pos.avg_entry_price)
        settled_delta = -pos.qty
        fill_signed_deltas[sym] += settled_delta
        cash_usdt += realized_s
        cum_settlement_pnl += realized_s
        pos.ep_settlement_pnl += realized_s
        event_cash_deltas.append(realized_s)
        settlement_cash_journal.append((int(spec.published_ms), float(realized_s)))
        settlement_rows.append(
            {
                "run_id": config.run_id,
                "account_id": config.account_id,
                "event_id": _next_event_id("settle"),
                "symbol": sym,
                "instrument_id": pos.instrument_id,
                "settlement_ms": int(spec.settlement_ms),
                "published_ms": int(spec.published_ms),
                "settled_units": float(pos.qty),
                "settlement_price": float(spec.settlement_price),
                "realized_pnl_usdt": float(realized_s),
                "funding_treatment": spec.funding_treatment,
                "provenance_id": spec.provenance_id,
                "source_hash": spec.source_hash,
            }
        )
        pos.qty = 0.0
        pos.avg_entry_price = 0.0
        _close_episode(pos, int(spec.settlement_ms), f"venue_settlement:{spec.provenance_id}")

    def _close_episode(pos: _MutablePosition, close_ms: int, close_reason: str) -> None:
        if pos.episode_id is None:
            return
        net_ep = (
            pos.ep_realized_px_pnl + pos.ep_settlement_pnl + pos.ep_funding - pos.ep_fees
        )
        episode_rows.append(
            {
                "run_id": config.run_id,
                "account_id": config.account_id,
                "episode_id": pos.episode_id,
                "cohort_id": pos.cohort_id,
                "symbol": pos.symbol,
                "sleeve": pos.sleeve,
                "side": int(pos.ep_side),
                "entry_ms": int(pos.ep_entry_ms or close_ms),
                "exit_ms": int(close_ms),
                "hold_h": float((close_ms - (pos.ep_entry_ms or close_ms)) / HOUR_MS),
                "max_abs_units": float(pos.ep_max_abs_qty),
                "realized_price_pnl_usdt": float(pos.ep_realized_px_pnl),
                "settlement_pnl_usdt": float(pos.ep_settlement_pnl),
                "funding_usdt": float(pos.ep_funding),
                "fees_usdt": float(pos.ep_fees),
                "turnover_usdt": float(pos.ep_turnover),
                "net_pnl_usdt": float(net_ep),
                "initial_risk_usdt": pos.ep_initial_risk,
                "net_R": (
                    float(net_ep / pos.ep_initial_risk)
                    if pos.ep_initial_risk is not None and pos.ep_initial_risk > 0.0
                    else np.nan
                ),
                "close_reason": close_reason,
                "role_transitions": json.dumps(pos.role_history),
            }
        )
        pos.episode_id = None
        pos.spell_start_ms = None
        pos.last_fill_price = 0.0
        pos.last_accounting_mark = 0.0
        pos.quarantined_unpriceable = False
        pos.quarantine_ms = None
        pos.funding_spell_violations = set()
        pos.role = "flat"
        pos.role_history = []
        pos.cohort_id = None
        pos.ep_realized_px_pnl = 0.0
        pos.ep_settlement_pnl = 0.0
        pos.ep_funding = 0.0
        pos.ep_fees = 0.0
        pos.ep_turnover = 0.0
        pos.ep_initial_risk = None
        pos.ep_entry_ms = None
        pos.ep_side = 0
        pos.ep_max_abs_qty = 0.0

    def _start_episode(
        pos: _MutablePosition,
        *,
        open_ms: int,
        side: int,
        abs_qty: float,
        role: str,
        sleeve: str,
        cohort_id: str | None,
        initial_risk_usdt: float | None,
    ) -> None:
        nonlocal episode_seq, cohort_seq
        episode_seq += 1
        pos.episode_id = f"{config.account_id}:EP:{episode_seq}"
        if cohort_id is None:
            cohort_seq += 1
            pos.cohort_id = f"C:{pos.symbol}:{cohort_seq}"
        else:
            pos.cohort_id = cohort_id
        pos.spell_start_ms = int(open_ms)
        pos.quarantined_unpriceable = False
        pos.quarantine_ms = None
        pos.funding_spell_violations = set()
        pos.role = role
        pos.role_history = [(int(open_ms), role)]
        pos.sleeve = sleeve
        pos.ep_realized_px_pnl = 0.0
        pos.ep_settlement_pnl = 0.0
        pos.ep_funding = 0.0
        pos.ep_fees = 0.0
        pos.ep_turnover = 0.0
        pos.ep_initial_risk = initial_risk_usdt
        pos.ep_entry_ms = int(open_ms)
        pos.ep_side = int(side)
        pos.ep_max_abs_qty = float(abs_qty)

    def _invoke_decisions(decision_ms: int) -> None:
        nonlocal tape_seq, cohort_seq, pending_intents
        if tape_replay_actions is not None or int(decision_ms) < auth_start:
            return
        asof_view, filled_state = _build_asof_and_state(decision_ms)
        emitted: list[TargetOrderIntent] = []

        # Safety callback runs unconditionally first (never blocked by model or optional features).
        if safety_decide is not None:
            emitted.extend(safety_decide(asof_view, filled_state))

        # Validate optional model timing before allowing risk-increasing Alpha intents.
        model_ok = True
        model_reasons: tuple[str, ...] = ()
        if model_ref is not None:
            model_ok, model_reasons = model_ref.validate_at_decision(decision_ms)
            if not model_ok:
                for mr in model_reasons:
                    _record_violation(decision_ms, "*", "MODEL_TIMING_VIOLATION", mr)

        for a_int in decide(asof_view, filled_state, model_ref):
            if int(a_int.decision_ms) != int(decision_ms):
                _record_violation(
                    decision_ms,
                    a_int.symbol,
                    "INTENT_DECISION_MS_MISMATCH",
                    f"intent.decision_ms={a_int.decision_ms} != {decision_ms}",
                )
                continue
            cur_q = positions[a_int.symbol].qty
            is_risk_inc = abs(a_int.target_units) > abs(cur_q) + 1e-12 or (
                abs(cur_q) > 1e-12
                and abs(a_int.target_units) > 1e-12
                and math.copysign(1.0, a_int.target_units) != math.copysign(1.0, cur_q)
            )
            if not model_ok and is_risk_inc:
                rejection_rows.append(
                    {
                        "run_id": config.run_id,
                        "account_id": config.account_id,
                        "intent_id": a_int.intent_id,
                        "group_id": a_int.group_id,
                        "symbol": a_int.symbol,
                        "timestamp_ms": decision_ms,
                        "stage": "model_gate",
                        "reasons": ",".join(model_reasons),
                    }
                )
                continue
            emitted.append(a_int)

        for it in emitted:
            ref_px = (
                it.reference_price
                if it.reference_price is not None
                else asof_view.reference_prices.get(it.symbol)
            )
            sched_slot = first_slot_strictly_after(it.release_ms)
            enriched = TargetOrderIntent(
                intent_id=it.intent_id,
                group_id=it.group_id,
                symbol=it.symbol,
                target_units=float(it.target_units),
                decision_ms=int(it.decision_ms),
                release_ms=int(it.release_ms),
                expiry_ms=it.expiry_ms,
                reason=it.reason,
                role=it.role,
                sleeve=it.sleeve,
                cohort_id=it.cohort_id,
                reduction_fraction=it.reduction_fraction,
                reference_price=ref_px,
                initial_risk_usdt=it.initial_risk_usdt,
                priority=float(it.priority),
                supersedes_intent_id=it.supersedes_intent_id,
            )
            # Honor cross-slot and same-slot explicit supersession immediately on admission.
            if enriched.supersedes_intent_id is not None:
                kept_pending: list[tuple[int, TargetOrderIntent]] = []
                for prev_slot, prev_it in pending_intents:
                    if prev_it.intent_id == enriched.supersedes_intent_id:
                        if prev_it.symbol != enriched.symbol:
                            _record_violation(
                                decision_ms,
                                enriched.symbol,
                                "SUPERSESSION_SYMBOL_MISMATCH",
                                f"Intent {enriched.intent_id} ({enriched.symbol}) cannot supersede "
                                f"{prev_it.intent_id} ({prev_it.symbol})",
                            )
                            kept_pending.append((prev_slot, prev_it))
                        else:
                            attempt_rows.append(
                                {
                                    "run_id": config.run_id,
                                    "account_id": config.account_id,
                                    "intent_id": prev_it.intent_id,
                                    "group_id": prev_it.group_id,
                                    "symbol": prev_it.symbol,
                                    "slot_open_ms": prev_slot,
                                    "superseded_by_intent_id": enriched.intent_id,
                                    "superseded_at_ms": int(decision_ms),
                                    "status": "superseded",
                                    "reason": f"superseded_by:{enriched.intent_id}",
                                }
                            )
                    else:
                        kept_pending.append((prev_slot, prev_it))
                pending_intents = kept_pending

            pending_intents.append((sched_slot, enriched))
            intent_rows.append(
                {
                    "run_id": config.run_id,
                    "account_id": config.account_id,
                    "intent_id": enriched.intent_id,
                    "group_id": enriched.group_id,
                    "symbol": enriched.symbol,
                    "sleeve": enriched.sleeve,
                    "role": enriched.role,
                    "decision_ms": enriched.decision_ms,
                    "release_ms": enriched.release_ms,
                    "scheduled_slot_open_ms": sched_slot,
                    "expiry_ms": enriched.expiry_ms,
                    "target_units": enriched.target_units,
                    "reference_price": enriched.reference_price,
                    "reason": enriched.reason,
                }
            )

    # Check if an initial decision falls at start_slot (>= authorized_start_ms, before first 5m slot).
    if slot_grid:
        t_init = slot_grid[0]
        fire_init = (
            t_init >= auth_start
            and (
                (explicit_dec_set is not None and t_init in explicit_dec_set)
                or (
                    explicit_dec_set is None
                    and config.decision_clock_ms > 0
                    and t_init % int(config.decision_clock_ms) == 0
                    and any(
                        perp_idx_by_sym[s].ready(t_init)
                        for s in symbols
                    )
                )
            )
        )
        if fire_init and t_init < end_cap:
            _invoke_decisions(t_init)

    # Main 5-minute chronological simulation loop.
    peak_equity = float(config.initial_capital_usdt)
    min_adverse_equity = float(config.initial_capital_usdt)
    min_maint_headroom = float(config.initial_capital_usdt)
    peak_init_margin = 0.0
    peak_leverage = 0.0
    max_adverse_dd_usdt = 0.0
    liquidation_or_safety_breached = False
    prev_hour_equity = float(config.initial_capital_usdt)
    first_slot_t = slot_grid[0] if slot_grid else start_slot
    _ = first_slot_t

    def active_slots():
        # A flat slot is a template until the next callback, MTM or tape event.
        # Leave event boundaries and the final two hours to the normal engine.
        i = 0
        stops = set(tape_by_slot)
        for led in valid_funding_by_sym.values():
            for t in led.times:
                shifted = int(t) + int(config.funding_boundary_shift_ms)
                slot = shifted // FIVE_MIN_MS * FIVE_MIN_MS
                stops.update((slot, slot + FIVE_MIN_MS))
        for sym in symbols:
            ceiling = hard_ceiling_for_symbol(sym)
            if ceiling is not None:
                stops.add(int(ceiling)//FIVE_MIN_MS*FIVE_MIN_MS)
        while i < len(slot_grid):
            yield i, slot_grid[i]
            i += 1
            template = risk_5m_rows[-1]
            if (pending_intents or template["worst_risk_state"] != "flat"
                    or venue_registry is not None):
                continue
            while i < len(slot_grid) - 24:
                t = slot_grid[i]
                end = t + FIVE_MIN_MS
                if (t in stops or end % HOUR_MS == 0 or
                    (end in explicit_dec_set if explicit_dec_set is not None else
                     config.decision_clock_ms > 0 and end % config.decision_clock_ms == 0)):
                    break
                risk_5m_rows.append(dict(template, open_ms=t, close_ms=end))
                i += 1

    for slot_idx, t_slot in active_slots():
        t_end = t_slot + FIVE_MIN_MS

        # ---- Phase 1: Raw funding settlements in (last_funding_ms, t_slot] BEFORE equal-time fills ----
        cash_before_phase1 = cash_usdt
        phase1_debits = 0.0
        for sym in symbols:
            pos = positions[sym]
            if abs(pos.qty) > 1e-12:
                _, deb = _settle_funding_window(sym, pos.last_funding_ms, t_slot)
                phase1_debits += deb
                cutoff_p1 = _position_funding_cutoff_ms(sym, pos)
                pos.last_funding_ms = (
                    min(t_slot, cutoff_p1) if cutoff_p1 is not None else t_slot
                )
        pre_fill_debits_only_cash = cash_before_phase1 + phase1_debits

        # ---- Phase 2: Documented non-fill venue settlements at <= t_slot (single-use, non-backdated) ----
        for sym in symbols:
            pos = positions[sym]
            if abs(pos.qty) <= 1e-12:
                continue
            spec = v_reg.next_settlement_for(sym, int(pos.spell_start_ms or 0), instrument_id=pos.instrument_id)
            if (
                spec is not None
                and int(spec.settlement_ms) <= t_slot
                and _settlement_key(sym, spec) not in consumed_settlements
            ):
                _apply_venue_settlement(sym, pos, spec)

        # ---- Phase 3: Capture pre-fill state & quarantine trapped unpriceable exposure ----
        pre_fill_qtys = {sym: positions[sym].qty for sym in symbols}
        pre_fill_avgs = {sym: positions[sym].avg_entry_price for sym in symbols}
        pre_fill_mults = {sym: positions[sym].multiplier for sym in symbols}

        for sym in symbols:
            pos = positions[sym]
            if abs(pos.qty) <= 1e-12:
                continue
            v_snap_exec = v_reg.status_at(
                sym, t_slot, asof_ms=t_slot, expected_instrument_id=pos.instrument_id, check_ceiling=True
            )
            if is_after_hard_ceiling(sym, t_slot) or v_snap_exec.status in (
                "EXPIRED",
                "DELISTED",
                "SETTLED",
            ):
                upcoming_spec = v_reg.next_settlement_for(sym, t_slot, instrument_id=pos.instrument_id)
                if upcoming_spec is None:
                    unpriceable_invalid = True
                    pos.quarantined_unpriceable = True
                    if pos.quarantine_ms is None:
                        ceil = hard_ceiling_for_symbol(sym)
                        pos.quarantine_ms = int(ceil) if ceil is not None else int(t_slot)
                    _record_violation(
                        t_slot,
                        sym,
                        "UNPRICEABLE_HELD_INVENTORY",
                        f"Open inventory {pos.qty} past hard ceiling or delisting ({v_snap_exec.reason}) "
                        "without lawful unwind or documented venue settlement",
                    )

        # ---- Phase 4: Execute pending intents (or frozen tape actions) scheduled for t_slot ----
        # 4a) Expire stale intents.
        still_pending: list[tuple[int, TargetOrderIntent]] = []
        due_intents: list[TargetOrderIntent] = []
        for s_open, it in pending_intents:
            if it.expiry_ms is not None and s_open > int(it.expiry_ms):
                attempt_rows.append(
                    {
                        "run_id": config.run_id,
                        "account_id": config.account_id,
                        "intent_id": it.intent_id,
                        "group_id": it.group_id,
                        "symbol": it.symbol,
                        "slot_open_ms": s_open,
                        "status": "expired",
                        "reason": "intent_expired_before_slot",
                    }
                )
                continue
            if s_open == t_slot:
                due_intents.append(it)
            elif s_open > t_slot:
                still_pending.append((s_open, it))
            else:
                # Past-due intent that missed its scheduled slot cannot retry later.
                attempt_rows.append(
                    {
                        "run_id": config.run_id,
                        "account_id": config.account_id,
                        "intent_id": it.intent_id,
                        "group_id": it.group_id,
                        "symbol": it.symbol,
                        "slot_open_ms": s_open,
                        "status": "rejected",
                        "reason": "missed_scheduled_slot_no_retry",
                    }
                )
        pending_intents = still_pending

        # 4b) Convert frozen tape actions into due intents when replaying G or O arms.
        due_tape = tape_by_slot.get(t_slot, [])
        for tact in due_tape:
            pos = positions[tact.symbol]
            if tact.tape_kind == "open_cohort":
                if tact.cohort_id in omit_mask:
                    omitted_cohorts_local.add(tact.cohort_id)
                    attempt_rows.append(
                        {
                            "run_id": config.run_id,
                            "account_id": config.account_id,
                            "intent_id": tact.intent_id,
                            "group_id": tact.group_id,
                            "symbol": tact.symbol,
                            "slot_open_ms": t_slot,
                            "status": "skipped",
                            "reason": "omission_mask_applied",
                        }
                    )
                    continue
                target_u = tact.target_units
                eff_cohort = tact.cohort_id
            elif tact.tape_kind == "add_cohort":
                if (
                    tact.cohort_id in omitted_cohorts_local
                    or abs(pos.qty) <= 1e-12
                    or (pos.cohort_id is not None and pos.cohort_id != tact.cohort_id)
                ):
                    attempt_rows.append(
                        {
                            "run_id": config.run_id,
                            "account_id": config.account_id,
                            "intent_id": tact.intent_id,
                            "group_id": tact.group_id,
                            "symbol": tact.symbol,
                            "slot_open_ms": t_slot,
                            "status": "skipped",
                            "reason": "omitted_cohort_no_orphan_add",
                        }
                    )
                    continue
                # Replay the exact committed absolute signed target from the frozen tape (not pos + delta).
                target_u = tact.target_units
                eff_cohort = tact.cohort_id
            elif tact.tape_kind in ("trim_cohort", "close_cohort"):
                if (
                    tact.cohort_id in omitted_cohorts_local
                    or abs(pos.qty) <= 1e-12
                    or (pos.cohort_id is not None and pos.cohort_id != tact.cohort_id)
                ):
                    attempt_rows.append(
                        {
                            "run_id": config.run_id,
                            "account_id": config.account_id,
                            "intent_id": tact.intent_id,
                            "group_id": tact.group_id,
                            "symbol": tact.symbol,
                            "slot_open_ms": t_slot,
                            "status": "skipped",
                            "reason": "omitted_cohort_no_orphan_exit",
                        }
                    )
                    continue
                frac = 1.0 if tact.tape_kind == "close_cohort" else float(tact.reduction_fraction or 0.0)
                target_u = 0.0 if frac >= 1.0 else pos.qty * (1.0 - frac)
                eff_cohort = tact.cohort_id
            else:
                # flip_cohort: close existing cohort if held, open new cohort unless omitted.
                if tact.cohort_id in omit_mask:
                    omitted_cohorts_local.add(tact.cohort_id)
                    if abs(pos.qty) <= 1e-12 or (
                        tact.close_cohort_id is not None
                        and pos.cohort_id is not None
                        and pos.cohort_id != tact.close_cohort_id
                    ):
                        continue
                    target_u = 0.0
                    eff_cohort = tact.close_cohort_id or tact.cohort_id
                else:
                    target_u = tact.target_units
                    eff_cohort = tact.cohort_id

            due_intents.append(
                TargetOrderIntent(
                    intent_id=tact.intent_id,
                    group_id=tact.group_id,
                    symbol=tact.symbol,
                    target_units=float(target_u),
                    decision_ms=tact.decision_ms,
                    release_ms=tact.release_ms,
                    expiry_ms=tact.expiry_ms,
                    reason=tact.reason,
                    role=tact.role,
                    sleeve=tact.sleeve,
                    cohort_id=eff_cohort,
                    reduction_fraction=tact.reduction_fraction,
                    reference_price=tact.reference_price,
                    initial_risk_usdt=tact.initial_risk_usdt,
                    priority=tact.priority,
                )
            )

        # Group due intents by symbol, apply safety priority and deterministic netting.
        by_sym_intents: dict[str, list[TargetOrderIntent]] = {}
        for it in due_intents:
            by_sym_intents.setdefault(it.symbol, []).append(it)

        slot_fills_applied: list[dict[str, Any]] = []
        group_outcomes: dict[str, list[tuple[str, bool]]] = {}

        for sym in sorted(by_sym_intents.keys()):
            sym_intents = by_sym_intents[sym]
            pos = positions[sym]
            safety_its = [x for x in sym_intents if x.role == "safety"]
            if safety_its:
                # Safety unconditionally overrides Alpha intents on the same symbol/slot.
                safety_its.sort(key=lambda x: (-x.decision_ms, -x.priority, x.intent_id))
                active_set = [safety_its[0]]
                for dropped in [x for x in sym_intents if x.intent_id != safety_its[0].intent_id]:
                    attempt_rows.append(
                        {
                            "run_id": config.run_id,
                            "account_id": config.account_id,
                            "intent_id": dropped.intent_id,
                            "group_id": dropped.group_id,
                            "symbol": sym,
                            "slot_open_ms": t_slot,
                            "status": "overridden_by_safety",
                            "reason": f"overridden_by:{safety_its[0].intent_id}",
                        }
                    )
            else:
                # Resolve per-sleeve latest intent deterministically, then net across sleeves.
                by_sleeve: dict[str, TargetOrderIntent] = {}
                for x in sorted(sym_intents, key=lambda i: (i.decision_ms, i.priority, i.intent_id)):
                    if x.sleeve in by_sleeve:
                        prev_it = by_sleeve[x.sleeve]
                        attempt_rows.append(
                            {
                                "run_id": config.run_id,
                                "account_id": config.account_id,
                                "intent_id": prev_it.intent_id,
                                "group_id": prev_it.group_id,
                                "symbol": sym,
                                "slot_open_ms": t_slot,
                                "status": "superseded",
                                "reason": f"superseded_by:{x.intent_id}",
                            }
                        )
                    by_sleeve[x.sleeve] = x
                active_set = list(by_sleeve.values())

            primary = active_set[0]
            raw_target = float(sum(x.target_units for x in active_set))
            eff_role = primary.role
            eff_group = primary.group_id
            eff_intent_id = primary.intent_id
            eff_dec_ms = max(x.decision_ms for x in active_set)
            eff_rel_ms = max(x.release_ms for x in active_set)
            ref_px = primary.reference_price or _latest_known_close(sym, eff_dec_ms)
            eff_cohort = primary.cohort_id

            # Record frozen tape action when running live (not tape-replay mode).
            if tape_replay_actions is None:
                tape_seq += 1
                q_b = pos.qty
                if abs(q_b) <= 1e-12 and abs(raw_target) > 1e-12:
                    if eff_cohort is None:
                        cohort_seq += 1
                        eff_cohort = f"C:{sym}:{cohort_seq}"
                    t_kind: Literal[
                        "open_cohort", "add_cohort", "trim_cohort", "close_cohort", "flip_cohort"
                    ] = "open_cohort"
                    red_f = None
                    close_cid = None
                elif abs(q_b) > 1e-12 and abs(raw_target) <= 1e-12:
                    t_kind = "close_cohort"
                    eff_cohort = pos.cohort_id or eff_cohort or f"C:{sym}:close:{tape_seq}"
                    red_f = 1.0
                    close_cid = eff_cohort
                elif abs(q_b) > 1e-12 and math.copysign(1.0, raw_target) == math.copysign(1.0, q_b):
                    eff_cohort = pos.cohort_id or eff_cohort or f"C:{sym}:mod:{tape_seq}"
                    if abs(raw_target) >= abs(q_b):
                        t_kind = "add_cohort"
                        red_f = None
                    else:
                        t_kind = "trim_cohort"
                        red_f = (
                            float(primary.reduction_fraction)
                            if primary.reduction_fraction is not None
                            else float(1.0 - abs(raw_target) / abs(q_b))
                        )
                    close_cid = None
                else:
                    close_cid = pos.cohort_id or f"C:{sym}:close:{tape_seq}"
                    if eff_cohort is None or eff_cohort == close_cid:
                        cohort_seq += 1
                        eff_cohort = f"C:{sym}:{cohort_seq}"
                    t_kind = "flip_cohort"
                    red_f = 1.0
                if abs(raw_target - q_b) > 1e-12:
                    tape_records.append(
                        TapeActionRecord(
                            tape_seq=tape_seq,
                            intent_id=eff_intent_id,
                            group_id=eff_group,
                            symbol=sym,
                            decision_ms=eff_dec_ms,
                            release_ms=eff_rel_ms,
                            expiry_ms=primary.expiry_ms,
                            role=eff_role,
                            sleeve=primary.sleeve,
                            reason=primary.reason,
                            tape_kind=t_kind,
                            cohort_id=eff_cohort or f"C:{sym}:{tape_seq}",
                            close_cohort_id=close_cid,
                            target_units=raw_target,
                            delta_units=float(raw_target - q_b),
                            reduction_fraction=red_f,
                            reference_price=ref_px,
                            initial_risk_usdt=primary.initial_risk_usdt,
                            priority=primary.priority,
                        )
                    )

            raw_delta = raw_target - pos.qty
            if abs(raw_delta) <= 1e-12:
                attempt_rows.append(
                    {
                        "run_id": config.run_id,
                        "account_id": config.account_id,
                        "intent_id": eff_intent_id,
                        "group_id": eff_group,
                        "symbol": sym,
                        "slot_open_ms": t_slot,
                        "raw_target_units": raw_target,
                        "rounded_target_units": raw_target,
                        "delta_units": 0.0,
                        "status": "noop",
                        "reason": "already_at_target",
                    }
                )
                continue

            # Grid rounding & market filter validation (EXECUTION mode vs ECONOMIC mode).
            rule_source = "ECONOMIC_CONTINUOUS"
            rule_hash = "none"
            dust_adjusted = False
            if config.account_mode == "ECONOMIC":
                rounded_target = float(raw_target)
                exec_delta = float(raw_delta)
                mult = r_sched.multiplier_for(sym, t_slot)
            else:
                rule = r_sched.rule_at(sym, t_slot, asof_ms=eff_dec_ms)
                if rule is None:
                    exec_verif_status = "UNVERIFIED_EXECUTION"
                    _record_violation(
                        t_slot,
                        sym,
                        "UNVERIFIED_EXECUTION_MISSING_RULE",
                        f"No published MarketFilterRule for {sym} at {t_slot} (no silent generic fallback)",
                    )
                    rejection_rows.append(
                        {
                            "run_id": config.run_id,
                            "account_id": config.account_id,
                            "intent_id": eff_intent_id,
                            "group_id": eff_group,
                            "symbol": sym,
                            "timestamp_ms": t_slot,
                            "stage": "market_filter",
                            "reasons": "missing_market_filter_rule",
                        }
                    )
                    group_outcomes.setdefault(eff_group, []).append((sym, False))
                    continue
                if rule.precision_status == "APPROXIMATE_SCENARIO":
                    if not config.allow_approximate_filters:
                        exec_verif_status = "UNVERIFIED_EXECUTION"
                        _record_violation(
                            t_slot,
                            sym,
                            "UNVERIFIED_EXECUTION_APPROXIMATE_FORBIDDEN",
                            f"Approximate filter rejected for {sym}",
                        )
                        continue
                    if exec_verif_status == "EXACT_HISTORICAL":
                        exec_verif_status = "APPROXIMATE_SCENARIO"
                rule_source = rule.rule_source
                rule_hash = rule.rule_hash
                mult = float(rule.contract_multiplier)

                d_cur = _to_dec(f"{pos.qty:.12f}")
                d_raw_tgt = _to_dec(f"{raw_target:.12f}")
                d_rnd_tgt = _dec_floor_abs_toward_zero(d_raw_tgt, rule.step_size)

                # Dust residual treatment on trims/reductions.
                is_same_sign_reduce = (
                    d_cur != 0
                    and d_rnd_tgt != 0
                    and ((d_cur > 0 and d_rnd_tgt > 0) or (d_cur < 0 and d_rnd_tgt < 0))
                    and abs(d_rnd_tgt) < abs(d_cur)
                )
                d_ref = _to_dec(f"{(ref_px or pos.avg_entry_price or 0.0):.12f}")
                if rule.price_ref_convention == "tick_rounded_known_close" and d_ref > 0:
                    d_ref = _dec_round_tick(d_ref, rule.tick_size)

                if (
                    is_same_sign_reduce
                    and (
                        abs(d_rnd_tgt) < rule.min_qty
                        or (
                            d_ref > 0
                            and abs(d_rnd_tgt) * rule.contract_multiplier * d_ref
                            < rule.min_notional
                        )
                    )
                ) or (
                    d_cur != 0
                    and d_raw_tgt != 0
                    and d_rnd_tgt == 0
                    and ((d_cur > 0 and d_raw_tgt > 0) or (d_cur < 0 and d_raw_tgt < 0))
                ):
                    if rule.dust_policy == "close_residual_to_zero":
                        d_rnd_tgt = Decimal("0")
                        dust_adjusted = True
                    else:
                        attempt_rows.append(
                            {
                                "run_id": config.run_id,
                                "account_id": config.account_id,
                                "intent_id": eff_intent_id,
                                "group_id": eff_group,
                                "symbol": sym,
                                "slot_open_ms": t_slot,
                                "raw_target_units": raw_target,
                                "rounded_target_units": float(d_rnd_tgt),
                                "skipped_units": float(d_rnd_tgt - d_cur),
                                "executed_units": 0.0,
                                "held_units": float(pos.qty),
                                "rule_source": rule_source,
                                "rule_hash": rule_hash,
                                "status": "skipped",
                                "reason": "dust_residual_below_minimum",
                            }
                        )
                        group_outcomes.setdefault(eff_group, []).append((sym, False))
                        continue

                d_delta = d_rnd_tgt - d_cur
                abs_d_delta = abs(d_delta)
                is_reduce_only = (
                    d_cur != 0
                    and (
                        d_rnd_tgt == 0
                        or (
                            ((d_cur > 0 and d_rnd_tgt > 0) or (d_cur < 0 and d_rnd_tgt < 0))
                            and abs(d_rnd_tgt) < abs(d_cur)
                        )
                    )
                )
                skip_reason: str | None = None
                if abs_d_delta == 0:
                    skip_reason = "rounded_to_zero_delta"
                elif abs_d_delta < rule.min_qty and not (is_reduce_only and d_rnd_tgt == 0):
                    skip_reason = "below_min_qty"
                elif abs_d_delta > rule.max_qty:
                    skip_reason = "above_max_qty"
                elif (
                    d_ref > 0
                    and (abs_d_delta * rule.contract_multiplier * d_ref) < rule.min_notional
                    and not (is_reduce_only and rule.reduce_only_bypasses_min_notional)
                ):
                    skip_reason = "below_min_notional"

                if skip_reason is not None:
                    # Legal pre-trade filter skip (does NOT invalidate replay; track omitted cohort!).
                    if eff_cohort is not None and abs(pos.qty) <= 1e-12:
                        omitted_cohorts_local.add(eff_cohort)
                    attempt_rows.append(
                        {
                            "run_id": config.run_id,
                            "account_id": config.account_id,
                            "intent_id": eff_intent_id,
                            "group_id": eff_group,
                            "symbol": sym,
                            "slot_open_ms": t_slot,
                            "raw_target_units": raw_target,
                            "rounded_target_units": float(d_rnd_tgt),
                            "skipped_units": float(raw_delta),
                            "executed_units": 0.0,
                            "held_units": float(pos.qty),
                            "rule_source": rule_source,
                            "rule_hash": rule_hash,
                            "status": "skipped",
                            "reason": skip_reason,
                        }
                    )
                    group_outcomes.setdefault(eff_group, []).append((sym, False))
                    continue

                rounded_target = float(d_rnd_tgt)
                exec_delta = float(d_delta)

            pos.multiplier = mult

            # Classify execution action and physical exposure change INDEPENDENTLY of role labels!
            cur_abs = abs(pos.qty)
            tgt_abs = abs(rounded_target)
            is_flip = (
                cur_abs > 1e-12
                and tgt_abs > 1e-12
                and math.copysign(1.0, rounded_target) != math.copysign(1.0, pos.qty)
            )
            if eff_role == "safety":
                action_kind = "safety"
            elif eff_role == "terminal":
                action_kind = "terminal"
            elif is_flip:
                action_kind = "reverse_open"
            elif cur_abs <= 1e-12:
                action_kind = "enter"
            elif tgt_abs <= 1e-12:
                action_kind = "exit"
            elif tgt_abs > cur_abs:
                action_kind = "add"
            else:
                action_kind = "trim"

            # Exposure-based risk increase: fresh opens, same-side adds, and ALL flips (both sides),
            # never bypassed by role="safety" or role="terminal". Pure reductions remain unblocked.
            risk_increasing = (
                (cur_abs <= 1e-12 and tgt_abs > 1e-12)
                or (not is_flip and tgt_abs > cur_abs + 1e-12)
                or is_flip
            )
            if risk_increasing and sym in valid_m_scheds:
                if not valid_m_scheds[sym].is_effective_at(t_slot):
                    safety_unverified = True
                    _record_violation(
                        t_slot,
                        sym,
                        "EXPIRED_MARGIN_SCHEDULE",
                        f"SymbolMarginSchedule for {sym} not effective at {t_slot}",
                    )
                else:
                    # Causal pre-trade reference ONLY (never falls back to raw accounting mark or future bar!).
                    # If no causal reference exists yet (e.g. t=0), actual execution margin recheck below enforces IM.
                    px_chk = (
                        ref_px
                        or _latest_known_mark_close(sym, eff_dec_ms)
                        or (pos.last_fill_price if pos.last_fill_price > 0.0 else None)
                        or (pos.avg_entry_price if pos.avg_entry_price > 0.0 else None)
                    )
                    if px_chk is not None and px_chk > 0.0:
                        hyp_qtys = {s: positions[s].qty for s in symbols}
                        hyp_avgs = {s: positions[s].avg_entry_price for s in symbols}
                        hyp_mults = {s: positions[s].multiplier for s in symbols}
                        hyp_px = {
                            s: (
                                _causal_released_mark_for_position(s, positions[s], eff_dec_ms)
                                if abs(positions[s].qty) > 1e-12
                                else px_chk
                            )
                            for s in symbols
                        }
                        hyp_px[sym] = px_chk
                        usable_c = min(
                            _policy_visible_cash_at(eff_dec_ms),
                            float(cash_usdt - _unreleased_positive_credits_at(eff_dec_ms)),
                        )
                        est_fee = abs(exec_delta) * mult * px_chk * cost_rate
                        hyp_realized = 0.0
                        if abs(pos.qty) <= 1e-12:
                            hyp_avgs[sym] = px_chk
                        elif is_flip:
                            hyp_realized = pos.qty * mult * (px_chk - pos.avg_entry_price)
                            hyp_avgs[sym] = px_chk
                        else:
                            hyp_avgs[sym] = (
                                abs(pos.qty) * pos.avg_entry_price + abs(exec_delta) * px_chk
                            ) / abs(rounded_target)
                        hyp_qtys[sym] = rounded_target
                        hyp_eval = _evaluate_portfolio_risk_state(
                            state_name="pre_trade_margin_check",
                            qtys=hyp_qtys,
                            avg_entries=hyp_avgs,
                            multipliers=hyp_mults,
                            cash_usdt=usable_c + hyp_realized - est_fee,
                            eval_prices=hyp_px,
                            interval_lows=hyp_px,
                            interval_highs=hyp_px,
                            margin_schedules=valid_m_scheds,
                            close_reserve_bp=close_reserve_bp,
                            asof_start_ms=t_slot,
                        )
                        if hyp_eval["equity_usdt"] < hyp_eval["init_margin_usdt"] + hyp_eval["close_reserve_usdt"]:
                            _record_violation(
                                t_slot,
                                sym,
                                "INSUFFICIENT_ENTRY_MARGIN",
                                f"Required IM+reserve={hyp_eval['init_margin_usdt'] + hyp_eval['close_reserve_usdt']:.4f} "
                                f"> usable equity={hyp_eval['equity_usdt']:.4f}",
                            )
                            rejection_rows.append(
                                {
                                    "run_id": config.run_id,
                                    "account_id": config.account_id,
                                    "intent_id": eff_intent_id,
                                    "group_id": eff_group,
                                    "symbol": sym,
                                    "timestamp_ms": t_slot,
                                    "stage": "margin_admission",
                                    "reasons": "insufficient_entry_margin",
                                }
                            )
                            if eff_cohort is not None and abs(pos.qty) <= 1e-12:
                                omitted_cohorts_local.add(eff_cohort)
                            group_outcomes.setdefault(eff_group, []).append((sym, False))
                            continue

            # ONE symmetric physical execution guard for ALL actions (no slot search, no override).
            raw_bar = perp_idx_by_sym[sym].get(t_slot)
            if raw_bar is not None and bool(raw_bar.get("_is_duplicate", False)):
                raw_bar = None  # duplicate raw 5m bar invalidates the slot
            pit_dec_ok, pit_dec_reason, _ = _pit_status_at(sym, eff_dec_ms)
            pit_rel_ok, pit_rel_reason, _ = _pit_status_at(sym, eff_rel_ms)
            pit_slot_ok, pit_slot_reason, _ = _pit_status_at(sym, t_slot)
            req_abs_base = abs(exec_delta) * mult

            # For a flip, evaluate BOTH reverse_close and reverse_open under the same guard;
            # total external base units per slot = |q_pre| + |q_target| = |exec_delta|.
            val_check = evaluate_slot_execution_validity(
                symbol=sym,
                action="reverse_close" if is_flip else action_kind,  # type: ignore[arg-type]
                decision_ms=eff_dec_ms,
                release_ms=eff_rel_ms,
                slot_open_ms=t_slot,
                raw_5m_bar=raw_bar,
                requested_abs_base_units=req_abs_base,
                venue_registry=v_reg,
                expected_instrument_id=pos.instrument_id,
                pit_slot_venue_ok=pit_slot_ok,
                pit_slot_reason=pit_slot_reason,
                pit_decision_venue_ok=pit_dec_ok,
                pit_decision_reason=pit_dec_reason,
                pit_release_venue_ok=pit_rel_ok,
                pit_release_reason=pit_rel_reason,
                max_participation=config.max_account_slot_participation,
            )

            if not val_check.valid:
                attempt_rows.append(
                    {
                        "run_id": config.run_id,
                        "account_id": config.account_id,
                        "intent_id": eff_intent_id,
                        "group_id": eff_group,
                        "symbol": sym,
                        "slot_open_ms": t_slot,
                        "raw_target_units": raw_target,
                        "rounded_target_units": rounded_target,
                        "skipped_units": exec_delta,
                        "executed_units": 0.0,
                        "held_units": float(pos.qty),
                        "rule_source": rule_source,
                        "rule_hash": rule_hash,
                        "status": "rejected",
                        "reason": ",".join(val_check.reasons),
                    }
                )
                rejection_rows.append(
                    {
                        "run_id": config.run_id,
                        "account_id": config.account_id,
                        "intent_id": eff_intent_id,
                        "group_id": eff_group,
                        "symbol": sym,
                        "timestamp_ms": t_slot,
                        "stage": "slot_execution_guard",
                        "reasons": ",".join(val_check.reasons),
                    }
                )
                # Failed ex-post feasibility, missing slot, dead bar, clock, ceiling, or cap invalidates replay.
                invalidating_reasons = {
                    "missing_raw_5m_slot",
                    "raw_5m_slot_timestamp_mismatch",
                    "invalid_raw_5m_clock",
                    "raw_5m_bar_availability_at_or_after_wall",
                    "invalid_raw_5m_ohlc",
                    "zero_or_invalid_raw_5m_volume",
                    "capacity_limit_exceeded",
                    "invalid_participation_ceiling",
                    "participation_ceiling_exceeds_hard_limit",
                    "hard_last_active_ceiling_veto",
                }
                if any(r in invalidating_reasons for r in val_check.reasons):
                    if val_check.hard_ceiling_vetoed:
                        unpriceable_invalid = True
                    _record_violation(
                        t_slot,
                        sym,
                        "EXECUTION_GUARD_FAILURE",
                        f"action={action_kind} reasons={','.join(val_check.reasons)}",
                    )
                group_outcomes.setdefault(eff_group, []).append((sym, False))
                continue

            # Execute fill at raw 5m perp open (after rechecking actual execution margin on gaps!).
            assert val_check.executable_price is not None
            fill_px = float(val_check.executable_price)

            if risk_increasing and sym in valid_m_scheds and valid_m_scheds[sym].is_effective_at(t_slot):
                act_qtys = {s: positions[s].qty for s in symbols}
                act_avgs = {s: positions[s].avg_entry_price for s in symbols}
                act_mults = {s: positions[s].multiplier for s in symbols}
                act_px: dict[str, float] = {}
                for s in symbols:
                    if s == sym:
                        act_px[s] = fill_px
                    else:
                        mb = mark_idx_by_sym[s].get(t_slot)
                        if _mark_bar_valid_extrema(mb):
                            assert mb is not None
                            act_px[s] = float(mb["open"])
                        else:
                            act_px[s] = (
                                _latest_known_mark_close(s, eff_dec_ms)
                                or (positions[s].last_accounting_mark if positions[s].last_accounting_mark > 0.0 else None)
                                or positions[s].avg_entry_price
                                or fill_px
                            )
                exec_usable_c = min(
                    _policy_visible_cash_at(eff_dec_ms),
                    float(cash_usdt - _unreleased_positive_credits_at(eff_dec_ms)),
                )
                act_fee = abs(exec_delta) * mult * fill_px * cost_rate
                act_realized = 0.0
                inter_fail = False
                if abs(pos.qty) <= 1e-12:
                    act_avgs[sym] = fill_px
                elif is_flip:
                    act_realized = pos.qty * mult * (fill_px - pos.avg_entry_price)
                    close_fee = abs(pos.qty) * mult * fill_px * cost_rate
                    if exec_usable_c + act_realized - close_fee <= 0.0:
                        inter_fail = True
                    act_avgs[sym] = fill_px
                else:
                    act_avgs[sym] = (
                        abs(pos.qty) * pos.avg_entry_price + abs(exec_delta) * fill_px
                    ) / abs(rounded_target)
                act_qtys[sym] = rounded_target
                act_eval = _evaluate_portfolio_risk_state(
                    state_name="execution_gap_margin_recheck",
                    qtys=act_qtys,
                    avg_entries=act_avgs,
                    multipliers=act_mults,
                    cash_usdt=exec_usable_c + act_realized - act_fee,
                    eval_prices=act_px,
                    interval_lows=act_px,
                    interval_highs=act_px,
                    margin_schedules=valid_m_scheds,
                    close_reserve_bp=close_reserve_bp,
                    asof_start_ms=t_slot,
                )
                if (
                    inter_fail
                    or act_eval["equity_usdt"] < act_eval["init_margin_usdt"] + act_eval["close_reserve_usdt"]
                    or act_eval["maint_headroom_usdt"] <= 0.0
                ):
                    _record_violation(
                        t_slot,
                        sym,
                        "INSUFFICIENT_ENTRY_MARGIN",
                        f"Actual gap-fill execution margin failed at fill_px={fill_px:.6f}: "
                        f"IM+reserve={act_eval['init_margin_usdt'] + act_eval['close_reserve_usdt']:.4f}, "
                        f"fee={act_fee:.4f}, equity={act_eval['equity_usdt']:.4f}",
                    )
                    attempt_rows.append(
                        {
                            "run_id": config.run_id,
                            "account_id": config.account_id,
                            "intent_id": eff_intent_id,
                            "group_id": eff_group,
                            "symbol": sym,
                            "slot_open_ms": t_slot,
                            "raw_target_units": raw_target,
                            "rounded_target_units": rounded_target,
                            "skipped_units": exec_delta,
                            "executed_units": 0.0,
                            "held_units": float(pos.qty),
                            "rule_source": rule_source,
                            "rule_hash": rule_hash,
                            "status": "rejected",
                            "reason": "insufficient_execution_margin",
                        }
                    )
                    rejection_rows.append(
                        {
                            "run_id": config.run_id,
                            "account_id": config.account_id,
                            "intent_id": eff_intent_id,
                            "group_id": eff_group,
                            "symbol": sym,
                            "timestamp_ms": t_slot,
                            "stage": "execution_margin_recheck",
                            "reasons": "insufficient_execution_margin",
                        }
                    )
                    if eff_cohort is not None and abs(pos.qty) <= 1e-12:
                        omitted_cohorts_local.add(eff_cohort)
                    group_outcomes.setdefault(eff_group, []).append((sym, False))
                    continue

            q_before = pos.qty

            legs_to_apply: list[tuple[str, float, float, str | None]] = (
                [
                    ("reverse_close", -q_before, 0.0, pos.cohort_id),
                    ("reverse_open", rounded_target, rounded_target, eff_cohort),
                ]
                if is_flip
                else [(action_kind, exec_delta, rounded_target, eff_cohort)]
            )
            tot_r = 0.0
            tot_f = 0.0
            for leg_action, leg_delta, leg_target, leg_cohort in legs_to_apply:
                turn = abs(leg_delta) * mult * fill_px
                fee = turn * cost_rate
                realized = 0.0
                q_prev = pos.qty
                if leg_action in ("exit", "trim", "reverse_close") or (
                    leg_action in ("safety", "terminal")
                    and abs(q_prev) > 1e-12
                    and math.copysign(1.0, leg_delta) != math.copysign(1.0, q_prev)
                ):
                    realized = -leg_delta * mult * (fill_px - pos.avg_entry_price)
                    new_q = q_prev + leg_delta
                    if abs(new_q) <= 1e-12:
                        new_q = 0.0
                    pos.qty = new_q
                    if pos.qty == 0.0:
                        pos.avg_entry_price = 0.0
                    else:
                        pos.last_fill_price = fill_px
                else:
                    new_q = q_prev + leg_delta
                    if abs(q_prev) <= 1e-12:
                        pos.avg_entry_price = fill_px
                        pos.qty = new_q
                        pos.last_funding_ms = t_slot
                        pos.last_fill_price = fill_px
                        pos.last_accounting_mark = fill_px
                        _start_episode(
                            pos,
                            open_ms=t_slot,
                            side=1 if new_q > 0 else -1,
                            abs_qty=abs(new_q),
                            role=eff_role,
                            sleeve=primary.sleeve,
                            cohort_id=leg_cohort,
                            initial_risk_usdt=primary.initial_risk_usdt,
                        )
                    else:
                        pos.avg_entry_price = (
                            abs(q_prev) * pos.avg_entry_price + abs(leg_delta) * fill_px
                        ) / abs(new_q)
                        pos.qty = new_q
                        pos.last_fill_price = fill_px
                        pos.ep_max_abs_qty = max(pos.ep_max_abs_qty, abs(new_q))
                        if pos.role != eff_role:
                            pos.role = eff_role
                            pos.role_history.append((t_slot, eff_role))

                cash_delta = realized - fee
                cash_usdt += cash_delta
                policy_fill_cash_usdt += cash_delta
                cum_realized_px_pnl += realized
                cum_fees += fee
                cum_turnover += turn
                pos.ep_realized_px_pnl += realized
                pos.ep_fees += fee
                pos.ep_turnover += turn
                fill_signed_deltas[sym] += leg_delta
                event_cash_deltas.append(cash_delta)
                tot_r += realized
                tot_f += fee

                fill_rows.append(
                    {
                        "run_id": config.run_id,
                        "account_id": config.account_id,
                        "event_id": _next_event_id("fill"),
                        "intent_id": eff_intent_id,
                        "group_id": eff_group,
                        "cohort_id": pos.cohort_id or leg_cohort,
                        "symbol": sym,
                        "sleeve": primary.sleeve,
                        "role": eff_role,
                        "action": leg_action,
                        "decision_ms": eff_dec_ms,
                        "release_ms": eff_rel_ms,
                        "fill_ms": t_slot,
                        "raw_target_units": raw_target,
                        "rounded_target_units": leg_target,
                        "pre_fill_units": float(q_prev),
                        "delta_units": float(leg_delta),
                        "post_fill_units": float(pos.qty),
                        "multiplier": float(mult),
                        "fill_price": fill_px,
                        "turnover_usdt": float(turn),
                        "fee_usdt": float(fee),
                        "realized_px_pnl_usdt": float(realized),
                        "cash_after_usdt": float(cash_usdt),
                        "dust_adjusted": dust_adjusted,
                        "rule_source": rule_source,
                        "rule_hash": rule_hash,
                    }
                )
                if pos.qty == 0.0:
                    _validate_full_funding_spell(sym, pos, t_slot)
                    _close_episode(pos, t_slot, leg_action)

            attempt_rows.append(
                {
                    "run_id": config.run_id,
                    "account_id": config.account_id,
                    "intent_id": eff_intent_id,
                    "group_id": eff_group,
                    "symbol": sym,
                    "slot_open_ms": t_slot,
                    "raw_target_units": raw_target,
                    "rounded_target_units": rounded_target,
                    "skipped_units": 0.0,
                    "executed_units": float(exec_delta),
                    "held_units": float(pos.qty),
                    "rule_source": rule_source,
                    "rule_hash": rule_hash,
                    "status": "filled",
                    "reason": "ok",
                }
            )
            slot_fills_applied.append(
                {
                    "symbol": sym,
                    "group_id": eff_group,
                    "pre_qty": float(q_before),
                    "post_qty": float(pos.qty),
                    "post_avg": float(pos.avg_entry_price),
                    "cash_delta": float(tot_r - tot_f),
                    "risk_increasing": abs(pos.qty) > abs(q_before) or is_flip,
                }
            )
            group_outcomes.setdefault(eff_group, []).append((sym, True))

        # Log linked-leg partial fill risk if a multi-leg group had mixed fill/skip outcomes.
        for gid, outcomes in group_outcomes.items():
            if len(outcomes) > 1:
                n_ok = sum(1 for _, ok in outcomes if ok)
                if 0 < n_ok < len(outcomes):
                    attempt_rows.append(
                        {
                            "run_id": config.run_id,
                            "account_id": config.account_id,
                            "intent_id": f"group:{gid}",
                            "group_id": gid,
                            "symbol": ",".join(s for s, _ in outcomes),
                            "slot_open_ms": t_slot,
                            "status": "linked_leg_risk",
                            "reason": f"partial_group_fill:{n_ok}/{len(outcomes)}",
                        }
                    )

        # ---- Phase 5: Intrabar raw funding settlements & intrabar venue settlements in (t_slot, t_end) ----
        cash_after_fills = cash_usdt
        intrabar_debits = 0.0
        for sym in symbols:
            pos = positions[sym]
            if abs(pos.qty) > 1e-12:
                _, deb = _settle_funding_window(sym, t_slot, t_end - 1)
                intrabar_debits += deb
                cutoff_p5 = _position_funding_cutoff_ms(sym, pos)
                pos.last_funding_ms = (
                    min(t_end - 1, cutoff_p5) if cutoff_p5 is not None else (t_end - 1)
                )
                spec_mid = v_reg.next_settlement_for(
                    sym, int(pos.spell_start_ms or 0), instrument_id=pos.instrument_id
                )
                if (
                    spec_mid is not None
                    and t_slot < int(spec_mid.settlement_ms) < t_end
                    and _settlement_key(sym, spec_mid) not in consumed_settlements
                ):
                    _apply_venue_settlement(sym, pos, spec_mid)
        post_fill_debits_only_cash = cash_after_fills + intrabar_debits

        # ---- Phase 6: 5-minute simultaneous adverse mark extrema & margin bound ----
        post_fill_qtys = {sym: positions[sym].qty for sym in symbols}
        post_fill_avgs = {sym: positions[sym].avg_entry_price for sym in symbols}
        post_fill_mults = {sym: positions[sym].multiplier for sym in symbols}

        held_syms = [
            sym
            for sym in symbols
            if abs(pre_fill_qtys[sym]) > 1e-12 or abs(post_fill_qtys[sym]) > 1e-12
        ]

        if not held_syms:
            slot_min_eq = float(cash_usdt)
            slot_close_eq = float(cash_usdt)
            slot_min_headroom = float(cash_usdt)
            slot_max_im = 0.0
            slot_worst_mm = 0.0
            slot_worst_res = 0.0
            slot_max_lev = 0.0
            worst_state_name = "flat"
            missing_extrema = False
        else:
            missing_extrema = False
            m_open_map: dict[str, float] = {}
            m_high_map: dict[str, float] = {}
            m_low_map: dict[str, float] = {}
            m_close_map: dict[str, float] = {}

            for sym in held_syms:
                m_bar = mark_idx_by_sym[sym].get(t_slot)
                if not _mark_bar_valid_extrema(m_bar):
                    missing_extrema = True
                    _record_violation(
                        t_slot,
                        sym,
                        "MISSING_HELD_EXTREMA",
                        f"Missing or invalid 5m mark_klines extrema for held {sym} at {t_slot}",
                    )
                    fallback = positions[sym].last_accounting_mark or positions[sym].avg_entry_price
                    m_open_map[sym] = fallback
                    m_high_map[sym] = fallback
                    m_low_map[sym] = fallback
                    m_close_map[sym] = fallback
                else:
                    assert m_bar is not None
                    m_open_map[sym] = float(m_bar["open"])
                    m_high_map[sym] = float(m_bar["high"])
                    m_low_map[sym] = float(m_bar["low"])
                    m_close_map[sym] = float(m_bar["close"])
                    positions[sym].last_accounting_mark = float(m_bar["close"])

            def _adverse_prices(
                q_map: Mapping[str, float],
                syms: Sequence[str] = held_syms,
                lo_m: Mapping[str, float] = m_low_map,
                hi_m: Mapping[str, float] = m_high_map,
            ) -> dict[str, float]:
                return {s: (lo_m[s] if q_map[s] > 0.0 else hi_m[s]) for s in syms}

            candidate_states: list[dict[str, Any]] = []
            # 1) Pre-fill opening gap (with funding debits before credits).
            if any(abs(pre_fill_qtys[s]) > 1e-12 for s in held_syms):
                candidate_states.append(
                    _evaluate_portfolio_risk_state(
                        state_name="pre_fill_open_gap",
                        qtys={s: pre_fill_qtys[s] for s in held_syms},
                        avg_entries={s: pre_fill_avgs[s] for s in held_syms},
                        multipliers={s: pre_fill_mults[s] for s in held_syms},
                        cash_usdt=pre_fill_debits_only_cash,
                        eval_prices=m_open_map,
                        interval_lows=m_low_map,
                        interval_highs=m_high_map,
                        margin_schedules=valid_m_scheds,
                        close_reserve_bp=close_reserve_bp,
                        asof_start_ms=t_slot,
                        asof_end_ms=t_end - 1,
                    )
                )

            # 2) Post-fill simultaneous adverse mark extrema (long lows + short highs simultaneously).
            if any(abs(post_fill_qtys[s]) > 1e-12 for s in held_syms):
                candidate_states.append(
                    _evaluate_portfolio_risk_state(
                        state_name="post_fill_simultaneous_adverse",
                        qtys={s: post_fill_qtys[s] for s in held_syms},
                        avg_entries={s: post_fill_avgs[s] for s in held_syms},
                        multipliers={s: post_fill_mults[s] for s in held_syms},
                        cash_usdt=post_fill_debits_only_cash,
                        eval_prices=_adverse_prices(post_fill_qtys),
                        interval_lows=m_low_map,
                        interval_highs=m_high_map,
                        margin_schedules=valid_m_scheds,
                        close_reserve_bp=close_reserve_bp,
                        asof_start_ms=t_slot,
                        asof_end_ms=t_end - 1,
                    )
                )

            # 3) Multi-leg intermediate orders & linked hedge failure states at t_slot.
            intermediate_im_breach_state: dict[str, Any] | None = None
            if len(slot_fills_applied) >= 2:
                orderings: list[tuple[str, list[dict[str, Any]]]] = [
                    ("forward", list(slot_fills_applied)),
                    ("reverse", list(reversed(slot_fills_applied))),
                    (
                        "risk_inc_first",
                        sorted(slot_fills_applied, key=lambda x: (not x["risk_increasing"], x["symbol"])),
                    ),
                ]
                for ord_name, seq_fills in orderings:
                    cur_q = {s: pre_fill_qtys[s] for s in held_syms}
                    cur_avg = {s: pre_fill_avgs[s] for s in held_syms}
                    cur_c = pre_fill_debits_only_cash
                    for step_i, fl in enumerate(seq_fills[:-1]):
                        fs = fl["symbol"]
                        cur_q[fs] = fl["post_qty"]
                        cur_avg[fs] = fl["post_avg"]
                        cur_c += fl["cash_delta"]
                        for px_lbl, px_map in (("open", m_open_map), ("adverse", _adverse_prices(cur_q))):
                            st_inter = _evaluate_portfolio_risk_state(
                                state_name=f"leg_order:{ord_name}:{step_i}:{px_lbl}",
                                qtys=cur_q,
                                avg_entries=cur_avg,
                                multipliers={s: post_fill_mults[s] for s in held_syms},
                                cash_usdt=cur_c,
                                eval_prices=px_map,
                                interval_lows=m_low_map,
                                interval_highs=m_high_map,
                                margin_schedules=valid_m_scheds,
                                close_reserve_bp=close_reserve_bp,
                                asof_start_ms=t_slot,
                                asof_end_ms=t_end - 1,
                            )
                            candidate_states.append(st_inter)
                            if (
                                px_lbl == "open"
                                and fl["risk_increasing"]
                                and st_inter["equity_usdt"]
                                < st_inter["init_margin_usdt"] + st_inter["close_reserve_usdt"]
                                and intermediate_im_breach_state is None
                            ):
                                intermediate_im_breach_state = st_inter

                # Linked hedge failure: one leg in a group fills while sibling hedge leg fails.
                fills_by_gid: dict[str, list[dict[str, Any]]] = {}
                for fl in slot_fills_applied:
                    fills_by_gid.setdefault(fl["group_id"], []).append(fl)
                for gid, g_fills in fills_by_gid.items():
                    if len(g_fills) >= 2:
                        for solo in g_fills:
                            cur_q = {s: pre_fill_qtys[s] for s in held_syms}
                            cur_avg = {s: pre_fill_avgs[s] for s in held_syms}
                            cur_q[solo["symbol"]] = solo["post_qty"]
                            cur_avg[solo["symbol"]] = solo["post_avg"]
                            cur_c = pre_fill_debits_only_cash + solo["cash_delta"]
                            candidate_states.append(
                                _evaluate_portfolio_risk_state(
                                    state_name=f"linked_hedge_failure:{gid}:{solo['symbol']}",
                                    qtys=cur_q,
                                    avg_entries=cur_avg,
                                    multipliers={s: post_fill_mults[s] for s in held_syms},
                                    cash_usdt=cur_c,
                                    eval_prices=_adverse_prices(cur_q),
                                    interval_lows=m_low_map,
                                    interval_highs=m_high_map,
                                    margin_schedules=valid_m_scheds,
                                    close_reserve_bp=close_reserve_bp,
                                    asof_start_ms=t_slot,
                                    asof_end_ms=t_end - 1,
                                )
                            )

            # Aggregate worst-case conservative bound across all sub-states.
            worst_hr = min(candidate_states, key=lambda st: st["maint_headroom_usdt"])
            worst_eq = min(candidate_states, key=lambda st: st["equity_usdt"])
            slot_min_eq = float(worst_eq["equity_usdt"])
            slot_min_headroom = float(worst_hr["maint_headroom_usdt"])
            slot_max_im = float(max(st["init_margin_usdt"] for st in candidate_states))
            slot_worst_mm = float(worst_hr["maint_margin_usdt"])
            slot_worst_res = float(worst_hr["close_reserve_usdt"])
            slot_max_lev = float(max(st["leverage"] for st in candidate_states))
            worst_state_name = str(worst_hr["state_name"])

            for st in candidate_states:
                if (
                    st["missing_margin_syms"]
                    or st["unverified_margin_syms"]
                    or st["expired_margin_syms"]
                    or st["mismatched_margin_syms"]
                ):
                    safety_unverified = True
                    certification_valid = False
                    if st["missing_margin_syms"]:
                        _record_violation(
                            t_slot,
                            ",".join(st["missing_margin_syms"]),
                            "UNRESOLVED_MARGIN_BOUND",
                            "Missing SymbolMarginSchedule for held position",
                        )
                    if st["expired_margin_syms"]:
                        _record_violation(
                            t_slot,
                            ",".join(st["expired_margin_syms"]),
                            "EXPIRED_MARGIN_SCHEDULE",
                            f"SymbolMarginSchedule not effective across [{t_slot}, {t_end})",
                        )
                    if st["mismatched_margin_syms"]:
                        _record_violation(
                            t_slot,
                            ",".join(st["mismatched_margin_syms"]),
                            "MARGIN_SCHEDULE_SYMBOL_MISMATCH",
                            "SymbolMarginSchedule symbol does not match held symbol",
                        )

            if intermediate_im_breach_state is not None:
                liquidation_or_safety_breached = True
                certification_valid = False
                _record_violation(
                    t_slot,
                    ",".join(held_syms),
                    "INTERMEDIATE_STATE_INIT_MARGIN_BREACH",
                    f"state={intermediate_im_breach_state['state_name']} "
                    f"eq={intermediate_im_breach_state['equity_usdt']:.6f} "
                    f"< im+reserve={intermediate_im_breach_state['init_margin_usdt'] + intermediate_im_breach_state['close_reserve_usdt']:.6f}",
                )

            if slot_min_headroom <= 0.0 or slot_min_eq <= 0.0:
                liquidation_or_safety_breached = True
                certification_valid = False
                code = (
                    "LIQUIDATION_BREACH"
                    if slot_min_eq <= slot_worst_mm
                    else "SAFETY_BREACH_MAINT_PLUS_RESERVE"
                )
                violations.append(
                    {
                        "timestamp_ms": t_slot,
                        "symbol": ",".join(held_syms),
                        "code": code,
                        "detail": (
                            f"CONSERVATIVE_BOUND_BREACH_SAFETY_UNPROVED state={worst_state_name} "
                            f"min_eq={slot_min_eq:.6f} mm={slot_worst_mm:.6f} "
                            f"reserve={slot_worst_res:.6f} headroom={slot_min_headroom:.6f}"
                        ),
                    }
                )

            # End-of-5m close MTM using mark_close (for reporting & hourly MTM continuity).
            close_unr = sum(
                post_fill_qtys[s] * post_fill_mults[s] * (m_close_map[s] - post_fill_avgs[s])
                for s in held_syms
                if abs(post_fill_qtys[s]) > 1e-12
            )
            slot_close_eq = float(cash_usdt + close_unr)

        peak_equity = max(peak_equity, slot_close_eq)
        min_adverse_equity = min(min_adverse_equity, slot_min_eq)
        min_maint_headroom = min(min_maint_headroom, slot_min_headroom)
        peak_init_margin = max(peak_init_margin, slot_max_im)
        peak_leverage = max(peak_leverage, slot_max_lev)
        adverse_dd_now = max(0.0, peak_equity - slot_min_eq)
        max_adverse_dd_usdt = max(max_adverse_dd_usdt, adverse_dd_now)

        risk_5m_rows.append(
            {
                "open_ms": t_slot,
                "close_ms": t_end,
                "cash_usdt": float(cash_usdt),
                "close_equity_usdt": float(slot_close_eq),
                "min_equity_usdt": float(slot_min_eq),
                "init_margin_usdt": float(slot_max_im),
                "maint_margin_usdt": float(slot_worst_mm),
                "close_reserve_usdt": float(slot_worst_res),
                "maint_headroom_usdt": float(slot_min_headroom),
                "leverage": float(slot_max_lev),
                "adverse_dd_usdt": float(adverse_dd_now),
                "adverse_dd_pct": float(adverse_dd_now / config.initial_capital_usdt),
                "worst_risk_state": worst_state_name,
                "missing_extrema": bool(missing_extrema),
            }
        )

        # Emit hourly MTM at exact UTC hour boundaries or on the final slot.
        if (t_end % HOUR_MS == 0) or (slot_idx == len(slot_grid) - 1):
            bar_pnl = float(slot_close_eq - prev_hour_equity)
            prev_hour_equity = slot_close_eq
            hourly_mtm_rows.append(
                {
                    "close_ms": t_end,
                    "cash_usdt": float(cash_usdt),
                    "equity_usdt": float(slot_close_eq),
                    "bar_pnl_usdt": bar_pnl,
                    "bar_pct": float(bar_pnl / config.initial_capital_usdt),
                    "min_equity_5m_usdt": float(slot_min_eq),
                    "maint_headroom_usdt": float(slot_min_headroom),
                    "leverage": float(slot_max_lev),
                }
            )

        # ---- Phase 7: Causal decision invocation at t_end (after 5m bar matures) ----
        is_dec_pt = (
            (explicit_dec_set is not None and t_end in explicit_dec_set)
            or (
                explicit_dec_set is None
                and config.decision_clock_ms > 0
                and t_end % int(config.decision_clock_ms) == 0
            )
        )
        if is_dec_pt and t_end < end_cap and t_end < DEV_CUTOFF_MS:
            _invoke_decisions(t_end)

    # Settle any exact boundary funding event or venue settlement at t_last_end (< W).
    if slot_grid:
        t_last_end = slot_grid[-1] + FIVE_MIN_MS
        if t_last_end < DEV_CUTOFF_MS:
            for sym in symbols:
                pos = positions[sym]
                if abs(pos.qty) > 1e-12:
                    if t_last_end > pos.last_funding_ms:
                        _settle_funding_window(sym, pos.last_funding_ms, t_last_end)
                        cutoff_end = _position_funding_cutoff_ms(sym, pos)
                        pos.last_funding_ms = (
                            min(t_last_end, cutoff_end) if cutoff_end is not None else t_last_end
                        )
                    else:
                        _validate_full_funding_spell(sym, pos, t_last_end)
                    spec_end = v_reg.next_settlement_for(
                        sym, int(pos.spell_start_ms or 0), instrument_id=pos.instrument_id
                    )
                    if (
                        spec_end is not None
                        and int(spec_end.settlement_ms) <= t_last_end
                        and _settlement_key(sym, spec_end) not in consumed_settlements
                    ):
                        _apply_venue_settlement(sym, pos, spec_end)

    # End-of-replay terminal check (NEVER fabricate end_of_data mark-as-fill!).
    open_end_rows: list[dict[str, Any]] = []
    open_unrealized_total = 0.0
    for sym in symbols:
        pos = positions[sym]
        if abs(pos.qty) > 1e-12:
            mk = pos.last_accounting_mark or pos.avg_entry_price
            unr = pos.qty * pos.multiplier * (mk - pos.avg_entry_price)
            open_unrealized_total += unr
            open_end_rows.append(
                {
                    "symbol": sym,
                    "instrument_id": pos.instrument_id,
                    "signed_units": float(pos.qty),
                    "avg_entry_price": float(pos.avg_entry_price),
                    "last_mark_price": float(mk),
                    "unrealized_pnl_usdt": float(unr),
                    "spell_start_ms": pos.spell_start_ms,
                    "role": pos.role,
                    "cohort_id": pos.cohort_id,
                }
            )

    if open_end_rows:
        terminal_status = "OPEN_UNCLOSED_AT_END"
        if config.require_terminal_flat:
            _record_violation(
                slot_grid[-1] + FIVE_MIN_MS if slot_grid else end_cap,
                ",".join(r["symbol"] for r in open_end_rows),
                "TERMINAL_OPEN_POSITION",
                "Open inventory remained at authorized_end_ms (no end-of-data mark-as-fill allowed)",
            )
    else:
        terminal_status = "FLAT_CLEAN"

    final_equity = float(cash_usdt + open_unrealized_total)
    # Reconcile hourly MTM final row if post-final-slot boundary funding occurred.
    if hourly_mtm_rows and abs(hourly_mtm_rows[-1]["equity_usdt"] - final_equity) > 1e-12:
        diff_eq = final_equity - hourly_mtm_rows[-1]["equity_usdt"]
        hourly_mtm_rows[-1]["equity_usdt"] = final_equity
        hourly_mtm_rows[-1]["cash_usdt"] = float(cash_usdt)
        hourly_mtm_rows[-1]["bar_pnl_usdt"] += diff_eq
        hourly_mtm_rows[-1]["bar_pct"] = float(
            hourly_mtm_rows[-1]["bar_pnl_usdt"] / config.initial_capital_usdt
        )

    # Exact ledger reconciliation to <= 1e-8 USDT across events, episodes, hourly MTM, inventory.
    total_price_pnl_incl_settle = float(
        cum_realized_px_pnl + cum_settlement_pnl + open_unrealized_total
    )
    expected_final_eq = float(
        config.initial_capital_usdt + total_price_pnl_incl_settle + cum_funding - cum_fees
    )
    equity_err = abs(final_equity - expected_final_eq)
    cash_err = abs((cash_usdt - config.initial_capital_usdt) - sum(event_cash_deltas))
    mtm_sum = float(sum(r["bar_pnl_usdt"] for r in hourly_mtm_rows))
    mtm_err = abs(mtm_sum - (final_equity - config.initial_capital_usdt)) if hourly_mtm_rows else abs(
        final_equity - config.initial_capital_usdt
    )
    closed_ep_net = float(sum(r["net_pnl_usdt"] for r in episode_rows))
    open_ep_net = float(
        sum(
            positions[s].ep_realized_px_pnl
            + positions[s].ep_settlement_pnl
            + positions[s].ep_funding
            - positions[s].ep_fees
            for s in symbols
            if positions[s].episode_id is not None
        )
        + open_unrealized_total
    )
    episode_err = abs((closed_ep_net + open_ep_net) - (final_equity - config.initial_capital_usdt))
    sleeve_net_by_name: dict[str, float] = {}
    for erow in episode_rows:
        sl = str(erow["sleeve"])
        sleeve_net_by_name[sl] = sleeve_net_by_name.get(sl, 0.0) + float(erow["net_pnl_usdt"])
    for s in symbols:
        p_s = positions[s]
        if p_s.episode_id is not None:
            mk_s = p_s.last_accounting_mark or p_s.avg_entry_price
            unr_s = p_s.qty * p_s.multiplier * (mk_s - p_s.avg_entry_price)
            sl = str(p_s.sleeve)
            sleeve_net_by_name[sl] = sleeve_net_by_name.get(sl, 0.0) + float(
                p_s.ep_realized_px_pnl
                + p_s.ep_settlement_pnl
                + p_s.ep_funding
                - p_s.ep_fees
                + unr_s
            )
    sleeve_err = abs(sum(sleeve_net_by_name.values()) - (final_equity - config.initial_capital_usdt))
    inv_err = max(
        (abs(fill_signed_deltas[s] - positions[s].qty) for s in symbols),
        default=0.0,
    )
    max_reconcile_err = max(equity_err, cash_err, mtm_err, episode_err, sleeve_err, inv_err)
    reconciled_ok = max_reconcile_err <= V2_LEDGER_TOLERANCE_USDT
    if not reconciled_ok:
        _record_violation(
            end_cap,
            "*",
            "LEDGER_RECONCILIATION_ERROR",
            f"max_err={max_reconcile_err:.3e} > tol={V2_LEDGER_TOLERANCE_USDT:.1e}",
        )

    be_bp_side: float | None = (
        float(10_000.0 * (total_price_pnl_incl_settle + cum_funding) / cum_turnover)
        if cum_turnover > 0.0
        else None
    )

    safety_verif_status = (
        "SAFETY_UNVERIFIED"
        if safety_unverified
        else ("BREACHED" if liquidation_or_safety_breached else "VERIFIED_BOUND")
    )

    if unpriceable_invalid:
        verdict: Literal[
            "PASS", "INVALID", "UNPRICEABLE_INVALID", "SAFETY_UNVERIFIED", "UNVERIFIED_EXECUTION"
        ] = "UNPRICEABLE_INVALID"
    elif exec_verif_status == "UNVERIFIED_EXECUTION":
        verdict = "UNVERIFIED_EXECUTION"
    elif not replay_valid or liquidation_or_safety_breached:
        verdict = "INVALID"
    elif safety_unverified:
        verdict = "SAFETY_UNVERIFIED"
    else:
        verdict = "PASS"

    net_pnl_usdt = float(final_equity - config.initial_capital_usdt)
    summary = {
        "engine_version": V2_ENGINE_VERSION,
        "account_mode": config.account_mode,
        "initial_capital_usdt": float(config.initial_capital_usdt),
        "final_cash_usdt": float(cash_usdt),
        "final_equity_usdt": float(final_equity),
        "net_pnl_usdt": net_pnl_usdt,
        "net_pct": float(net_pnl_usdt / config.initial_capital_usdt),
        "realized_price_pnl_usdt": float(cum_realized_px_pnl),
        "settlement_pnl_usdt": float(cum_settlement_pnl),
        "unrealized_price_pnl_usdt": float(open_unrealized_total),
        "total_price_pnl_usdt": total_price_pnl_incl_settle,
        "funding_usdt": float(cum_funding),
        "fees_usdt": float(cum_fees),
        "turnover_usdt": float(cum_turnover),
        "account_be_bp_side": be_bp_side,
        "n_intents": len(intent_rows),
        "n_fills": len(fill_rows),
        "n_rejections": len(rejection_rows),
        "n_funding_events": len(funding_rows),
        "n_settlements": len(settlement_rows),
        "n_violations": len(violations),
        "min_adverse_equity_usdt": float(min_adverse_equity),
        "min_maint_headroom_usdt": float(min_maint_headroom),
        "peak_init_margin_usdt": float(peak_init_margin),
        "peak_leverage": float(peak_leverage),
        "max_adverse_dd_usdt": float(max_adverse_dd_usdt),
        "max_adverse_dd_pct": float(max_adverse_dd_usdt / config.initial_capital_usdt),
        "liquidation_or_safety_breached": bool(liquidation_or_safety_breached),
        "terminal_status": terminal_status,
        "by_sleeve_net_pnl_usdt": dict(sorted(sleeve_net_by_name.items())),
    }
    reconciliation = {
        "tolerance_usdt": V2_LEDGER_TOLERANCE_USDT,
        "reconciled": bool(reconciled_ok),
        "equity_err_usdt": float(equity_err),
        "cash_err_usdt": float(cash_err),
        "hourly_mtm_err_usdt": float(mtm_err),
        "episode_err_usdt": float(episode_err),
        "sleeve_err_usdt": float(sleeve_err),
        "inventory_err_units": float(inv_err),
        "max_err_usdt": float(max_reconcile_err),
    }

    return V2ReplayResult(
        engine_version=V2_ENGINE_VERSION,
        run_id=config.run_id,
        account_id=config.account_id,
        account_mode=config.account_mode,
        verdict=verdict,
        replay_valid=bool(replay_valid),
        certification_valid=bool(certification_valid and replay_valid and not safety_unverified),
        execution_verification_status=exec_verif_status,
        safety_verification_status=safety_verif_status,
        terminal_status=terminal_status,
        config_digest=config.config_digest(),
        data_digest=config.data_digest,
        rules_digest=r_sched.schedule_digest(),
        venue_registry_digest=v_reg.registry_digest(),
        intents=pd.DataFrame(intent_rows),
        attempts=pd.DataFrame(attempt_rows),
        rejections=pd.DataFrame(rejection_rows),
        fills=pd.DataFrame(fill_rows),
        funding_events=pd.DataFrame(funding_rows),
        settlements=pd.DataFrame(settlement_rows),
        episodes=pd.DataFrame(episode_rows),
        positions_end=pd.DataFrame(open_end_rows),
        risk_5m=pd.DataFrame(risk_5m_rows),
        hourly_mtm=pd.DataFrame(hourly_mtm_rows),
        violations=pd.DataFrame(violations),
        frozen_intent_tape=tuple(tape_records),
        omitted_cohorts=frozenset(omitted_cohorts_local),
        summary=summary,
        reconciliation=reconciliation,
    )


def _find_first_divergence(
    econ: V2ReplayResult, exec_res: V2ReplayResult
) -> dict[str, Any] | None:
    """Identify the first chronological divergence between paired Economic and Execution accounts."""
    e_att = econ.attempts
    x_att = exec_res.attempts
    if e_att.empty and x_att.empty:
        return None
    e_map: dict[tuple[int, str], dict[str, Any]] = {}
    if not e_att.empty:
        for row in e_att.to_dict(orient="records"):
            e_map[(int(row["slot_open_ms"]), str(row["symbol"]))] = row
    x_map: dict[tuple[int, str], dict[str, Any]] = {}
    if not x_att.empty:
        for row in x_att.to_dict(orient="records"):
            x_map[(int(row["slot_open_ms"]), str(row["symbol"]))] = row

    for key in sorted(set(e_map) | set(x_map)):
        er = e_map.get(key)
        xr = x_map.get(key)
        if er is None or xr is None:
            return {
                "slot_open_ms": key[0],
                "symbol": key[1],
                "economic_status": None if er is None else er.get("status"),
                "execution_status": None if xr is None else xr.get("status"),
                "reason": "asymmetric_attempt_presence",
            }
        e_u = float(er.get("executed_units", 0.0) or 0.0)
        x_u = float(xr.get("executed_units", 0.0) or 0.0)
        if er.get("status") != xr.get("status") or abs(e_u - x_u) > 1e-12:
            return {
                "slot_open_ms": key[0],
                "symbol": key[1],
                "intent_id": er.get("intent_id"),
                "economic_status": er.get("status"),
                "execution_status": xr.get("status"),
                "economic_units": e_u,
                "execution_units": x_u,
                "execution_reason": xr.get("reason"),
            }
    return None


def run_dual_account_replay(
    *,
    run_id: str,
    initial_capital_usdt: float,
    authorized_start_ms: int,
    authorized_end_ms: int,
    raw_5m_perp_by_symbol: Mapping[str, pd.DataFrame],
    raw_5m_mark_by_symbol: Mapping[str, pd.DataFrame],
    funding_by_symbol: Mapping[str, FundingLedgerV2],
    decide: DecisionFn,
    safety_decide: SafetyDecisionFn | None = None,
    model_ref: ModelRef | None = None,
    venue_registry: VenueStatusRegistry | None = None,
    rule_schedule: MarketRuleSchedule | None = None,
    margin_schedules: Mapping[str, SymbolMarginSchedule] | None = None,
    pit_status_by_symbol: Mapping[str, pd.DataFrame] | None = None,
    prepared_tape: PreparedMarketTape | None = None,
    decision_timestamps_ms: Sequence[int] | None = None,
    cost_bp_per_side: float = DEFAULT_COST_BP_PER_SIDE,
    close_reserve_bp: float | None = None,
    adverse_funding_mult: float = 1.0,
    funding_boundary_shift_ms: int = 0,
    decision_clock_ms: int = HOUR_MS,
    require_terminal_flat: bool = True,
    allow_approximate_filters: bool = True,
    data_digest: str = "",
) -> DualAccountReplayResult:
    """Run matched-capital Economic (continuous) and Execution (grid) accounts independently."""
    common_kw: dict[str, Any] = {
        "prepared_tape": prepared_tape or prepare_market_tape(
            raw_5m_perp_by_symbol=raw_5m_perp_by_symbol,
            raw_5m_mark_by_symbol=raw_5m_mark_by_symbol),
        "raw_5m_perp_by_symbol": raw_5m_perp_by_symbol,
        "raw_5m_mark_by_symbol": raw_5m_mark_by_symbol,
        "funding_by_symbol": funding_by_symbol,
        "decide": decide,
        "safety_decide": safety_decide,
        "model_ref": model_ref,
        "venue_registry": venue_registry,
        "rule_schedule": rule_schedule,
        "margin_schedules": margin_schedules,
        "pit_status_by_symbol": pit_status_by_symbol,
        "decision_timestamps_ms": decision_timestamps_ms,
    }
    econ_cfg = V2ReplayConfig(
        run_id=run_id,
        account_id=f"{run_id}:ECONOMIC:{initial_capital_usdt:g}",
        account_mode="ECONOMIC",
        initial_capital_usdt=initial_capital_usdt,
        authorized_start_ms=authorized_start_ms,
        authorized_end_ms=authorized_end_ms,
        cost_bp_per_side=cost_bp_per_side,
        close_reserve_bp=close_reserve_bp,
        adverse_funding_mult=adverse_funding_mult,
        funding_boundary_shift_ms=funding_boundary_shift_ms,
        decision_clock_ms=decision_clock_ms,
        require_terminal_flat=require_terminal_flat,
        allow_approximate_filters=allow_approximate_filters,
        data_digest=data_digest,
    )
    exec_cfg = V2ReplayConfig(
        run_id=run_id,
        account_id=f"{run_id}:EXECUTION:{initial_capital_usdt:g}",
        account_mode="EXECUTION",
        initial_capital_usdt=initial_capital_usdt,
        authorized_start_ms=authorized_start_ms,
        authorized_end_ms=authorized_end_ms,
        cost_bp_per_side=cost_bp_per_side,
        close_reserve_bp=close_reserve_bp,
        adverse_funding_mult=adverse_funding_mult,
        funding_boundary_shift_ms=funding_boundary_shift_ms,
        decision_clock_ms=decision_clock_ms,
        require_terminal_flat=require_terminal_flat,
        allow_approximate_filters=allow_approximate_filters,
        data_digest=data_digest,
    )
    econ_res = simulate_v2_replay(econ_cfg, **common_kw)
    exec_res = simulate_v2_replay(exec_cfg, **common_kw)
    first_div = _find_first_divergence(econ_res, exec_res)
    delta_usdt = float(exec_res.summary["net_pnl_usdt"] - econ_res.summary["net_pnl_usdt"])
    return DualAccountReplayResult(
        initial_capital_usdt=float(initial_capital_usdt),
        economic=econ_res,
        execution=exec_res,
        first_divergent_state=first_div,
        comparison={
            "economic_net_usdt": econ_res.summary["net_pnl_usdt"],
            "execution_net_usdt": exec_res.summary["net_pnl_usdt"],
            "execution_minus_economic_usdt": delta_usdt,
            "execution_minus_economic_pts": float(100.0 * delta_usdt / initial_capital_usdt),
            "economic_verdict": econ_res.verdict,
            "execution_verdict": exec_res.verdict,
        },
    )


def run_attribution_bridge_replay(
    *,
    run_id: str,
    initial_capital_usdt: float,
    authorized_start_ms: int,
    authorized_end_ms: int,
    raw_5m_perp_by_symbol: Mapping[str, pd.DataFrame],
    raw_5m_mark_by_symbol: Mapping[str, pd.DataFrame],
    funding_by_symbol: Mapping[str, FundingLedgerV2],
    decide: DecisionFn,
    safety_decide: SafetyDecisionFn | None = None,
    model_ref: ModelRef | None = None,
    venue_registry: VenueStatusRegistry | None = None,
    rule_schedule: MarketRuleSchedule | None = None,
    margin_schedules: Mapping[str, SymbolMarginSchedule] | None = None,
    pit_status_by_symbol: Mapping[str, pd.DataFrame] | None = None,
    prepared_tape: PreparedMarketTape | None = None,
    decision_timestamps_ms: Sequence[int] | None = None,
    cost_bp_per_side: float = DEFAULT_COST_BP_PER_SIDE,
    close_reserve_bp: float | None = None,
    adverse_funding_mult: float = 1.0,
    funding_boundary_shift_ms: int = 0,
    decision_clock_ms: int = HOUR_MS,
    require_terminal_flat: bool = True,
    allow_approximate_filters: bool = True,
    data_digest: str = "",
) -> AttributionBridgeResult:
    """Replay E, G, O, X arms and attribute X-E = (O-E) omissions + (G-O) rounding + (X-G) feedback."""
    common_kw: dict[str, Any] = {
        "prepared_tape": prepared_tape or prepare_market_tape(
            raw_5m_perp_by_symbol=raw_5m_perp_by_symbol,
            raw_5m_mark_by_symbol=raw_5m_mark_by_symbol),
        "raw_5m_perp_by_symbol": raw_5m_perp_by_symbol,
        "raw_5m_mark_by_symbol": raw_5m_mark_by_symbol,
        "funding_by_symbol": funding_by_symbol,
        "decide": decide,
        "safety_decide": safety_decide,
        "model_ref": model_ref,
        "venue_registry": venue_registry,
        "rule_schedule": rule_schedule,
        "margin_schedules": margin_schedules,
        "pit_status_by_symbol": pit_status_by_symbol,
        "decision_timestamps_ms": decision_timestamps_ms,
    }

    def _cfg(label: str, mode: AccountMode) -> V2ReplayConfig:
        return V2ReplayConfig(
            run_id=run_id,
            account_id=f"{run_id}:{label}:{initial_capital_usdt:g}",
            account_mode=mode,
            initial_capital_usdt=initial_capital_usdt,
            authorized_start_ms=authorized_start_ms,
            authorized_end_ms=authorized_end_ms,
            cost_bp_per_side=cost_bp_per_side,
            close_reserve_bp=close_reserve_bp,
            adverse_funding_mult=adverse_funding_mult,
            funding_boundary_shift_ms=funding_boundary_shift_ms,
            decision_clock_ms=decision_clock_ms,
            require_terminal_flat=require_terminal_flat,
            allow_approximate_filters=allow_approximate_filters,
            data_digest=data_digest,
        )

    # E: Live continuous Economic account -> captures frozen intent tape.
    arm_e = simulate_v2_replay(_cfg("E", "ECONOMIC"), **common_kw)
    # G: Grid projection on E's frozen intent tape -> captures omission mask.
    arm_g = simulate_v2_replay(
        _cfg("G", "EXECUTION"),
        tape_replay_actions=arm_e.frozen_intent_tape,
        **common_kw,
    )
    # O: Continuous sizes on E's frozen intent tape with G's omission mask.
    arm_o = simulate_v2_replay(
        _cfg("O", "ECONOMIC"),
        tape_replay_actions=arm_e.frozen_intent_tape,
        omitted_cohorts_mask=arm_g.omitted_cohorts,
        **common_kw,
    )
    # X: Live stateful Execution grid account.
    arm_x = simulate_v2_replay(_cfg("X", "EXECUTION"), **common_kw)

    e_net = float(arm_e.summary["net_pnl_usdt"])
    g_net = float(arm_g.summary["net_pnl_usdt"])
    o_net = float(arm_o.summary["net_pnl_usdt"])
    x_net = float(arm_x.summary["net_pnl_usdt"])

    omission_u = o_net - e_net
    rounding_u = g_net - o_net
    feedback_u = x_net - g_net
    total_u = x_net - e_net
    rec_err = abs((omission_u + rounding_u + feedback_u) - total_u)

    # Separate avoided losses vs missed winners on omitted cohorts from E's realized episodes.
    avoided_losses = 0.0
    missed_winners = 0.0
    if not arm_e.episodes.empty and arm_g.omitted_cohorts:
        om_eps = arm_e.episodes.loc[arm_e.episodes["cohort_id"].isin(arm_g.omitted_cohorts)]
        for pnl_val in om_eps["net_pnl_usdt"].tolist():
            pv = float(pnl_val)
            if pv < 0.0:
                avoided_losses += -pv
            elif pv > 0.0:
                missed_winners += pv

    def _exogenous_intent_trace(res: V2ReplayResult) -> list[tuple[int, int, str, float, str]]:
        if res.intents.empty:
            return []
        cols = ["decision_ms", "release_ms", "symbol", "target_units", "role"]
        return [
            (int(r[0]), int(r[1]), str(r[2]), round(float(r[3]), 12), str(r[4]))
            for r in res.intents[cols].itertuples(index=False, name=None)
        ]

    exogenous_equal = _exogenous_intent_trace(arm_e) == _exogenous_intent_trace(arm_x)
    feedback_consistent = (not exogenous_equal) or (abs(feedback_u) <= V2_LEDGER_TOLERANCE_USDT)

    bridge_ok = (
        arm_e.replay_valid
        and arm_g.replay_valid
        and arm_o.replay_valid
        and arm_x.replay_valid
        and rec_err <= V2_LEDGER_TOLERANCE_USDT
        and feedback_consistent
    )
    attr_status: Literal["RESOLVED", "UNRESOLVED_COMBINED_RESIDUAL"] = (
        "RESOLVED" if bridge_ok else "UNRESOLVED_COMBINED_RESIDUAL"
    )
    cap = float(initial_capital_usdt)
    return AttributionBridgeResult(
        initial_capital_usdt=cap,
        attribution_status=attr_status,
        arm_E=arm_e,
        arm_G=arm_g,
        arm_O=arm_o,
        arm_X=arm_x,
        omission_usdt=float(omission_u),
        rounding_usdt=float(rounding_u),
        state_feedback_usdt=float(feedback_u),
        total_usdt=float(total_u),
        omission_pts=float(100.0 * omission_u / cap),
        rounding_pts=float(100.0 * rounding_u / cap),
        state_feedback_pts=float(100.0 * feedback_u / cap),
        total_pts=float(100.0 * total_u / cap),
        avoided_losses_usdt=float(avoided_losses),
        missed_winners_usdt=float(missed_winners),
        reconcile_error_usdt=float(rec_err),
        omitted_cohorts=tuple(sorted(arm_g.omitted_cohorts)),
    )
