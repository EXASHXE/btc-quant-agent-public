"""Shared strictly causal array and distinct-daily-session primitives for Studio SDK.

All operators are strictly causal (zero .bfill(), zero future lookahead) and preserve
exact bit-for-bit numerical equivalence with the legacy definitions in batch1_abc.py,
swarm_r1.py, and swarm_r2.py.
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from ..data.exogenous import ACTIVE_DEV_END_MS, HOUR_MS, align_asof


def shift(x: np.ndarray, n: int) -> np.ndarray:
    """Shift 2D/ND float array forward by n rows (lagging values; fills leading rows with NaN)."""
    out = np.full_like(x, np.nan, dtype="float64")
    if n > 0:
        out[n:] = x[:-n]
    elif n == 0:
        out[:] = x
    return out


def rolling_std(x: np.ndarray, w: int, min_p: int | None = None) -> np.ndarray:
    """Causal rolling sample standard deviation along axis 0."""
    return pd.DataFrame(x).rolling(w, min_periods=min_p or w).std().to_numpy(dtype="float64")


def rolling_mean(x: np.ndarray, w: int, min_p: int | None = None) -> np.ndarray:
    """Causal rolling mean along axis 0."""
    return pd.DataFrame(x).rolling(w, min_periods=min_p or w).mean().to_numpy(dtype="float64")


def rolling_sum(x: np.ndarray, w: int, min_p: int | None = None) -> np.ndarray:
    """Causal rolling sum along axis 0."""
    return pd.DataFrame(x).rolling(w, min_periods=min_p or w).sum().to_numpy(dtype="float64")


def rolling_max(x: np.ndarray, w: int, min_p: int | None = None) -> np.ndarray:
    """Causal rolling maximum along axis 0."""
    return pd.DataFrame(x).rolling(w, min_periods=min_p or w).max().to_numpy(dtype="float64")


def rolling_min(x: np.ndarray, w: int, min_p: int | None = None) -> np.ndarray:
    """Causal rolling minimum along axis 0."""
    return pd.DataFrame(x).rolling(w, min_periods=min_p or w).min().to_numpy(dtype="float64")


def rolling_median(x: np.ndarray, w: int, min_p: int | None = None) -> np.ndarray:
    """Causal rolling median along axis 0."""
    return pd.DataFrame(x).rolling(w, min_periods=min_p or w).median().to_numpy(dtype="float64")


def mask_daily_gaps(
    out: np.ndarray, lag: int, available_ms: np.ndarray | None, max_gap_hours: float
) -> np.ndarray:
    """Mask entries whose lookback endpoints span a release gap exceeding max_gap_hours."""
    if available_ms is None:
        return out
    avail = np.asarray(available_ms, dtype=np.int64)
    if avail.shape != out.shape or np.any(np.diff(avail) <= 0):
        raise ValueError("available_ms must match values and strictly increase")
    if not math.isfinite(max_gap_hours) or max_gap_hours <= 0:
        raise ValueError("max_gap_hours must be finite and positive")
    if 0 < lag < len(out):
        segment = np.cumsum(np.diff(avail, prepend=avail[0]) > max_gap_hours * HOUR_MS)
        out[lag:][segment[lag:] != segment[:-lag]] = np.nan
    return out


def distinct_daily_sma(
    values: np.ndarray,
    window: int,
    *,
    available_ms: np.ndarray | None = None,
    max_gap_hours: float = 120.0,
) -> np.ndarray:
    """Strict-min_periods SMA on distinct published daily closes BEFORE align_asof."""
    v = np.asarray(values, dtype="float64")
    w = int(window)
    if w <= 0:
        raise ValueError("SMA window must be positive")
    out = np.full(len(v), np.nan, dtype="float64")
    for i in range(w - 1, len(v)):
        seg = v[i - w + 1 : i + 1]
        if np.all(np.isfinite(seg)):
            out[i] = float(np.mean(seg))
    return mask_daily_gaps(out, w - 1, available_ms, max_gap_hours)


def distinct_daily_return(
    values: np.ndarray,
    lookback: int,
    *,
    available_ms: np.ndarray | None = None,
    max_gap_hours: float = 120.0,
) -> np.ndarray:
    """L-distinct-session return with dual-endpoint finite and positive checks."""
    v = np.asarray(values, dtype="float64")
    lag = int(lookback)
    if lag <= 0:
        raise ValueError("Return lookback must be positive")
    out = np.full(len(v), np.nan, dtype="float64")
    for i in range(lag, len(v)):
        a = v[i - lag]
        b = v[i]
        if np.isfinite(a) and np.isfinite(b) and a > 0.0:
            out[i] = float(b / a - 1.0)
    return mask_daily_gaps(out, lag, available_ms, max_gap_hours)


def distinct_daily_sum(
    values: np.ndarray,
    window: int,
    *,
    available_ms: np.ndarray | None = None,
    max_gap_hours: float = 120.0,
) -> np.ndarray:
    """Strict-min_periods rolling sum on distinct published daily rows."""
    v = np.asarray(values, dtype="float64")
    w = int(window)
    if w <= 0:
        raise ValueError("Sum window must be positive")
    out = np.full(len(v), np.nan, dtype="float64")
    for i in range(w - 1, len(v)):
        seg = v[i - w + 1 : i + 1]
        if np.all(np.isfinite(seg)):
            out[i] = float(np.sum(seg))
    return mask_daily_gaps(out, w - 1, available_ms, max_gap_hours)


def distinct_daily_diff(
    values: np.ndarray,
    lookback: int,
    *,
    available_ms: np.ndarray | None = None,
    max_gap_hours: float = 120.0,
) -> np.ndarray:
    """L-distinct-session difference with dual-endpoint finite checks and gap guard."""
    v = np.asarray(values, dtype="float64")
    lag = int(lookback)
    if lag <= 0:
        raise ValueError("Diff lookback must be positive")
    out = np.full(len(v), np.nan, dtype="float64")
    for i in range(lag, len(v)):
        a = v[i - lag]
        b = v[i]
        if np.isfinite(a) and np.isfinite(b):
            out[i] = float(b - a)
    return mask_daily_gaps(out, lag, available_ms, max_gap_hours)


def apply_settlement_delay(avail_ms: np.ndarray, delay_hours: float) -> np.ndarray:
    """Shift exogenous availability timestamps forward by a finite non-negative delay."""
    d_h = float(delay_hours)
    if not math.isfinite(d_h) or d_h < 0.0:
        raise ValueError("s2_settlement_delay_hours must be finite and non-negative")
    return np.asarray(avail_ms, dtype=np.int64) + round(d_h * HOUR_MS)


def align_delayed_s2(
    decision_ms: np.ndarray,
    eff_avail: np.ndarray,
    values: np.ndarray,
    *,
    max_staleness_hours: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Causal align_asof dropping any delayed observations released on/after ACTIVE_DEV_END_MS."""
    keep = eff_avail < ACTIVE_DEV_END_MS
    if not np.any(keep):
        n = len(decision_ms)
        return (
            np.full(n, np.nan, dtype="float64"),
            np.full(n, np.nan, dtype="float64"),
            np.zeros(n, dtype=bool),
        )
    return align_asof(
        decision_ms,
        eff_avail[keep],
        values[keep],
        max_staleness_hours=max_staleness_hours,
    )


__all__ = [
    "align_delayed_s2",
    "apply_settlement_delay",
    "distinct_daily_diff",
    "distinct_daily_return",
    "distinct_daily_sma",
    "distinct_daily_sum",
    "mask_daily_gaps",
    "rolling_max",
    "rolling_mean",
    "rolling_median",
    "rolling_min",
    "rolling_std",
    "rolling_sum",
    "shift",
]
