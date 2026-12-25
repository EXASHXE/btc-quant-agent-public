"""L2 trade performance metrics, equity curves, and bar-level permutation diagnostics."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import numpy as np
import pandas as pd

from .constants import DEFAULT_COST_BP_PER_SIDE, DISCOVERY_YEARS, WEEK_MS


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


__all__ = [
    "_build_equity_curve",
    "_empty_metrics",
    "_max_drawdown",
    "circular_block_permutation_pvalue",
    "compute_trade_metrics",
]
