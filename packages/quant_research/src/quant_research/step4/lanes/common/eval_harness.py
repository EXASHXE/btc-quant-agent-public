"""Step 4 shared causal L2 evaluation harness.

Conventions:
- All returns (`net_pct`, `gross_pct`, `cost_pct`, `funding_pct`, `max_dd_pct`) are expressed
  as decimal fractions of fixed 1.0x unlevered notional (e.g., 0.01 == 100 bp == 1%), with zero
  compounding. Under this convention, `breakeven_bp_per_side = gross_pct / (2 * trades) * 1e4`
  (or divided by `2 * leg_weight` for 2-leg pairs).
- Vol-normalized `1R` divides each trade's return by its causal entry `unit_risk_pct`.
- Funding uses exact `mark_klines` joined causally (never `funding.mark_price`, which is 100%
  null) and preserves SOL's variable 2h/4h/8h settlement cadence.
  Sign: long (+1) pays positive funding; short (-1) receives positive funding.
- Execution: signal at `decision_ms` (bar k close) fills at bar k+1 open (`open_ms >= decision_ms`).
  Same-bar k0 Maker fills are forbidden.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from types import MappingProxyType
from typing import Any, Literal

import numpy as np
import pandas as pd

from ...dev_loader import (
    CANONICAL_SCHEMA_BINDINGS,
    DEV_CUTOFF_MS,
    DatasetSchemaBinding,
    HoldoutBoundaryError,
    SchemaBindingError,
    verify_dataframe_schema,
)

FIVE_MIN_MS: int = 300_000
HOUR_MS: int = 3_600_000
DAY_MS: int = 24 * HOUR_MS
WEEK_MS: int = 7 * DAY_MS
MAX_HOLD_MS: int = 504 * HOUR_MS  # 21 days
DEFAULT_COST_BP_PER_SIDE: float = 10.0
DISCOVERY_YEARS: tuple[int, ...] = (2022, 2023, 2024)

V2_BAR_FRAMES_MS: Mapping[str, int] = MappingProxyType(
    {
        "5m": 300_000,
        "15m": 900_000,
        "1h": 3_600_000,
        "4h": 14_400_000,
        "1d": 86_400_000,
    }
)
V2_FLOW_COLUMNS: tuple[str, ...] = (
    "volume",
    "quote_volume",
    "trade_count",
    "taker_buy_volume",
    "taker_buy_quote_volume",
    "taker_sell_volume",
    "taker_sell_quote_volume",
)
V2_MAX_FUNDING_MARK_AGE_MS: int = 300_000
V2_DEFAULT_JITTER_TOL_MS: int = 60_000
V2_BOUNDARY_SENSITIVITY_MS: tuple[int, ...] = (-100, 0, 100)
ASOF_MARK_PROXY_LABEL: str = "ASOF_MARK_PROXY"


@dataclass(frozen=True, slots=True)
class SimulationResult:
    """Output container for L2 single-asset and 2-leg RV simulations."""

    trades: pd.DataFrame
    metrics: dict[str, Any]
    equity_curve: pd.DataFrame


def assert_causal_alignment(
    feature_available_ms: pd.Series | np.ndarray | Sequence[int] | float,
    decision_ms: pd.Series | np.ndarray | Sequence[int] | float,
    *,
    label: str = "feature",
    allow_null_feature: bool = True,
) -> None:
    """Raise AssertionError if any matched row has feature.available_ms > decision_ms."""
    fav = np.asarray(feature_available_ms, dtype="float64")
    dec = np.asarray(decision_ms, dtype="float64")
    if fav.ndim == 0 and dec.ndim == 0:
        if np.isnan(fav):
            if allow_null_feature:
                return
            raise AssertionError(f"Causal alignment failed for {label}: available_ms is NaN")
        if fav > dec:
            raise AssertionError(
                f"Causal alignment violation for {label}: available_ms={int(fav)} > "
                f"decision_ms={int(dec)} (leak={int(fav - dec)} ms)"
            )
        return
    fav, dec = np.broadcast_arrays(fav, dec)
    if np.isnan(dec).any():
        raise AssertionError(f"Causal alignment failed for {label}: decision_ms contains NaN")
    if not allow_null_feature and np.isnan(fav).any():
        raise AssertionError(f"Causal alignment failed for {label}: available_ms contains NaN")
    valid = ~np.isnan(fav)
    violations = valid & (fav > dec)
    if violations.any():
        count = int(violations.sum())
        max_leak = int(np.max(fav[violations] - dec[violations]))
        raise AssertionError(
            f"Causal alignment violation for {label}: {count} rows have "
            f"available_ms > decision_ms (max_leak={max_leak} ms)"
        )


def causal_asof_join(
    decisions_df: pd.DataFrame,
    features_df: pd.DataFrame,
    *,
    decision_col: str = "decision_ms",
    feature_avail_col: str = "available_ms",
    feature_cols: Sequence[str] | None = None,
    tolerance_ms: int | None = None,
    feature_avail_out_col: str = "feature_available_ms",
    suffix: str = "_feat",
    label: str = "feature",
    allow_null_feature: bool = True,
) -> pd.DataFrame:
    """Backward as-of join enforcing feature.available_ms <= decision_ms."""
    if decision_col not in decisions_df.columns:
        raise ValueError(f"Missing decision column '{decision_col}'")
    if feature_avail_col not in features_df.columns:
        raise ValueError(f"Missing feature availability column '{feature_avail_col}'")

    left = decisions_df.copy()
    left["_orig_pos"] = np.arange(len(left), dtype="int64")
    left[decision_col] = pd.to_numeric(left[decision_col], errors="raise").astype("int64")
    left_sorted = left.sort_values(decision_col, kind="mergesort")

    if feature_cols is None:
        keep_cols = [c for c in features_df.columns if c != feature_avail_col]
    else:
        keep_cols = [c for c in feature_cols if c != feature_avail_col]

    right = features_df[[feature_avail_col, *keep_cols]].copy()
    right[feature_avail_col] = pd.to_numeric(right[feature_avail_col], errors="raise").astype(
        "int64"
    )
    right[feature_avail_out_col] = right[feature_avail_col]
    right = right.sort_values(feature_avail_col, kind="mergesort").drop_duplicates(
        subset=[feature_avail_col], keep="last"
    )

    merged = pd.merge_asof(
        left_sorted,
        right,
        left_on=decision_col,
        right_on=feature_avail_col,
        direction="backward",
        tolerance=tolerance_ms,
        suffixes=("", suffix),
    )
    if (
        feature_avail_col != feature_avail_out_col
        and feature_avail_col in merged.columns
        and feature_avail_col not in decisions_df.columns
    ):
        # Avoid shadowing caller's original available_ms if decisions_df already had it.
        merged = merged.drop(columns=[feature_avail_col])
    assert_causal_alignment(
        merged[feature_avail_out_col],
        merged[decision_col],
        label=label,
        allow_null_feature=allow_null_feature,
    )
    return (
        merged.sort_values("_orig_pos", kind="mergesort")
        .drop(columns=["_orig_pos"])
        .reset_index(drop=True)
    )


def build_funding_ledger(
    funding_df: pd.DataFrame,
    mark_klines_df: pd.DataFrame,
    *,
    funding_time_col: str = "funding_time_ms",
    funding_rate_col: str = "funding_rate",
    interval_col: str = "interval_hours",
    mark_time_col: str = "open_ms",
    mark_avail_col: str = "available_ms",
    mark_price_col: str = "close",
    max_mark_stale_ms: int = 600_000,
    strict_mark_match: bool = False,
) -> pd.DataFrame:
    """Build exact funding ledger by causally joining mark_klines (ignores funding.mark_price).

    Handles variable settlement cadence (e.g., SOL 2h/4h/8h) and +1ms funding_time_ms jitter.
    """
    cols_out = [
        "funding_time_ms",
        "funding_rate",
        "interval_hours",
        "mark_price",
        "mark_available_ms",
        "mark_age_ms",
        "mark_stale",
    ]
    if funding_df.empty:
        return pd.DataFrame(columns=cols_out)

    f = funding_df.copy()
    if funding_time_col not in f.columns or funding_rate_col not in f.columns:
        raise ValueError(
            f"funding_df requires '{funding_time_col}' and '{funding_rate_col}'"
        )
    f["funding_time_ms"] = pd.to_numeric(f[funding_time_col], errors="raise").astype("int64")
    f["funding_rate"] = pd.to_numeric(f[funding_rate_col], errors="raise").astype("float64")
    f = (
        f.sort_values("funding_time_ms", kind="mergesort")
        .drop_duplicates(subset=["funding_time_ms"], keep="last")
        .reset_index(drop=True)
    )

    # Infer missing interval_hours from consecutive settlement timestamps (handles 2/4/8h shifts).
    inferred_h = f["funding_time_ms"].diff().div(HOUR_MS).round()
    if interval_col in f.columns:
        raw_iv = pd.to_numeric(f[interval_col], errors="coerce")
        f["interval_hours"] = raw_iv.where(raw_iv.notna() & (raw_iv > 0), inferred_h)
    else:
        f["interval_hours"] = inferred_h

    if mark_klines_df.empty:
        if strict_mark_match:
            raise ValueError("mark_klines_df is empty; cannot populate funding mark_price")
        f["mark_price"] = np.nan
        f["mark_available_ms"] = np.nan
        f["mark_age_ms"] = np.nan
        f["mark_stale"] = True
        return f[cols_out]

    m = mark_klines_df.copy()
    if mark_price_col not in m.columns:
        raise ValueError(f"mark_klines_df missing '{mark_price_col}'")
    if mark_avail_col in m.columns:
        m["mark_available_ms"] = pd.to_numeric(m[mark_avail_col], errors="raise").astype("int64")
    elif "close_ms" in m.columns:
        m["mark_available_ms"] = pd.to_numeric(m["close_ms"], errors="raise").astype("int64")
    elif mark_time_col in m.columns:
        m["mark_available_ms"] = pd.to_numeric(m[mark_time_col], errors="raise").astype("int64")
    else:
        raise ValueError(
            f"mark_klines_df requires '{mark_avail_col}', 'close_ms', or '{mark_time_col}'"
        )

    m["mark_price"] = pd.to_numeric(m[mark_price_col], errors="raise").astype("float64")
    m = (
        m[["mark_available_ms", "mark_price"]]
        .dropna(subset=["mark_price"])
        .sort_values("mark_available_ms", kind="mergesort")
        .drop_duplicates(subset=["mark_available_ms"], keep="last")
        .reset_index(drop=True)
    )

    joined = pd.merge_asof(
        f[["funding_time_ms", "funding_rate", "interval_hours"]],
        m,
        left_on="funding_time_ms",
        right_on="mark_available_ms",
        direction="backward",
    )
    assert_causal_alignment(
        joined["mark_available_ms"],
        joined["funding_time_ms"],
        label="funding_mark_kline",
        allow_null_feature=not strict_mark_match,
    )
    joined["mark_age_ms"] = joined["funding_time_ms"] - joined["mark_available_ms"]
    joined["mark_stale"] = joined["mark_available_ms"].isna() | (
        joined["mark_age_ms"] > max_mark_stale_ms
    )
    if strict_mark_match and joined["mark_stale"].any():
        bad = int(joined["mark_stale"].sum())
        raise ValueError(f"Funding ledger has {bad} stale/unmatched mark_price rows")
    return joined[cols_out].reset_index(drop=True)


class FundingLedger:
    """Pre-indexed funding ledger for O(log N) per-trade cashflow calculation."""

    def __init__(self, ledger_df: pd.DataFrame) -> None:
        if ledger_df.empty:
            self.times = np.empty(0, dtype="int64")
            self.rates = np.empty(0, dtype="float64")
            self.marks = np.empty(0, dtype="float64")
            self.df = ledger_df.copy()
            return
        ordered = ledger_df.sort_values("funding_time_ms", kind="mergesort").reset_index(drop=True)
        self.df = ordered
        self.times = ordered["funding_time_ms"].to_numpy(dtype="int64")
        self.rates = ordered["funding_rate"].to_numpy(dtype="float64")
        if "mark_price" in ordered.columns:
            self.marks = pd.to_numeric(ordered["mark_price"], errors="coerce").to_numpy(
                dtype="float64"
            )
        else:
            self.marks = np.full(len(ordered), np.nan, dtype="float64")

    @classmethod
    def from_frames(
        cls,
        funding_df: pd.DataFrame,
        mark_klines_df: pd.DataFrame,
        **kwargs: Any,
    ) -> FundingLedger:
        return cls(build_funding_ledger(funding_df, mark_klines_df, **kwargs))

    def cashflow(
        self,
        *,
        side: int,
        entry_ms: int,
        exit_ms: int,
        entry_price: float,
        adverse_funding_mult: float = 1.0,
    ) -> tuple[float, int, float]:
        """Compute settled funding cashflow over (entry_ms, exit_ms] per 1.0x entry notional.

        Sign convention:
        - side = +1 (long), funding_rate > 0  => negative cashflow (long pays)
        - side = -1 (short), funding_rate > 0 => positive cashflow (short receives)
        - adverse_funding_mult > 1.0 amplifies ONLY funding payments (cashflow < 0).

        Returns (funding_pct, n_settlements, sum_signed_rate).
        """
        if len(self.times) == 0 or exit_ms <= entry_ms or entry_price <= 0.0:
            return 0.0, 0, 0.0
        lo = int(np.searchsorted(self.times, int(entry_ms), side="right"))
        hi = int(np.searchsorted(self.times, int(exit_ms), side="right"))
        if lo >= hi:
            return 0.0, 0, 0.0
        rates = self.rates[lo:hi]
        marks = self.marks[lo:hi]
        # Constant-quantity contract (Q = N / entry_price): notional at settlement = Q * mark.
        mark_ratio = np.where(np.isfinite(marks) & (marks > 0.0), marks / float(entry_price), 1.0)
        cf = -float(side) * mark_ratio * rates
        if adverse_funding_mult != 1.0:
            cf = np.where(cf < 0.0, cf * float(adverse_funding_mult), cf)
        return float(np.sum(cf)), int(hi - lo), float(np.sum(-float(side) * rates))


def _prepare_bars(bars_df: pd.DataFrame) -> pd.DataFrame:
    required = {"open_ms", "open", "close"}
    missing = required - set(bars_df.columns)
    if missing:
        raise ValueError(f"bars_df missing required columns: {sorted(missing)}")
    b = bars_df.copy()
    b["open_ms"] = pd.to_numeric(b["open_ms"], errors="raise").astype("int64")
    b["open"] = pd.to_numeric(b["open"], errors="raise").astype("float64")
    b["close"] = pd.to_numeric(b["close"], errors="raise").astype("float64")
    if "close_ms" in b.columns:
        b["close_ms"] = pd.to_numeric(b["close_ms"], errors="raise").astype("int64")
    elif "available_ms" in b.columns:
        b["close_ms"] = pd.to_numeric(b["available_ms"], errors="raise").astype("int64")
    else:
        step = int(b["open_ms"].diff().median()) if len(b) > 1 else HOUR_MS
        b["close_ms"] = b["open_ms"] + step
    return (
        b.sort_values("open_ms", kind="mergesort")
        .drop_duplicates(subset=["open_ms"], keep="last")
        .reset_index(drop=True)
    )


def _compute_causal_daily_vol(
    close: np.ndarray,
    open_ms: np.ndarray,
    *,
    lookback_bars: int,
    vol_floor_pct: float,
) -> np.ndarray:
    """Trailing daily volatility indexed so entry bar i uses ONLY bars <= i-1 (causal)."""
    n = len(close)
    out = np.full(n, float(vol_floor_pct), dtype="float64")
    if n < 3:
        return out
    dt_med = float(np.median(np.diff(open_ms)))
    bars_per_day = max(1.0, DAY_MS / max(dt_med, 1.0))
    log_ret = pd.Series(np.log(np.maximum(close, 1e-12))).diff()
    # Shift by 1 so bar i's unit risk only depends on closes <= i-1 (strictly prior to bar i open).
    roll_std = log_ret.rolling(max(2, lookback_bars), min_periods=max(2, min(12, lookback_bars))).std()
    daily_vol = (roll_std.shift(1) * np.sqrt(bars_per_day)).to_numpy(dtype="float64")
    finite = np.isfinite(daily_vol)
    out[finite] = np.maximum(daily_vol[finite], float(vol_floor_pct))
    return out


def _prepare_signals(
    signals_df: pd.DataFrame,
    open_ms: np.ndarray,
    *,
    decision_col: str,
    signal_col: str,
    delay_bars: int,
    invert_signals: bool,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    if decision_col not in signals_df.columns or signal_col not in signals_df.columns:
        raise ValueError(f"signals_df requires '{decision_col}' and '{signal_col}'")
    if signals_df.empty:
        return (
            np.empty(0, dtype="int64"),
            np.empty(0, dtype="int64"),
            np.empty(0, dtype="int64"),
        )
    s = signals_df[[decision_col, signal_col]].copy()
    s[decision_col] = pd.to_numeric(s[decision_col], errors="raise").astype("int64")
    raw_sig = pd.to_numeric(s[signal_col], errors="coerce").fillna(0.0).to_numpy(dtype="float64")
    sig = np.sign(raw_sig).astype("int64")
    if invert_signals:
        sig = -sig
    s["sig"] = sig
    s = (
        s.sort_values(decision_col, kind="mergesort")
        .drop_duplicates(subset=[decision_col], keep="last")
        .reset_index(drop=True)
    )
    dec = s[decision_col].to_numpy(dtype="int64")
    sig = s["sig"].to_numpy(dtype="int64")
    # k+1 fill: first bar open with open_ms >= decision_ms (+ optional falsification delay_bars).
    fill_idx = np.searchsorted(open_ms, dec, side="left") + int(delay_bars)
    valid = (fill_idx >= 0) & (fill_idx < len(open_ms))
    dec = dec[valid]
    sig = sig[valid]
    fill_idx = fill_idx[valid]
    # Enforce hard invariant: fill open_ms >= decision_ms.
    if len(fill_idx) > 0:
        assert np.all(open_ms[fill_idx] >= dec), "Fill open_ms violated causality (< decision_ms)"
    return dec, sig, fill_idx


def _empty_metrics(leg_weight_total: float = 1.0) -> dict[str, Any]:
    return {
        "trades": 0,
        "net_pct": 0.0,
        "gross_pct": 0.0,
        "gross_price_pct": 0.0,
        "funding_pct": 0.0,
        "cost_pct": 0.0,
        "net_R": 0.0,
        "gross_R": 0.0,
        "mean_R": 0.0,
        "win_rate": 0.0,
        "payoff_ratio": None,
        "R_over_DD": None,
        "max_dd_pct": 0.0,
        "max_dd_R": 0.0,
        "breakeven_bp_per_side": None,
        "LBTO": {"net_pct": 0.0, "net_R": 0.0},
        "LBWO": {"net_pct": 0.0, "net_R": 0.0},
        "by_year": {
            str(y): {"trades": 0, "net_pct": 0.0, "net_R": 0.0, "win_rate": 0.0}
            for y in DISCOVERY_YEARS
        },
        "long_vs_short": {
            "long": {"trades": 0, "net_pct": 0.0, "net_R": 0.0, "win_rate": 0.0},
            "short": {"trades": 0, "net_pct": 0.0, "net_R": 0.0, "win_rate": 0.0},
        },
        "median_hold_h": 0.0,
        "max_hold_h": 0.0,
        "time_in_mkt_pct": 0.0,
        "gross_notional_mult": float(leg_weight_total),
    }


def _max_drawdown(pnl_series: np.ndarray) -> float:
    if len(pnl_series) == 0:
        return 0.0
    eq = np.concatenate(([0.0], np.cumsum(pnl_series)))
    peak = np.maximum.accumulate(eq)
    dd = peak - eq
    return float(np.max(dd))


def compute_trade_metrics(
    trades_df: pd.DataFrame,
    *,
    total_span_ms: int | None = None,
    leg_weight_total: float = 1.0,
) -> dict[str, Any]:
    """Compute 1x fixed-notional % and vol-normalized 1R metrics (zero compounding)."""
    if trades_df.empty:
        return _empty_metrics(leg_weight_total=leg_weight_total)

    t = trades_df.sort_values("exit_ms", kind="mergesort").reset_index(drop=True)
    n = len(t)
    net_pct = t["net_pct"].to_numpy(dtype="float64")
    gross_pct = t["gross_pct"].to_numpy(dtype="float64")
    gross_price_pct = t["gross_price_pct"].to_numpy(dtype="float64")
    funding_pct = t["funding_pct"].to_numpy(dtype="float64")
    cost_pct = t["cost_pct"].to_numpy(dtype="float64")
    net_r = t["net_R"].to_numpy(dtype="float64")
    gross_r = t["gross_R"].to_numpy(dtype="float64")
    hold_h = t["hold_h"].to_numpy(dtype="float64")

    total_net_pct = float(np.sum(net_pct))
    total_gross_pct = float(np.sum(gross_pct))
    total_net_r = float(np.sum(net_r))
    mean_r = float(np.mean(net_r))
    wins = net_pct > 0.0
    win_rate = float(np.mean(wins))

    win_r = net_r[net_r > 0.0]
    loss_r = net_r[net_r < 0.0]
    payoff_ratio = (
        float(np.mean(win_r) / abs(np.mean(loss_r)))
        if len(win_r) > 0 and len(loss_r) > 0
        else None
    )

    max_dd_pct = _max_drawdown(net_pct)
    max_dd_r = _max_drawdown(net_r)
    r_over_dd = float(total_net_r / max_dd_r) if max_dd_r > 0.0 else None

    # Exact formula: gross_pct / (2 * trades) * 1e4 (scaled by leg_weight_total for 2-leg pairs).
    be_bp = float((total_gross_pct / (2.0 * n * leg_weight_total)) * 10_000.0)

    lbto_pct = float(total_net_pct - np.max(net_pct))
    lbto_r = float(total_net_r - np.max(net_r))

    exit_dt = pd.to_datetime(t["exit_ms"].to_numpy(dtype="int64"), unit="ms", utc=True)
    week_key = (t["exit_ms"].to_numpy(dtype="int64") // WEEK_MS).astype("int64")
    wk_df = pd.DataFrame({"week": week_key, "net_pct": net_pct, "net_R": net_r})
    wk_sum = wk_df.groupby("week", sort=False)[["net_pct", "net_R"]].sum()
    lbwo_pct = float(total_net_pct - wk_sum["net_pct"].max())
    lbwo_r = float(total_net_r - wk_sum["net_R"].max())

    years_arr = exit_dt.year.to_numpy(dtype="int64")
    all_years = sorted(set(DISCOVERY_YEARS) | set(years_arr.tolist()))
    by_year: dict[str, dict[str, Any]] = {}
    for yr in all_years:
        mask = years_arr == yr
        cnt = int(mask.sum())
        by_year[str(yr)] = {
            "trades": cnt,
            "net_pct": float(np.sum(net_pct[mask])) if cnt else 0.0,
            "net_R": float(np.sum(net_r[mask])) if cnt else 0.0,
            "win_rate": float(np.mean(net_pct[mask] > 0.0)) if cnt else 0.0,
        }

    sides = t["side"].to_numpy(dtype="int64")
    long_vs_short: dict[str, dict[str, Any]] = {}
    for label, s_val in (("long", 1), ("short", -1)):
        mask = sides == s_val
        cnt = int(mask.sum())
        long_vs_short[label] = {
            "trades": cnt,
            "net_pct": float(np.sum(net_pct[mask])) if cnt else 0.0,
            "net_R": float(np.sum(net_r[mask])) if cnt else 0.0,
            "win_rate": float(np.mean(net_pct[mask] > 0.0)) if cnt else 0.0,
        }

    if total_span_ms is None or total_span_ms <= 0:
        span_ms = int(t["exit_ms"].max() - t["entry_ms"].min())
    else:
        span_ms = int(total_span_ms)
    held_ms = float((t["exit_ms"] - t["entry_ms"]).sum())
    time_in_mkt = float(min(1.0, held_ms / span_ms)) if span_ms > 0 else 0.0

    return {
        "trades": int(n),
        "net_pct": total_net_pct,
        "gross_pct": total_gross_pct,
        "gross_price_pct": float(np.sum(gross_price_pct)),
        "funding_pct": float(np.sum(funding_pct)),
        "cost_pct": float(np.sum(cost_pct)),
        "net_R": total_net_r,
        "gross_R": float(np.sum(gross_r)),
        "mean_R": mean_r,
        "win_rate": win_rate,
        "payoff_ratio": payoff_ratio,
        "R_over_DD": r_over_dd,
        "max_dd_pct": max_dd_pct,
        "max_dd_R": max_dd_r,
        "breakeven_bp_per_side": be_bp,
        "LBTO": {"net_pct": lbto_pct, "net_R": lbto_r},
        "LBWO": {"net_pct": lbwo_pct, "net_R": lbwo_r},
        "by_year": by_year,
        "long_vs_short": long_vs_short,
        "median_hold_h": float(np.median(hold_h)),
        "max_hold_h": float(np.max(hold_h)),
        "time_in_mkt_pct": time_in_mkt,
        "gross_notional_mult": float(leg_weight_total),
    }


def _build_equity_curve(trades_df: pd.DataFrame) -> pd.DataFrame:
    if trades_df.empty:
        return pd.DataFrame(
            columns=["exit_ms", "cum_net_pct", "cum_net_R", "dd_pct", "dd_R"]
        )
    t = trades_df.sort_values("exit_ms", kind="mergesort").reset_index(drop=True)
    cum_pct = t["net_pct"].cumsum()
    cum_r = t["net_R"].cumsum()
    peak_pct = np.maximum(0.0, cum_pct.cummax())
    peak_r = np.maximum(0.0, cum_r.cummax())
    return pd.DataFrame(
        {
            "exit_ms": t["exit_ms"].astype("int64"),
            "cum_net_pct": cum_pct,
            "cum_net_R": cum_r,
            "dd_pct": peak_pct - cum_pct,
            "dd_R": peak_r - cum_r,
        }
    )


def _find_cap_exit(
    open_ms: np.ndarray,
    close_ms: np.ndarray,
    entry_idx: int,
    *,
    max_hold_ms: int,
    hold_bars: int | None,
) -> tuple[int, int, str]:
    """Return (exit_bar_idx, exit_ms, exit_kind) where exit_kind is 'open' or 'close'."""
    n = len(open_ms)
    cap_ms = int(open_ms[entry_idx]) + int(max_hold_ms)
    # Find last bar open strictly <= cap_ms (hard cap: exit_ms - entry_ms <= max_hold_ms).
    idx_after = int(np.searchsorted(open_ms, cap_ms, side="right")) - 1
    cap_idx = max(entry_idx, min(idx_after, n - 1))
    use_close = False
    if hold_bars is not None:
        hb_idx = entry_idx + int(hold_bars)
        if hb_idx <= cap_idx:
            cap_idx = min(hb_idx, n - 1)
    if cap_idx == n - 1 and int(open_ms[cap_idx]) < cap_ms and int(close_ms[cap_idx]) <= cap_ms:
        use_close = True
    if use_close:
        return cap_idx, int(close_ms[cap_idx]), "close"
    return cap_idx, int(open_ms[cap_idx]), "open"


def simulate_l2_trades(
    bars_df: pd.DataFrame,
    signals_df: pd.DataFrame,
    *,
    funding_ledger: FundingLedger | pd.DataFrame | None = None,
    cost_bp_per_side: float = DEFAULT_COST_BP_PER_SIDE,
    max_hold_ms: int = MAX_HOLD_MS,
    vol_col: str | None = None,
    vol_lookback_bars: int = 168,
    vol_floor_pct: float = 0.002,
    adverse_funding_mult: float = 1.0,
    delay_bars: int = 0,
    invert_signals: bool = False,
    decision_col: str = "decision_ms",
    signal_col: str = "signal",
    exit_on_flat: bool = True,
    exit_on_flip: bool = True,
    hold_bars: int | None = None,
) -> SimulationResult:
    """Single-asset fixed-unit-risk L2 trade simulator (zero compounding, k+1 open fill)."""
    if max_hold_ms > MAX_HOLD_MS:
        raise ValueError(f"max_hold_ms={max_hold_ms} exceeds hard 21d cap ({MAX_HOLD_MS})")
    if delay_bars < 0:
        raise ValueError("delay_bars must be >= 0")

    bars = _prepare_bars(bars_df)
    if bars.empty or signals_df.empty:
        empty = pd.DataFrame()
        return SimulationResult(
            trades=empty,
            metrics=_empty_metrics(leg_weight_total=1.0),
            equity_curve=_build_equity_curve(empty),
        )

    open_ms = bars["open_ms"].to_numpy(dtype="int64")
    close_ms = bars["close_ms"].to_numpy(dtype="int64")
    opens = bars["open"].to_numpy(dtype="float64")
    closes = bars["close"].to_numpy(dtype="float64")
    total_span_ms = int(close_ms[-1] - open_ms[0])

    if vol_col is not None:
        if vol_col not in bars.columns:
            raise ValueError(f"vol_col='{vol_col}' not found in bars_df")
        raw_vol = pd.to_numeric(bars[vol_col], errors="coerce").to_numpy(dtype="float64")
        unit_risk = np.where(
            np.isfinite(raw_vol) & (raw_vol > 0.0),
            np.maximum(raw_vol, float(vol_floor_pct)),
            float(vol_floor_pct),
        )
    else:
        unit_risk = _compute_causal_daily_vol(
            closes, open_ms, lookback_bars=vol_lookback_bars, vol_floor_pct=vol_floor_pct
        )

    ledger: FundingLedger | None
    if funding_ledger is None:
        ledger = None
    elif isinstance(funding_ledger, FundingLedger):
        ledger = funding_ledger
    else:
        ledger = FundingLedger(funding_ledger)

    dec_arr, sig_arr, fill_arr = _prepare_signals(
        signals_df,
        open_ms,
        decision_col=decision_col,
        signal_col=signal_col,
        delay_bars=delay_bars,
        invert_signals=invert_signals,
    )

    cost_rt = 2.0 * (float(cost_bp_per_side) / 10_000.0)
    records: list[dict[str, Any]] = []

    pos_side = 0
    entry_idx = -1
    entry_dec_ms = -1
    cap_idx = -1
    cap_exit_ms = -1
    cap_kind = "open"

    def _record_trade(exit_bar_idx: int, exit_ms: int, exit_price: float, reason: str) -> None:
        entry_ms = int(open_ms[entry_idx])
        entry_price = float(opens[entry_idx])
        assert entry_ms >= entry_dec_ms, "Causal fill violated: entry_ms < decision_ms"
        assert exit_ms - entry_ms <= max_hold_ms, (
            f"Max hold violated: {(exit_ms - entry_ms) / HOUR_MS:.2f}h > {max_hold_ms / HOUR_MS:.2f}h"
        )
        price_pct = float(pos_side) * (exit_price - entry_price) / entry_price
        if ledger is not None:
            fund_pct, n_fund, fund_rate_sum = ledger.cashflow(
                side=pos_side,
                entry_ms=entry_ms,
                exit_ms=exit_ms,
                entry_price=entry_price,
                adverse_funding_mult=adverse_funding_mult,
            )
        else:
            fund_pct, n_fund, fund_rate_sum = 0.0, 0, 0.0
        gross_pct = price_pct + fund_pct
        net_pct = gross_pct - cost_rt
        risk = float(unit_risk[entry_idx])
        records.append(
            {
                "decision_ms": int(entry_dec_ms),
                "entry_ms": entry_ms,
                "exit_ms": int(exit_ms),
                "entry_idx": int(entry_idx),
                "exit_idx": int(exit_bar_idx),
                "side": int(pos_side),
                "entry_price": entry_price,
                "exit_price": float(exit_price),
                "hold_h": float((exit_ms - entry_ms) / HOUR_MS),
                "unit_risk_pct": risk,
                "gross_price_pct": price_pct,
                "funding_pct": fund_pct,
                "n_funding_settlements": int(n_fund),
                "signed_funding_rate_sum": fund_rate_sum,
                "gross_pct": gross_pct,
                "cost_pct": cost_rt,
                "net_pct": net_pct,
                "gross_R": gross_pct / risk,
                "net_R": net_pct / risk,
                "exit_reason": reason,
            }
        )

    for k in range(len(fill_arr)):
        sig = int(sig_arr[k])
        f_idx = int(fill_arr[k])
        dec = int(dec_arr[k])

        # First close active trade if its hold cap expired on or before this bar open.
        if pos_side != 0 and f_idx >= cap_idx:
            exit_px = float(closes[cap_idx]) if cap_kind == "close" else float(opens[cap_idx])
            _record_trade(cap_idx, cap_exit_ms, exit_px, "max_hold")
            pos_side = 0

        if pos_side == 0:
            if sig != 0:
                pos_side = sig
                entry_idx = f_idx
                entry_dec_ms = dec
                cap_idx, cap_exit_ms, cap_kind = _find_cap_exit(
                    open_ms, close_ms, entry_idx, max_hold_ms=max_hold_ms, hold_bars=hold_bars
                )
        else:
            if sig == 0 and exit_on_flat and f_idx > entry_idx:
                _record_trade(f_idx, int(open_ms[f_idx]), float(opens[f_idx]), "signal_flat")
                pos_side = 0
            elif sig == -pos_side and exit_on_flip and f_idx > entry_idx:
                _record_trade(f_idx, int(open_ms[f_idx]), float(opens[f_idx]), "signal_flip")
                pos_side = sig
                entry_idx = f_idx
                entry_dec_ms = dec
                cap_idx, cap_exit_ms, cap_kind = _find_cap_exit(
                    open_ms, close_ms, entry_idx, max_hold_ms=max_hold_ms, hold_bars=hold_bars
                )

    if pos_side != 0:
        exit_px = float(closes[cap_idx]) if cap_kind == "close" else float(opens[cap_idx])
        reason = "max_hold" if cap_idx < len(open_ms) - 1 else "end_of_data"
        _record_trade(cap_idx, cap_exit_ms, exit_px, reason)

    trades_df = pd.DataFrame(records)
    metrics = compute_trade_metrics(trades_df, total_span_ms=total_span_ms, leg_weight_total=1.0)
    return SimulationResult(
        trades=trades_df,
        metrics=metrics,
        equity_curve=_build_equity_curve(trades_df),
    )


def simulate_pair_rv_trades(
    bars_a_df: pd.DataFrame,
    bars_b_df: pd.DataFrame,
    signals_df: pd.DataFrame,
    *,
    funding_ledger_a: FundingLedger | pd.DataFrame | None = None,
    funding_ledger_b: FundingLedger | pd.DataFrame | None = None,
    leg_weight: float = 0.5,
    cost_bp_per_side: float = DEFAULT_COST_BP_PER_SIDE,
    max_hold_ms: int = MAX_HOLD_MS,
    vol_lookback_bars: int = 168,
    vol_floor_pct: float = 0.002,
    adverse_funding_mult: float = 1.0,
    delay_bars: int = 0,
    invert_signals: bool = False,
    decision_col: str = "decision_ms",
    signal_col: str = "signal",
    exit_on_flat: bool = True,
    exit_on_flip: bool = True,
    hold_bars: int | None = None,
) -> SimulationResult:
    """2-leg market-neutral RV simulator (signal=+1: long A, short B).

    Default `leg_weight=0.5` puts 0.5 notional on each leg (gross = 1.0x), paying 10 bp/side
    on BOTH legs and settling BOTH legs' exact mark_klines funding.
    """
    if max_hold_ms > MAX_HOLD_MS:
        raise ValueError(f"max_hold_ms={max_hold_ms} exceeds hard 21d cap ({MAX_HOLD_MS})")
    if leg_weight <= 0.0:
        raise ValueError("leg_weight must be > 0")
    if delay_bars < 0:
        raise ValueError("delay_bars must be >= 0")

    ba = _prepare_bars(bars_a_df)
    bb = _prepare_bars(bars_b_df)
    paired = ba[["open_ms", "close_ms", "open", "close"]].merge(
        bb[["open_ms", "open", "close"]], on="open_ms", suffixes=("_a", "_b")
    )
    leg_weight_total = 2.0 * float(leg_weight)
    if paired.empty or signals_df.empty:
        empty = pd.DataFrame()
        return SimulationResult(
            trades=empty,
            metrics=_empty_metrics(leg_weight_total=leg_weight_total),
            equity_curve=_build_equity_curve(empty),
        )

    paired = paired.sort_values("open_ms", kind="mergesort").reset_index(drop=True)
    open_ms = paired["open_ms"].to_numpy(dtype="int64")
    close_ms = paired["close_ms"].to_numpy(dtype="int64")
    open_a = paired["open_a"].to_numpy(dtype="float64")
    close_a = paired["close_a"].to_numpy(dtype="float64")
    open_b = paired["open_b"].to_numpy(dtype="float64")
    close_b = paired["close_b"].to_numpy(dtype="float64")
    total_span_ms = int(close_ms[-1] - open_ms[0])

    # Causal spread daily vol based on leg_weight * (log_ret_a - log_ret_b).
    ratio = np.maximum(close_a, 1e-12) / np.maximum(close_b, 1e-12)
    unit_risk = _compute_causal_daily_vol(
        ratio, open_ms, lookback_bars=vol_lookback_bars, vol_floor_pct=vol_floor_pct / float(leg_weight)
    ) * float(leg_weight)
    unit_risk = np.maximum(unit_risk, float(vol_floor_pct))

    def _to_ledger(obj: FundingLedger | pd.DataFrame | None) -> FundingLedger | None:
        if obj is None:
            return None
        return obj if isinstance(obj, FundingLedger) else FundingLedger(obj)

    la = _to_ledger(funding_ledger_a)
    lb = _to_ledger(funding_ledger_b)

    dec_arr, sig_arr, fill_arr = _prepare_signals(
        signals_df,
        open_ms,
        decision_col=decision_col,
        signal_col=signal_col,
        delay_bars=delay_bars,
        invert_signals=invert_signals,
    )

    cost_per_leg = float(leg_weight) * 2.0 * (float(cost_bp_per_side) / 10_000.0)
    cost_total = 2.0 * cost_per_leg
    records: list[dict[str, Any]] = []

    pos_side = 0
    entry_idx = -1
    entry_dec_ms = -1
    cap_idx = -1
    cap_exit_ms = -1
    cap_kind = "open"

    def _record_pair(
        exit_bar_idx: int, exit_ms: int, exit_px_a: float, exit_px_b: float, reason: str
    ) -> None:
        entry_ms = int(open_ms[entry_idx])
        ea, eb = float(open_a[entry_idx]), float(open_b[entry_idx])
        assert entry_ms >= entry_dec_ms, "Causal pair fill violated: entry_ms < decision_ms"
        assert exit_ms - entry_ms <= max_hold_ms, (
            f"Pair max hold violated: {(exit_ms - entry_ms) / HOUR_MS:.2f}h"
        )
        # side=+1 => +leg_weight A, -leg_weight B.
        pa = float(leg_weight) * float(pos_side) * (exit_px_a - ea) / ea
        pb = float(leg_weight) * float(-pos_side) * (exit_px_b - eb) / eb
        if la is not None:
            fa_raw, na, _ = la.cashflow(
                side=pos_side,
                entry_ms=entry_ms,
                exit_ms=exit_ms,
                entry_price=ea,
                adverse_funding_mult=adverse_funding_mult,
            )
        else:
            fa_raw, na = 0.0, 0
        if lb is not None:
            fb_raw, nb, _ = lb.cashflow(
                side=-pos_side,
                entry_ms=entry_ms,
                exit_ms=exit_ms,
                entry_price=eb,
                adverse_funding_mult=adverse_funding_mult,
            )
        else:
            fb_raw, nb = 0.0, 0
        fa = float(leg_weight) * fa_raw
        fb = float(leg_weight) * fb_raw
        price_pct = pa + pb
        fund_pct = fa + fb
        gross_pct = price_pct + fund_pct
        net_pct = gross_pct - cost_total
        risk = float(unit_risk[entry_idx])
        records.append(
            {
                "decision_ms": int(entry_dec_ms),
                "entry_ms": entry_ms,
                "exit_ms": int(exit_ms),
                "entry_idx": int(entry_idx),
                "exit_idx": int(exit_bar_idx),
                "side": int(pos_side),
                "entry_price_a": ea,
                "exit_price_a": float(exit_px_a),
                "entry_price_b": eb,
                "exit_price_b": float(exit_px_b),
                "leg_weight": float(leg_weight),
                "hold_h": float((exit_ms - entry_ms) / HOUR_MS),
                "unit_risk_pct": risk,
                "leg_a_price_pct": pa,
                "leg_b_price_pct": pb,
                "leg_a_funding_pct": fa,
                "leg_b_funding_pct": fb,
                "leg_a_cost_pct": cost_per_leg,
                "leg_b_cost_pct": cost_per_leg,
                "n_funding_settlements_a": int(na),
                "n_funding_settlements_b": int(nb),
                "gross_price_pct": price_pct,
                "funding_pct": fund_pct,
                "gross_pct": gross_pct,
                "cost_pct": cost_total,
                "net_pct": net_pct,
                "gross_R": gross_pct / risk,
                "net_R": net_pct / risk,
                "exit_reason": reason,
            }
        )

    for k in range(len(fill_arr)):
        sig = int(sig_arr[k])
        f_idx = int(fill_arr[k])
        dec = int(dec_arr[k])

        if pos_side != 0 and f_idx >= cap_idx:
            ea_x = float(close_a[cap_idx]) if cap_kind == "close" else float(open_a[cap_idx])
            eb_x = float(close_b[cap_idx]) if cap_kind == "close" else float(open_b[cap_idx])
            _record_pair(cap_idx, cap_exit_ms, ea_x, eb_x, "max_hold")
            pos_side = 0

        if pos_side == 0:
            if sig != 0:
                pos_side = sig
                entry_idx = f_idx
                entry_dec_ms = dec
                cap_idx, cap_exit_ms, cap_kind = _find_cap_exit(
                    open_ms, close_ms, entry_idx, max_hold_ms=max_hold_ms, hold_bars=hold_bars
                )
        else:
            if sig == 0 and exit_on_flat and f_idx > entry_idx:
                _record_pair(
                    f_idx, int(open_ms[f_idx]), float(open_a[f_idx]), float(open_b[f_idx]), "signal_flat"
                )
                pos_side = 0
            elif sig == -pos_side and exit_on_flip and f_idx > entry_idx:
                _record_pair(
                    f_idx, int(open_ms[f_idx]), float(open_a[f_idx]), float(open_b[f_idx]), "signal_flip"
                )
                pos_side = sig
                entry_idx = f_idx
                entry_dec_ms = dec
                cap_idx, cap_exit_ms, cap_kind = _find_cap_exit(
                    open_ms, close_ms, entry_idx, max_hold_ms=max_hold_ms, hold_bars=hold_bars
                )

    if pos_side != 0:
        ea_x = float(close_a[cap_idx]) if cap_kind == "close" else float(open_a[cap_idx])
        eb_x = float(close_b[cap_idx]) if cap_kind == "close" else float(open_b[cap_idx])
        reason = "max_hold" if cap_idx < len(open_ms) - 1 else "end_of_data"
        _record_pair(cap_idx, cap_exit_ms, ea_x, eb_x, reason)

    trades_df = pd.DataFrame(records)
    metrics = compute_trade_metrics(
        trades_df, total_span_ms=total_span_ms, leg_weight_total=leg_weight_total
    )
    return SimulationResult(
        trades=trades_df,
        metrics=metrics,
        equity_curve=_build_equity_curve(trades_df),
    )


def run_delay_sweep(
    bars_df: pd.DataFrame,
    signals_df: pd.DataFrame,
    *,
    delays: Sequence[int] = (0, 1, 3, 12),
    **sim_kwargs: Any,
) -> dict[int, dict[str, Any]]:
    """Run signal-delay falsification sweep (default +0/+1/+3/+12 bars)."""
    return {
        int(d): simulate_l2_trades(bars_df, signals_df, delay_bars=int(d), **sim_kwargs).metrics
        for d in delays
    }


def run_inversion_probe(
    bars_df: pd.DataFrame,
    signals_df: pd.DataFrame,
    **sim_kwargs: Any,
) -> dict[str, Any]:
    """Run inverted-signal falsification probe."""
    return simulate_l2_trades(bars_df, signals_df, invert_signals=True, **sim_kwargs).metrics


def circular_block_permutation_pvalue(
    bar_returns: Sequence[float] | np.ndarray,
    bar_positions: Sequence[float] | np.ndarray,
    *,
    n_perm: int = 500,
    block_size: int = 24,
    mode: str = "circular",
    cost_bp_per_side: float = DEFAULT_COST_BP_PER_SIDE,
    seed: int = 42,
) -> dict[str, Any]:
    """Vectorized circular-shift or block-permutation p-value for a bar-level position series.

    `bar_positions[t]` is the position held during bar t earning `bar_returns[t]`.
    """
    rets = np.asarray(bar_returns, dtype="float64")
    pos = np.asarray(bar_positions, dtype="float64")
    if rets.shape != pos.shape:
        raise ValueError("bar_returns and bar_positions must have the same shape")
    n = len(rets)
    if n < 2:
        return {
            "observed_net_pct": 0.0,
            "p_value": 1.0,
            "z_score": 0.0,
            "null_mean": 0.0,
            "null_std": 0.0,
            "null_p50": 0.0,
            "null_p95": 0.0,
            "null_p99": 0.0,
            "n_perm": 0,
            "mode": mode,
            "block_size": int(block_size),
        }

    cost_rate = float(cost_bp_per_side) / 10_000.0

    def _net_total(p: np.ndarray) -> float:
        gross = float(np.dot(p, rets))
        turnover = float(np.abs(p[0]) + np.sum(np.abs(np.diff(p))))
        return gross - turnover * cost_rate

    obs = _net_total(pos)
    rng = np.random.default_rng(seed)
    null = np.empty(n_perm, dtype="float64")
    blk = max(1, min(int(block_size), n // 2))

    if mode == "circular":
        lo_shift = blk
        hi_shift = max(lo_shift + 1, n - blk)
        for i in range(n_perm):
            shift = int(rng.integers(lo_shift, hi_shift))
            null[i] = _net_total(np.roll(pos, shift))
    elif mode == "block":
        blocks = [pos[j : j + blk] for j in range(0, n, blk)]
        m = len(blocks)
        for i in range(n_perm):
            order = rng.permutation(m)
            perm_pos = np.concatenate([blocks[j] for j in order])
            null[i] = _net_total(perm_pos)
    else:
        raise ValueError(f"Unknown permutation mode '{mode}'; expected 'circular' or 'block'")

    null_mean = float(np.mean(null))
    null_std = float(np.std(null, ddof=1)) if n_perm > 1 else 0.0
    p_val = float((1 + int(np.sum(null >= obs))) / (1 + n_perm))
    z_score = float((obs - null_mean) / null_std) if null_std > 0.0 else 0.0
    return {
        "observed_net_pct": obs,
        "p_value": p_val,
        "z_score": z_score,
        "null_mean": null_mean,
        "null_std": null_std,
        "null_p50": float(np.quantile(null, 0.50)),
        "null_p95": float(np.quantile(null, 0.95)),
        "null_p99": float(np.quantile(null, 0.99)),
        "n_perm": int(n_perm),
        "mode": mode,
        "block_size": int(blk),
    }


def run_permutation_pvalue(
    bars_df: pd.DataFrame,
    signals_df: pd.DataFrame,
    *,
    n_perm: int = 200,
    block_size: int = 24,
    mode: str = "circular",
    seed: int = 42,
    decision_col: str = "decision_ms",
    signal_col: str = "signal",
    cost_bp_per_side: float = DEFAULT_COST_BP_PER_SIDE,
    funding_ledger: FundingLedger | pd.DataFrame | None = None,
    max_hold_ms: int = MAX_HOLD_MS,
    metric_key: str = "net_pct",
    **sim_kwargs: Any,
) -> dict[str, Any]:
    """Full L2 simulator circular-shift / block permutation p-value on `signals_df`."""
    base = simulate_l2_trades(
        bars_df,
        signals_df,
        funding_ledger=funding_ledger,
        cost_bp_per_side=cost_bp_per_side,
        max_hold_ms=max_hold_ms,
        decision_col=decision_col,
        signal_col=signal_col,
        **sim_kwargs,
    )
    obs = float(base.metrics[metric_key]) if base.metrics.get(metric_key) is not None else 0.0
    n = len(signals_df)
    if n < 2:
        return {
            "observed": obs,
            "metric_key": metric_key,
            "p_value": 1.0,
            "z_score": 0.0,
            "null_mean": 0.0,
            "null_std": 0.0,
            "null_p50": 0.0,
            "null_p95": 0.0,
            "null_p99": 0.0,
            "n_perm": 0,
            "mode": mode,
            "block_size": int(block_size),
        }

    s_base = signals_df[[decision_col, signal_col]].sort_values(decision_col).reset_index(drop=True)
    sig_vals = s_base[signal_col].to_numpy()
    dec_vals = s_base[decision_col].to_numpy()
    blk = max(1, min(int(block_size), n // 2))
    rng = np.random.default_rng(seed)
    null = np.empty(n_perm, dtype="float64")

    if mode == "circular":
        lo_shift = blk
        hi_shift = max(lo_shift + 1, n - blk)
        for i in range(n_perm):
            shift = int(rng.integers(lo_shift, hi_shift))
            perm_df = pd.DataFrame({decision_col: dec_vals, signal_col: np.roll(sig_vals, shift)})
            res = simulate_l2_trades(
                bars_df,
                perm_df,
                funding_ledger=funding_ledger,
                cost_bp_per_side=cost_bp_per_side,
                max_hold_ms=max_hold_ms,
                decision_col=decision_col,
                signal_col=signal_col,
                **sim_kwargs,
            )
            val = res.metrics.get(metric_key)
            null[i] = float(val) if val is not None else 0.0
    elif mode == "block":
        blocks = [sig_vals[j : j + blk] for j in range(0, n, blk)]
        m = len(blocks)
        for i in range(n_perm):
            order = rng.permutation(m)
            perm_sig = np.concatenate([blocks[j] for j in order])
            perm_df = pd.DataFrame({decision_col: dec_vals, signal_col: perm_sig})
            res = simulate_l2_trades(
                bars_df,
                perm_df,
                funding_ledger=funding_ledger,
                cost_bp_per_side=cost_bp_per_side,
                max_hold_ms=max_hold_ms,
                decision_col=decision_col,
                signal_col=signal_col,
                **sim_kwargs,
            )
            val = res.metrics.get(metric_key)
            null[i] = float(val) if val is not None else 0.0
    else:
        raise ValueError(f"Unknown permutation mode '{mode}'; expected 'circular' or 'block'")

    null_mean = float(np.mean(null))
    null_std = float(np.std(null, ddof=1)) if n_perm > 1 else 0.0
    p_val = float((1 + int(np.sum(null >= obs))) / (1 + n_perm))
    z_score = float((obs - null_mean) / null_std) if null_std > 0.0 else 0.0
    return {
        "observed": obs,
        "metric_key": metric_key,
        "p_value": p_val,
        "z_score": z_score,
        "null_mean": null_mean,
        "null_std": null_std,
        "null_p50": float(np.quantile(null, 0.50)),
        "null_p95": float(np.quantile(null, 0.95)),
        "null_p99": float(np.quantile(null, 0.99)),
        "n_perm": int(n_perm),
        "mode": mode,
        "block_size": int(blk),
    }


# =============================================================================
# V2 Shared Causal Market Time, Bar Resampling, Versioned As-Of & FundingLedger
# =============================================================================


def _assert_strict_lt_wall_array(values: np.ndarray, *, label: str) -> None:
    if len(values) > 0 and bool(np.any(values >= DEV_CUTOFF_MS)):
        bad = int(np.max(values))
        raise HoldoutBoundaryError(
            f"Wall violation in {label}: {bad} >= DEV_CUTOFF_MS={DEV_CUTOFF_MS}"
        )


def build_causal_bars_v2(
    raw_5m_df: pd.DataFrame,
    target_frame: Literal["5m", "15m", "1h", "4h", "1d"] = "1h",
    *,
    allow_nonpositive_prices: bool = False,
    min_stale_run_bars: int = 2,
    decision_ms: int | None = None,
    schema_binding: DatasetSchemaBinding | None = None,
    emit_missing_windows: bool = False,
) -> pd.DataFrame:
    """Build exact UTC [start, end) bars from raw 5m constituents with zero fabrication.

    Contract:
    - Exact consecutive 5m constituents required for every valid bar.
    - Never synthesizes missing high/low extrema or forward-fills missing bars.
    - available_ms = max(end_ms, max constituent available_ms).
    - Strict < DEV_CUTOFF_MS on all admitted inputs, outputs, and decision_ms.
    - Flags gaps, duplicates, off-grid rows, invalid OHLC/flows, and causal stale tails.
    - Bit-for-bit prefix parity under future row perturbation.
    """
    if target_frame not in V2_BAR_FRAMES_MS:
        raise ValueError(
            f"Unsupported target_frame={target_frame!r}; expected one of {tuple(V2_BAR_FRAMES_MS)}"
        )
    if decision_ms is not None and int(decision_ms) >= DEV_CUTOFF_MS:
        raise HoldoutBoundaryError(
            f"decision_ms={decision_ms} >= DEV_CUTOFF_MS={DEV_CUTOFF_MS}"
        )

    frame_ms = V2_BAR_FRAMES_MS[target_frame]
    expected_n = frame_ms // FIVE_MIN_MS
    present_flows = [c for c in V2_FLOW_COLUMNS if c in raw_5m_df.columns]
    base_cols = [
        "open_ms",
        "close_ms",
        "available_ms",
        "open",
        "high",
        "low",
        "close",
        *present_flows,
        "constituent_count",
        "expected_constituents",
        "missing_constituents",
        "has_gap",
        "has_duplicate",
        "has_offgrid_ts",
        "has_invalid_ohlc",
        "has_invalid_flow",
        "wall_excluded",
        "bar_valid",
        "preceding_gap_ms",
        "is_zero_volume",
        "is_flat_bar",
        "consecutive_flat_or_zero_vol",
        "is_stale_tail",
    ]
    if raw_5m_df.empty:
        return pd.DataFrame(columns=base_cols)

    if schema_binding is not None:
        verify_dataframe_schema(
            raw_5m_df,
            schema_binding,
            strict_types=False,
            check_wall=True,
            require_all_bound_cols=False,
        )

    required_ohlc = ("open_ms", "open", "high", "low", "close")
    missing_req = [c for c in required_ohlc if c not in raw_5m_df.columns]
    if missing_req:
        raise SchemaBindingError(
            f"raw_5m_df missing required columns (never synthesize extrema): {missing_req}"
        )

    df = raw_5m_df.copy()
    open_ms = pd.to_numeric(df["open_ms"], errors="raise").to_numpy(dtype="int64")
    if "close_ms" in df.columns:
        close_ms = pd.to_numeric(df["close_ms"], errors="raise").to_numpy(dtype="int64")
    else:
        close_ms = open_ms + FIVE_MIN_MS
    if "available_ms" in df.columns:
        avail_ms = pd.to_numeric(df["available_ms"], errors="raise").to_numpy(dtype="int64")
    else:
        avail_ms = close_ms.copy()

    _assert_strict_lt_wall_array(open_ms, label="raw_5m.open_ms")
    _assert_strict_lt_wall_array(avail_ms, label="raw_5m.available_ms")

    df["open_ms"] = open_ms
    df["_close_ms"] = close_ms
    df["_avail_ms"] = avail_ms

    if decision_ms is not None:
        df = df.loc[df["_avail_ms"] <= int(decision_ms)].copy()
        if df.empty:
            return pd.DataFrame(columns=base_cols)

    df = df.sort_values(["open_ms", "_avail_ms"], kind="mergesort").reset_index(drop=True)
    open_ms = df["open_ms"].to_numpy(dtype="int64")
    close_ms = df["_close_ms"].to_numpy(dtype="int64")
    avail_ms = df["_avail_ms"].to_numpy(dtype="int64")

    o = pd.to_numeric(df["open"], errors="coerce").to_numpy(dtype="float64")
    h = pd.to_numeric(df["high"], errors="coerce").to_numpy(dtype="float64")
    lo = pd.to_numeric(df["low"], errors="coerce").to_numpy(dtype="float64")
    c = pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype="float64")

    bucket = (open_ms // frame_ms) * frame_ms
    df["_bucket"] = bucket

    dup_row = df["open_ms"].duplicated(keep=False).to_numpy(dtype=bool)
    offgrid_row = (
        ((open_ms - bucket) % FIVE_MIN_MS != 0)
        | (close_ms != open_ms + FIVE_MIN_MS)
        | (avail_ms < close_ms)
    )
    finite_ohlc = np.isfinite(o) & np.isfinite(h) & np.isfinite(lo) & np.isfinite(c)
    pos_ok = np.ones(len(df), dtype=bool) if allow_nonpositive_prices else (
        (o > 0.0) & (h > 0.0) & (lo > 0.0) & (c > 0.0)
    )
    consist_ok = (
        (h >= np.maximum(o, c) - 1e-12)
        & (lo <= np.minimum(o, c) + 1e-12)
        & (h >= lo - 1e-12)
    )
    bad_ohlc_row = ~(finite_ohlc & pos_ok & consist_ok)

    bad_flow_row = np.zeros(len(df), dtype=bool)
    for fcol in present_flows:
        fvals = pd.to_numeric(df[fcol], errors="coerce").to_numpy(dtype="float64")
        df[fcol] = fvals
        bad_flow_row |= (~np.isfinite(fvals)) | (fvals < 0.0)

    df["_open"] = o
    df["_high"] = h
    df["_low"] = lo
    df["_close"] = c
    df["_dup"] = dup_row
    df["_offgrid"] = offgrid_row
    df["_bad_ohlc"] = bad_ohlc_row
    df["_bad_flow"] = bad_flow_row
    df["_ongrid_ts"] = np.where(offgrid_row, -1, open_ms)

    grp = df.groupby("_bucket", sort=True)
    buckets = grp.ngroup()
    _ = buckets  # ensure sort order

    agg_dict: dict[str, tuple[str, Any]] = {
        "open": ("_open", "first"),
        "high": ("_high", "max"),
        "low": ("_low", "min"),
        "close": ("_close", "last"),
        "max_constituent_avail_ms": ("_avail_ms", "max"),
        "has_duplicate": ("_dup", "any"),
        "has_offgrid_ts": ("_offgrid", "any"),
        "has_invalid_ohlc": ("_bad_ohlc", "any"),
        "has_invalid_flow": ("_bad_flow", "any"),
        "first_open_ms": ("open_ms", "first"),
        "last_open_ms": ("open_ms", "last"),
    }
    for fcol in present_flows:
        agg_dict[fcol] = (fcol, "sum")

    out = grp.agg(**agg_dict).reset_index().rename(columns={"_bucket": "open_ms"})

    # Count distinct valid on-grid 5m constituents per UTC window.
    valid_grid_df = df.loc[~df["_offgrid"], ["_bucket", "open_ms"]]
    nunique_map = (
        valid_grid_df.groupby("_bucket")["open_ms"].nunique().to_dict()
        if not valid_grid_df.empty
        else {}
    )
    out["close_ms"] = out["open_ms"].astype("int64") + int(frame_ms)
    out["constituent_count"] = (
        out["open_ms"].map(lambda b: int(nunique_map.get(int(b), 0))).astype("int64")
    )
    out["expected_constituents"] = int(expected_n)
    out["missing_constituents"] = (
        out["expected_constituents"] - out["constituent_count"]
    ).clip(lower=0)
    out["has_gap"] = (
        (out["constituent_count"] != expected_n)
        | (out["first_open_ms"] != out["open_ms"])
        | (out["last_open_ms"] != out["close_ms"] - FIVE_MIN_MS)
    )
    out["available_ms"] = np.maximum(
        out["close_ms"].to_numpy(dtype="int64"),
        out["max_constituent_avail_ms"].to_numpy(dtype="int64"),
    )
    out["wall_excluded"] = out["available_ms"] >= DEV_CUTOFF_MS
    out["bar_valid"] = (
        (~out["has_duplicate"])
        & (~out["has_gap"])
        & (~out["has_offgrid_ts"])
        & (~out["has_invalid_ohlc"])
        & (~out["has_invalid_flow"])
        & (~out["wall_excluded"])
    )

    # Never expose fabricated/partial prices or flow sums on invalid windows.
    invalid_mask = ~out["bar_valid"]
    for col in ("open", "high", "low", "close", *present_flows):
        out.loc[invalid_mask, col] = np.nan

    if emit_missing_windows and len(out) > 1:
        full_grid = np.arange(
            int(out["open_ms"].iloc[0]),
            int(out["open_ms"].iloc[-1]) + frame_ms,
            frame_ms,
            dtype="int64",
        )
        if len(full_grid) > len(out):
            grid_df = pd.DataFrame({"open_ms": full_grid})
            out = grid_df.merge(out, on="open_ms", how="left")
            miss = out["close_ms"].isna()
            out.loc[miss, "close_ms"] = out.loc[miss, "open_ms"] + frame_ms
            out.loc[miss, "available_ms"] = out.loc[miss, "close_ms"]
            out.loc[miss, "constituent_count"] = 0
            out.loc[miss, "expected_constituents"] = expected_n
            out.loc[miss, "missing_constituents"] = expected_n
            out.loc[miss, "has_gap"] = True
            out.loc[miss, "has_duplicate"] = False
            out.loc[miss, "has_offgrid_ts"] = False
            out.loc[miss, "has_invalid_ohlc"] = False
            out.loc[miss, "has_invalid_flow"] = False
            out.loc[miss, "wall_excluded"] = out.loc[miss, "available_ms"] >= DEV_CUTOFF_MS
            out.loc[miss, "bar_valid"] = False
            for int_col in (
                "open_ms",
                "close_ms",
                "available_ms",
                "constituent_count",
                "expected_constituents",
                "missing_constituents",
            ):
                out[int_col] = out[int_col].astype("int64")
            for bool_col in (
                "has_gap",
                "has_duplicate",
                "has_offgrid_ts",
                "has_invalid_ohlc",
                "has_invalid_flow",
                "wall_excluded",
                "bar_valid",
            ):
                out[bool_col] = out[bool_col].astype(bool)

    if decision_ms is not None:
        out = out.loc[out["available_ms"] <= int(decision_ms)].reset_index(drop=True)

    # Strictly causal preceding-gap and stale-tail flags (preserves prefix parity).
    prev_close = out["close_ms"].shift(1)
    gap_ms = (out["open_ms"] - prev_close).fillna(0).clip(lower=0).astype("int64")
    out["preceding_gap_ms"] = gap_ms

    if "volume" in present_flows:
        is_zero_vol = out["bar_valid"] & (out["volume"].fillna(0.0) <= 0.0)
    else:
        is_zero_vol = pd.Series(False, index=out.index)
    is_flat = (
        out["bar_valid"]
        & (out["high"] <= out["low"] + 1e-15)
        & ((out["open"] - out["close"]).abs() <= 1e-15)
    )
    stale_hit = (is_zero_vol | is_flat).to_numpy(dtype=bool)
    run_counts = np.zeros(len(out), dtype="int64")
    cur = 0
    for i, hit in enumerate(stale_hit):
        if hit:
            cur += 1
        else:
            cur = 0
        run_counts[i] = cur
    out["is_zero_volume"] = is_zero_vol.astype(bool)
    out["is_flat_bar"] = is_flat.astype(bool)
    out["consecutive_flat_or_zero_vol"] = run_counts
    out["is_stale_tail"] = run_counts >= int(min_stale_run_bars)

    return out[base_cols].reset_index(drop=True)


def resolve_asof_versions(
    features_df: pd.DataFrame,
    *,
    decision_ms: int,
    avail_col: str = "available_ms",
    obs_time_col: str | None = None,
    entity_col: str | None = None,
    version_col: str | None = None,
) -> pd.DataFrame:
    """Return the exact point-in-time versioned snapshot known at <= decision_ms (< W)."""
    dec = int(decision_ms)
    if dec >= DEV_CUTOFF_MS:
        raise HoldoutBoundaryError(
            f"decision_ms={dec} >= DEV_CUTOFF_MS={DEV_CUTOFF_MS}"
        )
    if features_df.empty:
        return features_df.copy()
    if avail_col not in features_df.columns:
        raise ValueError(f"features_df missing availability column '{avail_col}'")

    f = features_df.copy()
    av = pd.to_numeric(f[avail_col], errors="raise").to_numpy(dtype="int64")
    _assert_strict_lt_wall_array(av, label=f"features.{avail_col}")
    f[avail_col] = av
    visible = f.loc[f[avail_col] <= dec].copy()
    if visible.empty:
        return visible.reset_index(drop=True)

    sort_cols: list[str] = []
    if entity_col is not None:
        sort_cols.append(entity_col)
    if obs_time_col is not None:
        sort_cols.append(obs_time_col)
    sort_cols.append(avail_col)
    if version_col is not None and version_col in visible.columns:
        sort_cols.append(version_col)
    visible = visible.sort_values(sort_cols, kind="mergesort")

    if obs_time_col is not None:
        dedup_cols = [entity_col, obs_time_col] if entity_col is not None else [obs_time_col]
        visible = visible.drop_duplicates(subset=dedup_cols, keep="last")
    return visible.reset_index(drop=True)


def causal_asof_join_v2(
    decisions_df: pd.DataFrame,
    features_df: pd.DataFrame,
    *,
    decision_col: str = "decision_ms",
    feature_avail_col: str = "available_ms",
    entity_col: str | None = None,
    obs_time_col: str | None = None,
    version_col: str | None = None,
    feature_cols: Sequence[str] | None = None,
    tolerance_ms: int | None = None,
    feature_avail_out_col: str = "feature_available_ms",
    suffix: str = "_feat",
    label: str = "feature",
    allow_null_feature: bool = True,
) -> pd.DataFrame:
    """V2 backward as-of join enforcing strict < W, cross-sectional entities, and known revisions."""
    if decision_col not in decisions_df.columns:
        raise ValueError(f"Missing decision column '{decision_col}'")
    if feature_avail_col not in features_df.columns:
        raise ValueError(f"Missing feature availability column '{feature_avail_col}'")
    if decisions_df.empty:
        return decisions_df.copy()

    dec_vals = pd.to_numeric(decisions_df[decision_col], errors="raise").to_numpy(dtype="int64")
    _assert_strict_lt_wall_array(dec_vals, label=f"decisions.{decision_col}")
    if not features_df.empty:
        fav_vals = pd.to_numeric(features_df[feature_avail_col], errors="raise").to_numpy(
            dtype="int64"
        )
        _assert_strict_lt_wall_array(fav_vals, label=f"features.{feature_avail_col}")

    # Fast path when no multi-revision obs_time_col disambiguation is needed.
    if obs_time_col is None:
        if entity_col is None:
            out = causal_asof_join(
                decisions_df,
                features_df,
                decision_col=decision_col,
                feature_avail_col=feature_avail_col,
                feature_cols=feature_cols,
                tolerance_ms=tolerance_ms,
                feature_avail_out_col=feature_avail_out_col,
                suffix=suffix,
                label=label,
                allow_null_feature=allow_null_feature,
            )
            matched_av = out[feature_avail_out_col].dropna().to_numpy(dtype="int64")
            _assert_strict_lt_wall_array(matched_av, label=f"{label}.{feature_avail_out_col}")
            return out

        parts: list[pd.DataFrame] = []
        dec_work = decisions_df.copy()
        dec_work["_orig_pos_v2"] = np.arange(len(dec_work), dtype="int64")
        f_cols = (
            [c for c in features_df.columns if c not in (feature_avail_col, entity_col)]
            if feature_cols is None
            else [c for c in feature_cols if c not in (feature_avail_col, entity_col)]
        )
        for ent, d_grp in dec_work.groupby(entity_col, sort=False):
            f_grp = features_df.loc[features_df[entity_col] == ent]
            if f_grp.empty:
                empty_r = d_grp.copy()
                empty_r[feature_avail_out_col] = np.nan
                for fc in f_cols:
                    col_name = f"{fc}{suffix}" if fc in empty_r.columns else fc
                    empty_r[col_name] = np.nan
                parts.append(empty_r)
            else:
                joined_g = causal_asof_join(
                    d_grp,
                    f_grp,
                    decision_col=decision_col,
                    feature_avail_col=feature_avail_col,
                    feature_cols=f_cols,
                    tolerance_ms=tolerance_ms,
                    feature_avail_out_col=feature_avail_out_col,
                    suffix=suffix,
                    label=f"{label}[{ent}]",
                    allow_null_feature=allow_null_feature,
                )
                parts.append(joined_g)
        combined = (
            pd.concat(parts, ignore_index=True)
            .sort_values("_orig_pos_v2", kind="mergesort")
            .drop(columns=["_orig_pos_v2"])
            .reset_index(drop=True)
        )
        assert_causal_alignment(
            combined[feature_avail_out_col],
            combined[decision_col],
            label=label,
            allow_null_feature=allow_null_feature,
        )
        return combined

    # Versioned observation path: for each unique decision_ms, resolve exact known revisions.
    keep_cols = (
        [c for c in features_df.columns if c not in (feature_avail_col, entity_col)]
        if feature_cols is None
        else [c for c in feature_cols if c not in (feature_avail_col, entity_col)]
    )
    rows_out: list[dict[str, Any]] = []
    for row in decisions_df.to_dict(orient="records"):
        dec_ms = int(row[decision_col])
        f_sub = (
            features_df.loc[features_df[entity_col] == row[entity_col]]
            if entity_col is not None
            else features_df
        )
        snap = resolve_asof_versions(
            f_sub,
            decision_ms=dec_ms,
            avail_col=feature_avail_col,
            obs_time_col=obs_time_col,
            entity_col=entity_col,
            version_col=version_col,
        )
        if not snap.empty:
            snap = snap.sort_values([obs_time_col, feature_avail_col], kind="mergesort")
            latest = snap.iloc[-1]
            f_av = int(latest[feature_avail_col])
            if tolerance_ms is not None and (dec_ms - f_av) > int(tolerance_ms):
                latest = None
        else:
            latest = None
        merged_row = dict(row)
        if latest is None:
            merged_row[feature_avail_out_col] = np.nan
            for fc in keep_cols:
                out_c = f"{fc}{suffix}" if fc in merged_row else fc
                merged_row[out_c] = np.nan
        else:
            merged_row[feature_avail_out_col] = int(latest[feature_avail_col])
            for fc in keep_cols:
                out_c = f"{fc}{suffix}" if fc in merged_row else fc
                merged_row[out_c] = latest[fc]
        rows_out.append(merged_row)

    out_df = pd.DataFrame(rows_out)
    assert_causal_alignment(
        out_df[feature_avail_out_col],
        out_df[decision_col],
        label=label,
        allow_null_feature=allow_null_feature,
    )
    return out_df


def build_multiclock_asof_panel(
    raw_5m_df: pd.DataFrame,
    decision_ms_grid: Sequence[int],
    *,
    clocks: Sequence[Literal["5m", "15m", "1h", "4h", "1d"]] = ("5m", "15m", "1h", "4h", "1d"),
    warmup_bars_by_clock: Mapping[str, int] | None = None,
    allow_nonpositive_prices: bool = False,
) -> pd.DataFrame:
    """Align multi-clock resampled bars backward as-of onto decision_ms_grid with aligned warmups."""
    dec_arr = np.asarray(list(decision_ms_grid), dtype="int64")
    _assert_strict_lt_wall_array(dec_arr, label="decision_ms_grid")
    panel = pd.DataFrame({"decision_ms": dec_arr})
    warmups = dict(warmup_bars_by_clock or {})
    ready_cols: list[str] = []

    for clk in clocks:
        bars = build_causal_bars_v2(
            raw_5m_df,
            target_frame=clk,
            allow_nonpositive_prices=allow_nonpositive_prices,
        )
        valid_bars = bars.loc[bars["bar_valid"]].copy().reset_index(drop=True)
        valid_bars[f"valid_bar_count_{clk}"] = np.arange(1, len(valid_bars) + 1, dtype="int64")
        feat_cols = [
            "open_ms",
            "close_ms",
            "open",
            "high",
            "low",
            "close",
            f"valid_bar_count_{clk}",
        ]
        if "volume" in valid_bars.columns:
            feat_cols.append("volume")
        renamed = valid_bars[["available_ms", *feat_cols]].rename(
            columns={
                c: (c if c == f"valid_bar_count_{clk}" else f"{clk}_{c}")
                for c in feat_cols
            }
        )
        out_fcols = [c for c in renamed.columns if c != "available_ms"]
        panel = causal_asof_join_v2(
            panel,
            renamed,
            decision_col="decision_ms",
            feature_avail_col="available_ms",
            feature_cols=out_fcols,
            feature_avail_out_col=f"{clk}_available_ms",
            label=f"clock_{clk}",
            allow_null_feature=True,
        )
        min_w = int(warmups.get(clk, 1))
        rcol = f"{clk}_warmup_ready"
        panel[rcol] = panel[f"valid_bar_count_{clk}"].fillna(0) >= min_w
        ready_cols.append(rcol)

    panel["all_clocks_ready"] = (
        panel[ready_cols].all(axis=1) if ready_cols else pd.Series(True, index=panel.index)
    )
    return panel


@dataclass(frozen=True, slots=True)
class FundingCoverageSpec:
    """Explicit completeness metadata distinguishing evidenced empty intervals from missing feeds."""

    symbol: str
    coverage_start_ms: int
    coverage_end_ms: int
    coverage_status: Literal["EVIDENCED_COMPLETE", "EVIDENCED_EMPTY", "UNKNOWN"]
    expected_cadence_hours: int | None = None
    jitter_tolerance_ms: int = V2_DEFAULT_JITTER_TOL_MS
    source_hash: str = ""

    def __post_init__(self) -> None:
        if int(self.coverage_start_ms) >= DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(
                f"FundingCoverageSpec coverage_start_ms={self.coverage_start_ms} >= W"
            )
        if int(self.coverage_end_ms) > DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(
                f"FundingCoverageSpec coverage_end_ms={self.coverage_end_ms} > W"
            )
        if int(self.coverage_start_ms) >= int(self.coverage_end_ms):
            raise ValueError("FundingCoverageSpec requires coverage_start_ms < coverage_end_ms")


@dataclass(frozen=True, slots=True)
class FundingAuditSummary:
    """Schema binding, coverage, cadence, and mark-join diagnostics for FundingLedgerV2."""

    symbol: str
    funding_binding_digest: str
    mark_binding_digest: str
    mark_price_status: str
    feature_release_verified: bool
    feature_disabled_reason: str | None
    coverage_status: str
    n_events: int
    duplicate_times: tuple[int, ...]
    conflicting_duplicate_times: tuple[int, ...]
    cadence_gap_intervals: tuple[tuple[int, int, int, int], ...]
    stale_or_missing_mark_times: tuple[int, ...]
    observed_cadence_hours: tuple[int, ...]
    max_mark_age_ms: int | None


class FundingLedgerV2:
    """V2 schema-bound, cadence-verified funding ledger using ASOF_MARK_PROXY.

    Invariants:
    - Never uses funding.mark_price (100% null in archive) or infers rates from mark_klines.
    - Never silently zeros missing funding events, unknown coverage, conflicting duplicates,
      or missing/stale mark bars (age > 300_000 ms or future mark_end_ms / mark_available_ms).
    - Cashflow = -signed_pre_fill_units * multiplier * asof_mark_close * signed_rate on (entry, exit].
    - Keeps settlement economics strictly separate from policy-visible feature publication.
    """

    def __init__(
        self,
        ledger_df: pd.DataFrame,
        *,
        symbol: str,
        coverage_spec: FundingCoverageSpec | None,
        audit: FundingAuditSummary,
    ) -> None:
        self.symbol = str(symbol)
        self.coverage_spec = coverage_spec
        self.audit = audit
        self.df = ledger_df.copy().reset_index(drop=True)
        if self.df.empty:
            self.times = np.empty(0, dtype="int64")
            self.rates = np.empty(0, dtype="float64")
            self.marks = np.empty(0, dtype="float64")
            self.mark_valid = np.empty(0, dtype=bool)
            self.event_ids: tuple[str, ...] = ()
            self._events: tuple[dict[str, Any], ...] = ()
        else:
            self.times = self.df["funding_time_ms"].to_numpy(dtype="int64")
            self.rates = self.df["funding_rate"].to_numpy(dtype="float64")
            self.marks = self.df["mark_price"].to_numpy(dtype="float64")
            self.mark_valid = self.df["mark_valid"].to_numpy(dtype=bool)
            self.event_ids = tuple(self.df["event_id"].astype(str).tolist())
            self._events = tuple(self.df.to_dict(orient="records"))

    @classmethod
    def from_frames(
        cls,
        funding_df: pd.DataFrame,
        mark_klines_df: pd.DataFrame,
        *,
        symbol: str,
        coverage_spec: FundingCoverageSpec | None = None,
        **kwargs: Any,
    ) -> FundingLedgerV2:
        return build_funding_ledger_v2(
            funding_df,
            mark_klines_df,
            symbol=symbol,
            coverage_spec=coverage_spec,
            **kwargs,
        )

    def ledger_digest(self) -> str:
        payload = {
            "symbol": self.symbol,
            "audit": asdict(self.audit),
            "coverage": asdict(self.coverage_spec) if self.coverage_spec is not None else None,
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def visible_funding_features(self, decision_ms: int) -> pd.DataFrame:
        """Return policy-visible funding features strictly <= decision_ms, or empty if unverified."""
        if int(decision_ms) >= DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(
                f"decision_ms={decision_ms} >= DEV_CUTOFF_MS={DEV_CUTOFF_MS}"
            )
        if not self.audit.feature_release_verified or self.df.empty:
            return pd.DataFrame(columns=list(self.df.columns))
        mask = self.df["feature_release_ms"].notna() & (
            self.df["feature_release_ms"] <= int(decision_ms)
        )
        return self.df.loc[mask].copy().reset_index(drop=True)

    def validate_exposure_interval(
        self, start_ms: int, end_ms: int
    ) -> tuple[bool, tuple[str, ...]]:
        """Validate completeness, uniqueness, cadence, and marks for exposed interval (start, end]."""
        s_ms, e_ms = int(start_ms), int(end_ms)
        if s_ms >= DEV_CUTOFF_MS or e_ms >= DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(
                f"Exposure interval ({s_ms}, {e_ms}] violates strict < W={DEV_CUTOFF_MS}"
            )
        if e_ms <= s_ms:
            return True, ()

        reasons: list[str] = []
        cov = self.coverage_spec
        if cov is None or cov.coverage_status == "UNKNOWN":
            reasons.append("unknown_funding_coverage")
        else:
            if str(cov.symbol) != self.symbol:
                reasons.append(f"funding_coverage_symbol_mismatch:{cov.symbol}!={self.symbol}")
            if s_ms < cov.coverage_start_ms or e_ms > cov.coverage_end_ms:
                reasons.append("exposure_outside_funding_coverage")
            if cov.coverage_status == "EVIDENCED_COMPLETE" and len(self.times) == 0:
                cadence_ms = int(cov.expected_cadence_hours or 8) * HOUR_MS
                if (e_ms - s_ms) > cadence_ms + cov.jitter_tolerance_ms:
                    reasons.append("missing_funding_events_in_complete_coverage")

        for dup_t in self.audit.conflicting_duplicate_times:
            if s_ms < dup_t <= e_ms:
                reasons.append(f"conflicting_duplicate_funding_event:{dup_t}")
        for dup_t in self.audit.duplicate_times:
            if s_ms < dup_t <= e_ms and dup_t not in self.audit.conflicting_duplicate_times:
                reasons.append(f"duplicate_funding_event:{dup_t}")

        for g_prev, g_next, _exp_ms, _act_ms in self.audit.cadence_gap_intervals:
            # Missing settlement occurred strictly inside (g_prev, g_next).
            if g_prev < e_ms and g_next > s_ms:
                reasons.append(f"missing_funding_cadence_gap:{g_prev}..{g_next}")

        lo = int(np.searchsorted(self.times, s_ms, side="right"))
        hi = int(np.searchsorted(self.times, e_ms, side="right"))
        if cov is not None and cov.coverage_status == "EVIDENCED_COMPLETE" and len(self.times) > 0:
            # Check leading gap before the first event in (s_ms, e_ms] and trailing gap after last.
            if lo < hi and lo == 0:
                first_t = int(self.times[0])
                first_iv_h = int(self.df["interval_hours"].iloc[0])
                if (first_t - s_ms) > (first_iv_h * HOUR_MS + cov.jitter_tolerance_ms):
                    reasons.append(f"missing_funding_before:{first_t}")
            if hi > 0:
                last_t = int(self.times[hi - 1])
                last_iv_h = int(self.df["interval_hours"].iloc[hi - 1])
                allowed_iv_h = last_iv_h
                if hi < len(self.times):
                    next_t = int(self.times[hi])
                    next_iv_h = int(self.df["interval_hours"].iloc[hi])
                    next_dt = next_t - last_t
                    # Reconcile trailing check with build_funding_ledger_v2's transition rule:
                    # on clean cadence increases (e.g., SOL 2h -> 8h) with no gap inside
                    # coverage, allow up to the incoming cadence; real funding holes still fail.
                    if (
                        next_iv_h > last_iv_h
                        and next_t <= cov.coverage_end_ms
                        and abs(next_dt - next_iv_h * HOUR_MS) <= cov.jitter_tolerance_ms
                        and not any(
                            g_prev == last_t and g_next == next_t
                            for g_prev, g_next, _exp_ms, _act_ms in self.audit.cadence_gap_intervals
                        )
                    ):
                        allowed_iv_h = next_iv_h
                if (e_ms - last_t) > (allowed_iv_h * HOUR_MS + cov.jitter_tolerance_ms):
                    reasons.append(f"missing_funding_after:{last_t}")
            else:
                first_t = int(self.times[0])
                first_iv_h = int(self.df["interval_hours"].iloc[0])
                if (e_ms - s_ms) > (first_iv_h * HOUR_MS + cov.jitter_tolerance_ms) and e_ms < first_t:
                    reasons.append(f"missing_funding_before:{first_t}")
        for idx in range(lo, hi):
            if not bool(self.mark_valid[idx]):
                reasons.append(f"stale_or_missing_funding_mark:{int(self.times[idx])}")

        return len(reasons) == 0, tuple(dict.fromkeys(reasons))

    def settlements_in(
        self,
        start_ms: int,
        end_ms: int,
        *,
        boundary_shift_ms: int = 0,
        exclude_event_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Return funding settlement events in (start_ms, end_ms] without double counting."""
        if len(self.times) == 0 or int(end_ms) <= int(start_ms):
            return []
        shifted = self.times + int(boundary_shift_ms)
        lo = int(np.searchsorted(shifted, int(start_ms), side="right"))
        hi = int(np.searchsorted(shifted, int(end_ms), side="right"))
        out: list[dict[str, Any]] = []
        for idx in range(lo, hi):
            ev = self._events[idx]
            if exclude_event_ids is not None and ev["event_id"] in exclude_event_ids:
                continue
            out.append(ev)
        return out

    @staticmethod
    def cashflow_for_event(
        event: Mapping[str, Any],
        *,
        signed_pre_fill_units: float,
        multiplier: float = 1.0,
        adverse_funding_mult: float = 1.0,
        mark_field: str = "mark_price",
    ) -> float:
        """Exact settlement cashflow: -q(e-) * m * M(e) * rate(e)."""
        if not bool(event.get("mark_valid", False)):
            raise ValueError(
                f"Cannot compute funding cashflow on invalid/stale mark event {event.get('event_id')}"
            )
        mark_px = float(event[mark_field])
        rate = float(event["funding_rate"])
        if not (math.isfinite(mark_px) and mark_px > 0.0 and math.isfinite(rate)):
            raise ValueError(f"Non-finite mark ({mark_px}) or rate ({rate}) in funding event")
        cf = -float(signed_pre_fill_units) * float(multiplier) * mark_px * rate
        if adverse_funding_mult != 1.0 and cf < 0.0:
            cf *= float(adverse_funding_mult)
        return float(cf)

    def boundary_sensitivity_report(
        self,
        *,
        signed_units: float,
        entry_ms: int,
        exit_ms: int,
        multiplier: float = 1.0,
        shifts_ms: Sequence[int] = V2_BOUNDARY_SENSITIVITY_MS,
    ) -> dict[str, Any]:
        """Stress ambiguous +-100ms fill-vs-settlement boundary ordering and mark OHLC range."""
        by_shift: dict[str, dict[str, Any]] = {}
        for sh in shifts_ms:
            evs = self.settlements_in(entry_ms, exit_ms, boundary_shift_ms=int(sh))
            total_cf = sum(
                self.cashflow_for_event(ev, signed_pre_fill_units=signed_units, multiplier=multiplier)
                for ev in evs
                if ev["mark_valid"]
            )
            by_shift[f"{int(sh):+d}ms"] = {
                "n_events": len(evs),
                "event_ids": [ev["event_id"] for ev in evs],
                "cashflow_usdt": float(total_cf),
            }
        base_evs = self.settlements_in(entry_ms, exit_ms, boundary_shift_ms=0)
        mark_bounds: dict[str, float] = {}
        for mf in ("mark_low", "mark_price", "mark_high"):
            mark_bounds[mf] = float(
                sum(
                    self.cashflow_for_event(
                        ev,
                        signed_pre_fill_units=signed_units,
                        multiplier=multiplier,
                        mark_field=mf if mf in ev and pd.notna(ev[mf]) else "mark_price",
                    )
                    for ev in base_evs
                    if ev["mark_valid"]
                )
            )
        cfs = [v["cashflow_usdt"] for v in by_shift.values()]
        return {
            "by_shift": by_shift,
            "max_abs_shift_delta_usdt": float(max(cfs) - min(cfs)) if cfs else 0.0,
            "mark_ohlc_sensitivity_usdt": mark_bounds,
            "mark_status": ASOF_MARK_PROXY_LABEL,
        }


