"""Turnover schema validation and UTC close-day daily return alignment."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from .validation import DAY_MS, MIN_EPOCH_MS, REQUIRED_TURNOVER_COLS


def btc_turnover_share_pct(
    fills: pd.DataFrame | None,
    *,
    symbol: str = "BTCUSDT",
    strict: bool = True,
    tol_abs: float = 1e-6,
    tol_rel: float = 1e-9,
) -> float | None:
    """Compute validated symbol share of turnover_usdt; never returns silent 0.0 on missing schema."""
    if fills is None or fills.empty:
        return None
    missing = [c for c in REQUIRED_TURNOVER_COLS if c not in fills.columns]
    if missing:
        if strict:
            raise ValueError(f"fills missing required turnover schema columns: {missing}")
        return None
    if fills["symbol"].isna().any():
        raise ValueError("fills contain null symbol values")
    turnover = fills["turnover_usdt"].to_numpy(dtype="float64")
    delta_units = fills["delta_units"].to_numpy(dtype="float64")
    multiplier = fills["multiplier"].to_numpy(dtype="float64")
    fill_price = fills["fill_price"].to_numpy(dtype="float64")
    if not (
        np.isfinite(turnover).all()
        and np.isfinite(delta_units).all()
        and np.isfinite(multiplier).all()
        and np.isfinite(fill_price).all()
    ):
        raise ValueError("fills contain non-finite turnover/delta/multiplier/fill_price")
    if (multiplier <= 0.0).any() or (fill_price <= 0.0).any():
        raise ValueError("fills contain non-positive multiplier or fill_price")
    if (turnover < 0.0).any():
        raise ValueError("fills contain negative turnover_usdt")
    expected = np.abs(delta_units * multiplier * fill_price)
    tol = tol_abs + tol_rel * np.maximum(1.0, expected)
    bad = np.abs(turnover - expected) > tol
    if bad.any():
        idx = int(np.flatnonzero(bad)[0])
        raise ValueError(
            f"turnover_usdt mismatch at row {idx}: "
            f"actual={turnover[idx]} expected={expected[idx]}"
        )
    tot = float(np.sum(turnover))
    if tot <= 0.0:
        return None
    mask = (fills["symbol"] == symbol).to_numpy(dtype=bool)
    return round(100.0 * float(np.sum(turnover[mask])) / tot, 2)


def utc_close_daily_returns(
    frame: pd.DataFrame,
    *,
    ts_col: str = "close_ms",
    price_col: str = "close",
    bar_pct_col: str | None = None,
    expected_bars_per_day: int | None = 24,
) -> tuple[pd.Series, dict[str, Any]]:
    """Group returns by UTC close day (ts_ms - 1 ms) and flag any final partial UTC day."""
    if ts_col not in frame.columns:
        raise ValueError(f"missing timestamp column {ts_col!r}")
    if frame.empty:
        return pd.Series(dtype="float64"), {
            "boundary": "close_ms_minus_1_utc",
            "final_date": None,
            "final_day_partial": False,
            "final_day_last_close_ms": None,
            "final_day_bars": 0,
            "expected_bars_per_day": expected_bars_per_day,
        }
    ts_ser = frame[ts_col]
    if (
        not pd.api.types.is_integer_dtype(ts_ser)
        or pd.api.types.is_bool_dtype(ts_ser)
        or ts_ser.isna().any()
    ):
        raise ValueError(f"{ts_col} must have integer epoch-ms dtype without nulls")
    ts = ts_ser.to_numpy(dtype="int64")
    if not np.all(ts >= MIN_EPOCH_MS):
        raise ValueError(
            f"{ts_col} must be UTC epoch milliseconds (>= {MIN_EPOCH_MS}), got min={int(np.min(ts))}"
        )
    if len(np.unique(ts)) != len(ts):
        raise ValueError(f"duplicate timestamps in {ts_col!r}")
    days = pd.to_datetime(ts - 1, unit="ms", utc=True).floor("D")
    if bar_pct_col is not None:
        if bar_pct_col not in frame.columns:
            raise ValueError(f"missing return column {bar_pct_col!r}")
        pct_vals = frame[bar_pct_col].to_numpy(dtype="float64")
        if not np.isfinite(pct_vals).all():
            raise ValueError(f"non-finite values in {bar_pct_col!r}")
        daily = pd.Series(pct_vals, index=frame.index).groupby(days).sum(min_count=1).sort_index()
    else:
        if price_col not in frame.columns:
            raise ValueError(f"missing price column {price_col!r}")
        px_vals = frame[price_col].to_numpy(dtype="float64")
        if not (np.isfinite(px_vals).all() and (px_vals > 0.0).all()):
            raise ValueError(f"non-finite or non-positive values in {price_col!r}")
        ordered = frame.assign(_day=days).sort_values(ts_col)
        daily_close = ordered.groupby("_day")[price_col].last().astype("float64").sort_index()
        daily = daily_close.pct_change().dropna()

    day_counts = pd.Series(1, index=days).groupby(days).sum().sort_index()
    last_day = day_counts.index[-1]
    last_day_bars = int(day_counts.iloc[-1])
    last_close_ms = int(np.max(ts))
    partial_by_end = (last_close_ms % DAY_MS) != 0
    partial_by_count = expected_bars_per_day is not None and last_day_bars < expected_bars_per_day
    meta = {
        "boundary": "close_ms_minus_1_utc",
        "final_date": last_day.strftime("%Y-%m-%d"),
        "final_day_partial": bool(partial_by_end or partial_by_count),
        "final_day_last_close_ms": last_close_ms,
        "final_day_bars": last_day_bars,
        "expected_bars_per_day": expected_bars_per_day,
    }
    return daily, meta


def align_btc_and_portfolio_daily(
    btc_bars: pd.DataFrame,
    portfolio_mtm: pd.DataFrame,
    *,
    btc_ts_col: str = "decision_ms",
    btc_price_col: str = "close",
    portfolio_ts_col: str = "close_ms",
    portfolio_ret_col: str = "bar_pct",
    expected_bars_per_day: int | None = 24,
) -> tuple[pd.Series, pd.Series, dict[str, Any]]:
    """Align BTC and portfolio daily returns onto the exact same close_ms - 1 UTC day boundary."""
    btc_daily, btc_meta = utc_close_daily_returns(
        btc_bars,
        ts_col=btc_ts_col,
        price_col=btc_price_col,
        expected_bars_per_day=expected_bars_per_day,
    )
    port_daily, port_meta = utc_close_daily_returns(
        portfolio_mtm,
        ts_col=portfolio_ts_col,
        bar_pct_col=portfolio_ret_col,
        expected_bars_per_day=expected_bars_per_day,
    )
    common = btc_daily.index.intersection(port_daily.index)
    return (
        btc_daily.loc[common],
        port_daily.loc[common],
        {
            "boundary": "close_ms_minus_1_utc",
            "btc": btc_meta,
            "portfolio": port_meta,
            "n_common_days": len(common),
        },
    )
