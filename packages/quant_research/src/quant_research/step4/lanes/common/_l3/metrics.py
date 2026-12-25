"""L3 hourly MTM diagnostics, moving-block bootstrap CIs, M_eff, and Deflated Sharpe Ratio."""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

import numpy as np
import pandas as pd

from ..eval_harness import DISCOVERY_YEARS
from .models import (
    DAYS_PER_YEAR,
    DEFAULT_ACCOUNT_EQUITY_USDT,
    EULER_GAMMA,
    HOURS_PER_YEAR,
)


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


__all__ = [
    "_ann_sharpe_sortino",
    "_max_drawdown_pair",
    "_norm_cdf",
    "_norm_ppf",
    "_worst_rolling_dd",
    "block_bootstrap_tail_ci",
    "compute_deflated_sharpe_ratio",
    "compute_mtm_diagnostics",
    "estimate_effective_trials_meff",
]
