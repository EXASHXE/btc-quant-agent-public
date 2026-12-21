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

import math
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal
from typing import Any, Literal

import numpy as np
import pandas as pd

from .eval_harness import (
    DEFAULT_COST_BP_PER_SIDE,
    DISCOVERY_YEARS,
    HOUR_MS,
    MAX_HOLD_MS,
    FundingLedger,
    _compute_causal_daily_vol,
    _prepare_bars,
)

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
