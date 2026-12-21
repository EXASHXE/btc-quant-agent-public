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

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

HOUR_MS: int = 3_600_000
DAY_MS: int = 24 * HOUR_MS
WEEK_MS: int = 7 * DAY_MS
MAX_HOLD_MS: int = 504 * HOUR_MS  # 21 days
DEFAULT_COST_BP_PER_SIDE: float = 10.0
DISCOVERY_YEARS: tuple[int, ...] = (2022, 2023, 2024)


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