def build_funding_ledger_v2(
    funding_df: pd.DataFrame,
    mark_klines_df: pd.DataFrame,
    *,
    symbol: str,
    coverage_spec: FundingCoverageSpec | None = None,
    funding_binding: DatasetSchemaBinding | None = None,
    mark_binding: DatasetSchemaBinding | None = None,
    max_mark_age_ms: int = V2_MAX_FUNDING_MARK_AGE_MS,
    jitter_tolerance_ms: int = V2_DEFAULT_JITTER_TOL_MS,
    feature_release_verified: bool | None = None,
    feature_release_delay_ms: int = 0,
    mark_source: str = "perp_mark_klines_5m",
) -> FundingLedgerV2:
    """Build schema-bound FundingLedgerV2 with ASOF_MARK_PROXY and coverage/cadence verification."""
    f_bind = funding_binding or CANONICAL_SCHEMA_BINDINGS["perp_funding_settlement"]
    m_bind = mark_binding or CANONICAL_SCHEMA_BINDINGS["perp_mark_klines_5m"]

    t_col = f_bind.field_by_logical("raw_event_ms").physical_col
    r_col = f_bind.field_by_logical("signed_fraction_per_settlement").physical_col
    iv_col = f_bind.field_by_logical("cadence_hours").physical_col
    pub_col = f_bind.field_by_logical("publication_available_ms").physical_col

    m_open_col = m_bind.field_by_logical("bar_start_ms").physical_col
    m_end_col = m_bind.field_by_logical("bar_end_ms").physical_col
    m_avail_col = m_bind.field_by_logical("available_ms").physical_col
    m_close_col = m_bind.field_by_logical("close").physical_col

    eff_rel_verified = (
        f_bind.signal_release_verified
        if feature_release_verified is None
        else bool(feature_release_verified)
    )
    disabled_reason = None if eff_rel_verified else "UNVERIFIED_PUBLICATION_LATENCY"

    cols_out = [
        "event_id",
        "symbol",
        "funding_time_ms",
        "funding_rate",
        "interval_hours",
        "feature_release_ms",
        "mark_price",
        "mark_open",
        "mark_high",
        "mark_low",
        "mark_end_ms",
        "mark_available_ms",
        "mark_age_ms",
        "mark_source",
        "mark_status",
        "mark_valid",
    ]

    # Verify schema binding strictly (no alias guessing; strict < W wall check).
    if not funding_df.empty:
        verify_dataframe_schema(
            funding_df, f_bind, strict_types=False, check_wall=True, require_all_bound_cols=False
        )
        for req_c in (t_col, r_col):
            if req_c not in funding_df.columns:
                raise SchemaBindingError(
                    f"funding_df missing bound column '{req_c}' (no alias guessing)"
                )
    if not mark_klines_df.empty:
        verify_dataframe_schema(
            mark_klines_df, m_bind, strict_types=False, check_wall=True, require_all_bound_cols=False
        )
        for req_c in (m_open_col, m_close_col):
            if req_c not in mark_klines_df.columns:
                raise SchemaBindingError(
                    f"mark_klines_df missing bound column '{req_c}' (no alias guessing)"
                )

    if funding_df.empty:
        cov_status = coverage_spec.coverage_status if coverage_spec is not None else "UNKNOWN"
        empty_gaps: list[tuple[int, int, int, int]] = []
        if coverage_spec is not None and coverage_spec.coverage_status == "EVIDENCED_COMPLETE":
            exp_ms = int(coverage_spec.expected_cadence_hours or 8) * HOUR_MS
            span_ms = int(coverage_spec.coverage_end_ms - coverage_spec.coverage_start_ms)
            if span_ms > exp_ms + int(coverage_spec.jitter_tolerance_ms):
                empty_gaps.append(
                    (
                        int(coverage_spec.coverage_start_ms),
                        int(coverage_spec.coverage_end_ms),
                        exp_ms,
                        span_ms,
                    )
                )
        audit = FundingAuditSummary(
            symbol=str(symbol),
            funding_binding_digest=f_bind.binding_digest(),
            mark_binding_digest=m_bind.binding_digest(),
            mark_price_status=ASOF_MARK_PROXY_LABEL,
            feature_release_verified=eff_rel_verified,
            feature_disabled_reason=disabled_reason,
            coverage_status=cov_status,
            n_events=0,
            duplicate_times=(),
            conflicting_duplicate_times=(),
            cadence_gap_intervals=tuple(empty_gaps),
            stale_or_missing_mark_times=(),
            observed_cadence_hours=(),
            max_mark_age_ms=None,
        )
        return FundingLedgerV2(
            pd.DataFrame(columns=cols_out),
            symbol=symbol,
            coverage_spec=coverage_spec,
            audit=audit,
        )

    f = funding_df.copy()
    f["_raw_event_ms"] = pd.to_numeric(f[t_col], errors="raise").astype("int64")
    f["_rate"] = pd.to_numeric(f[r_col], errors="raise").astype("float64")
    _assert_strict_lt_wall_array(f["_raw_event_ms"].to_numpy(dtype="int64"), label="funding_time_ms")
    if not np.all(np.isfinite(f["_rate"].to_numpy(dtype="float64"))):
        raise SchemaBindingError("funding_rate contains non-finite values")

    if pub_col in f.columns:
        f["_pub_ms"] = pd.to_numeric(f[pub_col], errors="raise").astype("int64")
        _assert_strict_lt_wall_array(f["_pub_ms"].to_numpy(dtype="int64"), label="funding.available_ms")
    else:
        f["_pub_ms"] = f["_raw_event_ms"]

    if iv_col in f.columns:
        f["_iv_h"] = pd.to_numeric(f[iv_col], errors="coerce")
    else:
        f["_iv_h"] = np.nan

    f = f.sort_values("_raw_event_ms", kind="mergesort").reset_index(drop=True)

    # Detect exact vs conflicting duplicate settlement timestamps (never silently dropped).
    dup_times: list[int] = []
    conflicting_dup_times: list[int] = []
    for ts_val, grp in f.groupby("_raw_event_ms", sort=True):
        if len(grp) > 1:
            t_int = int(ts_val)
            dup_times.append(t_int)
            rates_u = grp["_rate"].to_numpy(dtype="float64")
            ivs_u = grp["_iv_h"].dropna().to_numpy(dtype="float64")
            rate_conflict = float(np.max(rates_u) - np.min(rates_u)) > 1e-15
            iv_conflict = len(ivs_u) > 1 and float(np.max(ivs_u) - np.min(ivs_u)) > 1e-9
            if rate_conflict or iv_conflict:
                conflicting_dup_times.append(t_int)

    f_dedup = f.drop_duplicates(subset=["_raw_event_ms"], keep="first").reset_index(drop=True)

    # Validate consecutive cadence gaps (interval_hours[i-1] governs dt to event i, per Binance/SOL).
    times_arr = f_dedup["_raw_event_ms"].to_numpy(dtype="int64")
    iv_arr = f_dedup["_iv_h"].to_numpy(dtype="float64")
    eff_tol = (
        int(coverage_spec.jitter_tolerance_ms)
        if coverage_spec is not None
        else int(jitter_tolerance_ms)
    )
    fallback_cadence = (
        int(coverage_spec.expected_cadence_hours)
        if (coverage_spec is not None and coverage_spec.expected_cadence_hours is not None)
        else 8
    )

    inferred_iv = np.empty(len(times_arr), dtype="int64")
    cadence_gaps: list[tuple[int, int, int, int]] = []
    for i in range(len(times_arr)):
        if np.isfinite(iv_arr[i]) and iv_arr[i] > 0:
            inferred_iv[i] = round(iv_arr[i])
        elif i + 1 < len(times_arr):
            inferred_iv[i] = max(1, round((times_arr[i + 1] - times_arr[i]) / HOUR_MS))
        elif i > 0:
            inferred_iv[i] = inferred_iv[i - 1]
        else:
            inferred_iv[i] = fallback_cadence

    for i in range(1, len(times_arr)):
        actual_dt = int(times_arr[i] - times_arr[i - 1])
        exp_prev = int(inferred_iv[i - 1]) * HOUR_MS
        exp_curr = int(inferred_iv[i]) * HOUR_MS
        # On Binance cadence transitions (e.g., SOL 8h->4h->2h->8h), the boundary step may equal
        # either the outgoing or incoming cadence; any other gap is a missing settlement event.
        if abs(actual_dt - exp_prev) > eff_tol and abs(actual_dt - exp_curr) > eff_tol:
            cadence_gaps.append((int(times_arr[i - 1]), int(times_arr[i]), exp_prev, actual_dt))

    if (
        coverage_spec is not None
        and coverage_spec.coverage_status == "EVIDENCED_COMPLETE"
        and len(times_arr) > 0
    ):
        lead_exp = int(inferred_iv[0]) * HOUR_MS
        lead_dt = int(times_arr[0] - coverage_spec.coverage_start_ms)
        if lead_dt > lead_exp + eff_tol:
            cadence_gaps.append(
                (int(coverage_spec.coverage_start_ms), int(times_arr[0]), lead_exp, lead_dt)
            )
        trail_exp = int(inferred_iv[-1]) * HOUR_MS
        trail_dt = int(coverage_spec.coverage_end_ms - times_arr[-1])
        if trail_dt > trail_exp + eff_tol:
            cadence_gaps.append(
                (int(times_arr[-1]), int(coverage_spec.coverage_end_ms), trail_exp, trail_dt)
            )

    # Join latest COMPLETED mark bar where mark_end_ms <= e AND mark_available_ms <= e.
    if mark_klines_df.empty:
        mark_price = np.full(len(f_dedup), np.nan, dtype="float64")
        mark_open = np.full(len(f_dedup), np.nan, dtype="float64")
        mark_high = np.full(len(f_dedup), np.nan, dtype="float64")
        mark_low = np.full(len(f_dedup), np.nan, dtype="float64")
        mark_end_arr = np.full(len(f_dedup), np.nan, dtype="float64")
        mark_av_arr = np.full(len(f_dedup), np.nan, dtype="float64")
        mark_age_arr = np.full(len(f_dedup), np.nan, dtype="float64")
        mark_ok_arr = np.zeros(len(f_dedup), dtype=bool)
    else:
        m = mark_klines_df.copy()
        m_open_ms = pd.to_numeric(m[m_open_col], errors="raise").to_numpy(dtype="int64")
        if m_end_col in m.columns:
            m_end_ms = pd.to_numeric(m[m_end_col], errors="raise").to_numpy(dtype="int64")
        else:
            m_end_ms = m_open_ms + FIVE_MIN_MS
        if m_avail_col in m.columns:
            m_avail_ms = pd.to_numeric(m[m_avail_col], errors="raise").to_numpy(dtype="int64")
        else:
            m_avail_ms = m_end_ms.copy()
        _assert_strict_lt_wall_array(m_open_ms, label="mark_klines.open_ms")
        _assert_strict_lt_wall_array(m_avail_ms, label="mark_klines.available_ms")

        m_ready_ms = np.maximum(m_end_ms, m_avail_ms)
        m_close_v = pd.to_numeric(m[m_close_col], errors="coerce").to_numpy(dtype="float64")
        m_open_v = (
            pd.to_numeric(m["open"], errors="coerce").to_numpy(dtype="float64")
            if "open" in m.columns
            else m_close_v
        )
        m_high_v = (
            pd.to_numeric(m["high"], errors="coerce").to_numpy(dtype="float64")
            if "high" in m.columns
            else m_close_v
        )
        m_low_v = (
            pd.to_numeric(m["low"], errors="coerce").to_numpy(dtype="float64")
            if "low" in m.columns
            else m_close_v
        )

        m_clean = pd.DataFrame(
            {
                "_m_ready_ms": m_ready_ms,
                "mark_end_ms": m_end_ms,
                "mark_available_ms": m_avail_ms,
                "mark_price": m_close_v,
                "mark_open": m_open_v,
                "mark_high": m_high_v,
                "mark_low": m_low_v,
            }
        )
        valid_m = (
            np.isfinite(m_clean["mark_price"])
            & (m_clean["mark_price"] > 0.0)
            & (m_end_ms == m_open_ms + FIVE_MIN_MS)
            & (m_clean["mark_available_ms"] >= m_clean["mark_end_ms"])
        )
        m_clean = (
            m_clean.loc[valid_m]
            .sort_values(["_m_ready_ms", "mark_end_ms"], kind="mergesort")
            .drop_duplicates(subset=["_m_ready_ms"], keep="last")
            .reset_index(drop=True)
        )

        left_f = pd.DataFrame({"_raw_event_ms": times_arr})
        joined = pd.merge_asof(
            left_f,
            m_clean,
            left_on="_raw_event_ms",
            right_on="_m_ready_ms",
            direction="backward",
        )
        mark_price = joined["mark_price"].to_numpy(dtype="float64")
        mark_open = joined["mark_open"].to_numpy(dtype="float64")
        mark_high = joined["mark_high"].to_numpy(dtype="float64")
        mark_low = joined["mark_low"].to_numpy(dtype="float64")
        mark_end_arr = joined["mark_end_ms"].to_numpy(dtype="float64")
        mark_av_arr = joined["mark_available_ms"].to_numpy(dtype="float64")
        mark_age_arr = times_arr.astype("float64") - mark_end_arr
        mark_ok_arr = (
            np.isfinite(mark_price)
            & (mark_price > 0.0)
            & np.isfinite(mark_end_arr)
            & np.isfinite(mark_av_arr)
            & (mark_end_arr <= times_arr)
            & (mark_av_arr <= times_arr)
            & (mark_age_arr >= 0.0)
            & (mark_age_arr <= float(max_mark_age_ms))
        )

    feat_rel = (
        (f_dedup["_pub_ms"].to_numpy(dtype="int64") + int(feature_release_delay_ms)).astype(
            "float64"
        )
        if eff_rel_verified
        else np.full(len(f_dedup), np.nan, dtype="float64")
    )
    if eff_rel_verified and len(feat_rel) > 0:
        _assert_strict_lt_wall_array(feat_rel.astype("int64"), label="funding.feature_release_ms")

    event_ids = [f"{symbol}:{int(t)}:{i}" for i, t in enumerate(times_arr)]
    out_df = pd.DataFrame(
        {
            "event_id": event_ids,
            "symbol": [str(symbol)] * len(f_dedup),
            "funding_time_ms": times_arr,
            "funding_rate": f_dedup["_rate"].to_numpy(dtype="float64"),
            "interval_hours": inferred_iv,
            "feature_release_ms": feat_rel,
            "mark_price": mark_price,
            "mark_open": mark_open,
            "mark_high": mark_high,
            "mark_low": mark_low,
            "mark_end_ms": mark_end_arr,
            "mark_available_ms": mark_av_arr,
            "mark_age_ms": mark_age_arr,
            "mark_source": [str(mark_source)] * len(f_dedup),
            "mark_status": [ASOF_MARK_PROXY_LABEL] * len(f_dedup),
            "mark_valid": mark_ok_arr,
        }
    )

    stale_times = tuple(int(times_arr[i]) for i in range(len(times_arr)) if not bool(mark_ok_arr[i]))
    valid_ages = mark_age_arr[mark_ok_arr]
    max_age_i = int(np.max(valid_ages)) if len(valid_ages) > 0 else None
    cov_status = coverage_spec.coverage_status if coverage_spec is not None else "UNKNOWN"

    audit = FundingAuditSummary(
        symbol=str(symbol),
        funding_binding_digest=f_bind.binding_digest(),
        mark_binding_digest=m_bind.binding_digest(),
        mark_price_status=ASOF_MARK_PROXY_LABEL,
        feature_release_verified=eff_rel_verified,
        feature_disabled_reason=disabled_reason,
        coverage_status=cov_status,
        n_events=len(out_df),
        duplicate_times=tuple(dup_times),
        conflicting_duplicate_times=tuple(conflicting_dup_times),
        cadence_gap_intervals=tuple(cadence_gaps),
        stale_or_missing_mark_times=stale_times,
        observed_cadence_hours=tuple(sorted({int(x) for x in inferred_iv.tolist()})),
        max_mark_age_ms=max_age_i,
    )
    return FundingLedgerV2(out_df[cols_out], symbol=symbol, coverage_spec=coverage_spec, audit=audit)
