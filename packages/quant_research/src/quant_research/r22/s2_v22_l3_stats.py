"""L3 Statistical Engine, Corrected LBYO, Daily Attribution, and Trial Ledger for PKG-R22-L3-RULE-C2.

Implements S2_HYBRID_ML_PLAN.md §2, §3 (C2/B3), and Sol AC-ENGINE advisory AC-02:
  - Contiguous UTC-day log-NAV alignment across arms (including flat days).
  - Paired 14d & 28d moving-block bootstrap (2,000 resamples, seed=20261218) on daily log-NAV
    growth deltas (raw and exposure-matched) using the identical resampled day-index matrix
    across all selectable contrasts, plus simultaneous max-|t| 95% CIs and p_sim.
  - Full L3 account scorecard: raw return, CAGR, MaxDD, Return/DD, Sharpe, worst day, daily ES95,
    worst loss streak, rolling 7d worst loss, time underwater, max recovery days, turnover,
    break-even bp/side, peak & mean gross leverage, active-year counts, ex-best year/week,
    2026_stub, and matched right-tail top-decile net-R retention (>= 85% gate).
  - Corrected chronological Leave-Best-Year-Out (LBYO): drops the single best year's daily
    returns, recompounds remaining chronological daily returns, and recalculates true
    peak-to-trough MaxDD and Return/DD.
  - Append-only exploration_log.jsonl reconciling M_v21 from prior 10 (M_global=34, M_2.0=1,
    R2.1 seq 2-313, K=0, prior M_v21=10).
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np

from .._common import ZERO, ResearchError
from . import s2_v20_port_metrics as _v20_metrics
from .s2_v15_exec_contracts import MS_DAY
from .s2_v15_exec_tape import Tape5m
from .s2_v15_short72_contracts import ASSETS
from .s2_v20_port_risk import PortfolioRiskSpec
from .s2_v21_a_port import score_v21
from .s2_v22_a2_engine import UnifiedReplayResult
from .s2_v22_b_stats import (
    ALL_PERIODS,
    FORWARD_PERIODS,
    MBB_BLOCK_LENGTHS,
    MBB_RESAMPLES,
    MBB_SEED,
    make_mbb_indices,
    period_of_ms,
    sanitize_json,
    top_decile_tail_retention,
)

EFFECTIVE_SOL_EXIT_LABEL: str = "SOL_X3_PROT@72H"
EFFECTIVE_PORTFOLIO_EXIT_MAP: dict[str, str] = {
    "ETHUSDT": "ETH_X3@24H",
    "BTCUSDT": "BTC_X3_PROT@72H",
    "SOLUSDT": EFFECTIVE_SOL_EXIT_LABEL,
}

L3_IMMUTABLE_COUNTERS: dict[str, Any] = {
    "M_global": 34,
    "M_2.0": 1,
    "r21_wp4_seq": "2-313",
    "K": 0,
    "M_v21_prior": 10,
    "M_v21_prior_breakdown": {
        "B_W1_V21_B1_FIRST_PULLBACK": 1,
        "B_W1_V21_B2_FAILED_BOUNCE": 1,
        "A_W2_V21_ML2_LOGISTIC": 1,
        "A_W2_V21_ML2_TREE": 1,
        "B_ALPHA_D": 1,
        "B_ALPHA_R": 1,
        "B_ALPHA_F": 1,
        "B_ALPHA_E": 1,
        "B_ALPHA_Xfast": 1,
        "B_ALPHA_Xwait": 1,
    },
    "M_v21_rule_l3_soft_budget": 2,
    "M_v21_pre_final_qa_soft_cap": 18,
}


def period_of_date_str(date_str: str) -> str:
    yr = int(date_str[:4])
    return "2026_stub" if yr == 2026 else str(yr)


def extract_daily_series(
    result: UnifiedReplayResult,
    curves: list[dict[str, Any]],
) -> dict[str, Any]:
    """Extract aligned daily dates, NAVs, simple returns, log returns, and periods."""
    if not curves:
        raise ResearchError("Empty daily curves in extract_daily_series")
    dates = [str(row["date"]) for row in curves]
    periods = [period_of_date_str(d) for d in dates]
    navs = np.asarray([float(row["nav"]) for row in curves], dtype=np.float64)
    rets = np.asarray([float(row["daily_return"]) for row in curves], dtype=np.float64)
    # Guard insolvent / nonpositive NAV strictly
    log_rets = np.zeros(len(rets), dtype=np.float64)
    for i, r in enumerate(rets):
        if r <= -1.0 + 1e-12:
            log_rets[i] = math.log(1e-12)
        else:
            log_rets[i] = math.log1p(r)
    return {
        "dates": dates,
        "periods": periods,
        "navs": navs,
        "daily_returns": rets,
        "log_returns": log_rets,
        "insolvent": bool(result.insolvent),
        "initial_cash": float(result.initial_cash),
        "final_nav": float(result.final_nav),
    }


def compute_daily_risk_metrics(
    daily_returns: np.ndarray,
    navs: np.ndarray,
    initial_cash: float,
) -> dict[str, Any]:
    """Compute worst day, daily ES95, worst loss streak, rolling 7d loss, underwater & recovery."""
    rets = np.asarray(daily_returns, dtype=np.float64)
    n = len(rets)
    if n == 0:
        return {
            "worst_day": 0.0,
            "daily_es95": 0.0,
            "worst_loss_streak_days": 0,
            "worst_loss_streak_return": 0.0,
            "worst_rolling_7d_return": 0.0,
            "time_underwater_frac": 0.0,
            "max_recovery_days": 0,
            "days_ge_3_5pct_loss": 0,
            "days_ge_6pct_loss": 0,
            "days_ge_8pct_loss": 0,
            "days_ge_10pct_loss": 0,
        }

    worst_day = float(np.min(rets))
    q05 = float(np.quantile(rets, 0.05))
    tail = rets[rets <= q05]
    daily_es95 = float(np.mean(tail)) if len(tail) > 0 else worst_day

    # Worst consecutive losing-day streak (by length and cumulative return)
    cur_len = 0
    max_len = 0
    cur_mult = 1.0
    worst_streak_ret = 0.0
    for r in rets:
        if r < -1e-12:
            cur_len += 1
            cur_mult *= max(1e-12, 1.0 + float(r))
            max_len = max(max_len, cur_len)
            worst_streak_ret = min(worst_streak_ret, cur_mult - 1.0)
        else:
            cur_len = 0
            cur_mult = 1.0

    # Worst rolling 7-day compounded return
    worst_7d = 0.0
    log1p_r = np.log(np.maximum(1e-12, 1.0 + rets))
    cs = np.concatenate(([0.0], np.cumsum(log1p_r)))
    win = min(7, n)
    if win >= 1:
        roll_log = cs[win:] - cs[:-win]
        worst_7d = float(math.expm1(float(np.min(roll_log))))

    # Underwater fraction & maximum recovery duration (days from peak to new peak)
    curve = np.concatenate(([float(initial_cash)], np.asarray(navs, dtype=np.float64)))
    peak = curve[0]
    underwater_days = 0
    cur_rec = 0
    max_rec = 0
    for val in curve[1:]:
        if val >= peak - 1e-12:
            peak = val
            cur_rec = 0
        else:
            underwater_days += 1
            cur_rec += 1
            max_rec = max(max_rec, cur_rec)

    return {
        "worst_day": worst_day,
        "daily_es95": daily_es95,
        "worst_loss_streak_days": int(max_len),
        "worst_loss_streak_return": float(worst_streak_ret),
        "worst_rolling_7d_return": float(worst_7d),
        "time_underwater_frac": float(underwater_days / n),
        "max_recovery_days": int(max_rec),
        "days_ge_3_5pct_loss": int(np.sum(rets <= -0.035 + 1e-12)),
        "days_ge_6pct_loss": int(np.sum(rets <= -0.060 + 1e-12)),
        "days_ge_8pct_loss": int(np.sum(rets <= -0.080 + 1e-12)),
        "days_ge_10pct_loss": int(np.sum(rets <= -0.100 + 1e-12)),
    }


def compute_leverage_and_exposure_metrics(
    result: UnifiedReplayResult,
    stats: dict[str, Any],
) -> dict[str, Any]:
    """Compute peak & mean gross leverage, mean deployed capital-time, and risk-time attribution."""
    total_bars = max(1, int(result.bars))
    total_ms = float(total_bars * 300_000)
    # Sum margin_ms across filled trades: margin_ms = sum(|qty| * mark * initial_margin_rate * dt_ms)
    # Since initial_margin_rate = 1 / 10 = 0.10 (10x margin in terms), gross_notional_ms = margin_ms / initial
    gross_notional_over_nav_ms = 0.0
    deployed_risk_ms = 0.0
    total_committed_frac = 0.0
    filled_trades = [tr for tr in result.trades if tr.episode.filled]
    for tr in filled_trades:
        init_rate = float(tr.ticket.path.terms.initial)
        nav_f = float(tr.ticket.nav)
        if init_rate > 0.0 and nav_f > 0.0:
            notional_ms = float(tr.episode.margin_ms) / init_rate
            gross_notional_over_nav_ms += notional_ms / nav_f
        hold_ms = max(0, int(tr.episode.resolution_ms) - int(tr.episode.decision_ms))
        if nav_f > 0.0:
            risk_frac = float(tr.committed) / nav_f
            deployed_risk_ms += risk_frac * hold_ms
            total_committed_frac += risk_frac

    mean_gross_leverage = gross_notional_over_nav_ms / total_ms
    mean_risk_exposure = deployed_risk_ms / total_ms
    peak_gross_leverage = float(stats.get("peak_leverage", 0.0))

    # Decision-level granted & rounded risk sums
    admitted = [d for d in result.decisions if d.get("status") != "BLOCKED"]
    mean_granted_risk = (
        float(np.mean([float(d.get("allocated_risk", 0.0)) for d in admitted])) if admitted else 0.0
    )
    sum_granted_risk = float(sum(float(d.get("allocated_risk", 0.0)) for d in admitted))

    # Simultaneous same-side concentration & cross-asset loss correlation
    sync_counts = [int(d.get("simultaneous", 1)) for d in admitted if d.get("simultaneous")]
    mean_simultaneous = float(np.mean(sync_counts)) if sync_counts else 0.0
    max_simultaneous = int(max(sync_counts)) if sync_counts else 0

    return {
        "peak_gross_leverage": peak_gross_leverage,
        "mean_gross_leverage": float(mean_gross_leverage),
        "mean_risk_exposure_time": float(mean_risk_exposure),
        "sum_committed_risk_frac": float(total_committed_frac),
        "mean_granted_risk": mean_granted_risk,
        "sum_granted_risk": sum_granted_risk,
        "mean_simultaneous_positions": mean_simultaneous,
        "max_simultaneous_positions": max_simultaneous,
    }


def compute_cross_asset_loss_correlation(
    result: UnifiedReplayResult,
) -> dict[str, Any]:
    """Compute daily realized-PnL correlation across BTC/ETH/SOL on overlapping losing/active days."""
    by_day_asset: dict[tuple[int, str], float] = {}
    days_set: set[int] = set()
    for tr in result.trades:
        if not tr.episode.filled or tr.episode.resolution_ms < 0:
            continue
        day_id = int(tr.episode.resolution_ms) // MS_DAY
        days_set.add(day_id)
        key = (day_id, tr.episode.asset)
        nav_f = float(tr.ticket.nav) if tr.ticket.nav > ZERO else 1.0
        by_day_asset[key] = by_day_asset.get(key, 0.0) + float(tr.episode.net_usdt) / nav_f

    if len(days_set) < 3:
        return {"active_settlement_days": len(days_set), "pairwise_corr": {}, "co_loss_days": {}}

    ordered_days = sorted(days_set)
    mat: dict[str, np.ndarray] = {
        a: np.asarray([by_day_asset.get((d, a), 0.0) for d in ordered_days], dtype=np.float64)
        for a in ASSETS
    }
    pair_corr: dict[str, float | None] = {}
    co_loss: dict[str, int] = {}
    for i, a1 in enumerate(ASSETS):
        for a2 in ASSETS[i + 1 :]:
            x, y = mat[a1], mat[a2]
            if float(np.std(x)) > 1e-12 and float(np.std(y)) > 1e-12:
                pair_corr[f"{a1}_{a2}"] = float(np.corrcoef(x, y)[0, 1])
            else:
                pair_corr[f"{a1}_{a2}"] = None
            co_loss[f"{a1}_{a2}"] = int(np.sum((x < -1e-12) & (y < -1e-12)))

    all_three_loss = int(
        np.sum((mat["BTCUSDT"] < -1e-12) & (mat["ETHUSDT"] < -1e-12) & (mat["SOLUSDT"] < -1e-12))
    )
    return {
        "active_settlement_days": len(ordered_days),
        "pairwise_corr": pair_corr,
        "co_loss_days": co_loss,
        "all_three_co_loss_days": all_three_loss,
    }


def compute_corrected_chronological_lbyo(
    curves: list[dict[str, Any]],
) -> dict[str, Any]:
    """Corrected Leave-Best-Year-Out: drop best year's daily returns, recompound chronologically,
    and recalculate true peak-to-trough MaxDD and Return/DD.
    """
    if not curves:
        raise ResearchError("Empty curves in compute_corrected_chronological_lbyo")

    by_year_mult: dict[str, float] = {}
    for row in curves:
        per = period_of_date_str(str(row["date"]))
        by_year_mult[per] = by_year_mult.get(per, 1.0) * max(1e-12, 1.0 + float(row["daily_return"]))

    active_years = sorted(by_year_mult.keys())
    best_year = max(active_years, key=lambda y: by_year_mult[y])
    best_year_return = float(by_year_mult[best_year] - 1.0)

    # Recompound remaining chronological daily returns (setting best-year daily returns to 0)
    nav_series = [1.0]
    rem_daily: list[float] = []
    for row in curves:
        per = period_of_date_str(str(row["date"]))
        if per == best_year:
            continue
        r = float(row["daily_return"])
        rem_daily.append(r)
        nav_series.append(nav_series[-1] * max(1e-12, 1.0 + r))

    nav_arr = np.asarray(nav_series, dtype=np.float64)
    peaks = np.maximum.accumulate(nav_arr)
    dds = 1.0 - nav_arr / np.maximum(1e-12, peaks)
    max_dd = float(np.max(dds)) if len(dds) > 0 else 0.0
    net_ret = float(nav_arr[-1] - 1.0)
    rdd = float(net_ret / max_dd) if max_dd > 1e-12 else None

    return {
        "method": "CHRONOLOGICAL_DAILY_RECOMPOUND_PEAK_TO_TROUGH",
        "best_year": best_year,
        "best_year_return": best_year_return,
        "remaining_years": [y for y in active_years if y != best_year],
        "remaining_days": len(rem_daily),
        "net_return": net_ret,
        "max_dd": max_dd,
        "return_over_dd": rdd,
        "annual_returns": {y: float(m - 1.0) for y, m in by_year_mult.items()},
    }


@contextmanager
def _scoped_initial_cash(initial_cash: Decimal) -> Iterator[None]:
    """Temporarily bind ``s2_v20_port_metrics`` initial balance for non-10k compounding runs."""
    prev_initial = _v20_metrics.INITIAL
    prev_cash = _v20_metrics.CASH
    if initial_cash != prev_initial:
        _v20_metrics.INITIAL = initial_cash
        _v20_metrics.CASH = float(initial_cash)
    try:
        yield
    finally:
        _v20_metrics.INITIAL = prev_initial
        _v20_metrics.CASH = prev_cash


def score_unified_l3(
    result: UnifiedReplayResult,
    tapes: dict[str, Tape5m],
    spec: PortfolioRiskSpec,
    *,
    arm_id: str,
    cost_profile: str,
    effective_sol_exit: str = EFFECTIVE_SOL_EXIT_LABEL,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    """Compute complete L3 scorecard (AC-01/AC-03 compliant) + aligned daily series."""
    port_res = result.to_portfolio_result()
    with _scoped_initial_cash(result.initial_cash):
        base_stats, curves = score_v21(port_res, tapes, spec)
    daily = extract_daily_series(result, curves)
    risk_m = compute_daily_risk_metrics(
        daily["daily_returns"], daily["navs"], float(result.initial_cash)
    )
    lev_m = compute_leverage_and_exposure_metrics(result, base_stats)
    lbyo = compute_corrected_chronological_lbyo(curves)
    xcorr = compute_cross_asset_loss_correlation(result)

    # Annual net returns and active-year breakdown
    annual = base_stats.get("annual", {})
    net_ret = float(base_stats["net_return"])
    max_dd = float(base_stats["max_dd"])
    cum_log_nav = float(np.sum(daily["log_returns"]))

    summary = {
        "arm_id": arm_id,
        "cost_profile": cost_profile,
        "effective_sol_exit_policy": effective_sol_exit,
        "effective_exit_map": dict(EFFECTIVE_PORTFOLIO_EXIT_MAP),
        "insolvent": bool(result.insolvent),
        "insolvency_ms": result.insolvency_ms,
        "initial_cash": float(result.initial_cash),
        "final_nav": float(result.final_nav),
        "net_return": net_ret,
        "cum_log_nav": cum_log_nav,
        "cagr": float(base_stats["cagr"]),
        "max_dd": max_dd,
        "return_over_dd": float(base_stats["return_over_dd"])
        if base_stats.get("return_over_dd") is not None
        else None,
        "sharpe": float(base_stats["sharpe"]) if base_stats.get("sharpe") is not None else None,
        "trades": int(base_stats["trades"]),
        "win_rate": float(base_stats["win_rate"])
        if base_stats.get("win_rate") is not None
        else None,
        "turnover_usdt": float(base_stats["turnover_usdt"]),
        "norm_turnover": float(base_stats["norm_turnover"]),
        "be_cost_bp_side": float(base_stats["be_cost_bp_side"])
        if base_stats.get("be_cost_bp_side") is not None
        else None,
        "gross_usdt": float(base_stats["gross_usdt"]),
        "fees_usdt": float(base_stats["fees_usdt"]),
        "impact_usdt": float(base_stats["impact_usdt"]),
        "funding_usdt": float(base_stats["funding_usdt"]),
        "blocked_count": int(base_stats["blocked"]["count"]),
        "clipped_count": int(base_stats["clipped"]["count"]),
        "admission_breaches": int(base_stats["admission_breaches"]),
        "unresolved": int(base_stats["unresolved"]),
        "mark_gap_trades": int(sum(1 for tr in result.trades if tr.episode.filled and tr.episode.mark_gap_exposed)),
        "daily_risk": risk_m,
        "leverage_exposure": lev_m,
        "corrected_lbyo": lbyo,
        "cross_asset_loss_corr": xcorr,
        "annual": annual,
        "safety_audit": dict(result.safety_audit),
    }
    return summary, curves, daily


def build_matched_origin_r_vectors(
    parent_res: UnifiedReplayResult,
    arm_res: UnifiedReplayResult,
    all_origin_keys: list[tuple[int, str]],
    *,
    min_origin_ms: int | None = None,
) -> tuple[np.ndarray, np.ndarray, list[tuple[int, str]]]:
    """Align parent & arm per-origin normalized net R (including zeros for blocked/unfilled)."""
    keys = [
        k for k in all_origin_keys if (min_origin_ms is None or k[0] >= min_origin_ms)
    ]

    def _to_r_map(res: UnifiedReplayResult) -> dict[tuple[int, str], float]:
        out: dict[tuple[int, str], float] = {}
        for tr in res.trades:
            if not tr.episode.filled:
                continue
            k = (int(tr.episode.decision_ms), str(tr.episode.asset))
            denom = float(tr.committed)
            if denom > 0.0:
                out[k] = float(tr.episode.net_usdt) / denom
        return out

    pmap = _to_r_map(parent_res)
    amap = _to_r_map(arm_res)
    rp = np.asarray([pmap.get(k, 0.0) for k in keys], dtype=np.float64)
    ra = np.asarray([amap.get(k, 0.0) for k in keys], dtype=np.float64)
    return rp, ra, keys


def evaluate_l3_simultaneous_mbb(
    daily_log_deltas: dict[str, np.ndarray],
    dates: list[str],
    *,
    periods_subset: tuple[str, ...] = ALL_PERIODS,
    block_lengths: tuple[int, ...] = MBB_BLOCK_LENGTHS,
    n_resamples: int = MBB_RESAMPLES,
    seed: int = MBB_SEED,
    selectable_names: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Paired 14d & 28d moving-block bootstrap + simultaneous max-|t| on UTC-day log-NAV deltas.

    All contrasts share the identical resampled UTC day-index matrix for each block length.
    Reports cumulative log-NAV growth delta, mean daily log delta, SE, t-stat, pointwise 95% CI,
    simultaneous max-|t| 95% CI, p_sim, active-year counts, ex-best year, ex-best 7d week, and
    2026_stub breakdown.
    """
    all_per = [period_of_date_str(d) for d in dates]
    mask = np.asarray([p in periods_subset for p in all_per], dtype=bool)
    sub_dates = [d for d, m in zip(dates, mask, strict=True) if m]
    sub_per = [p for p, m in zip(all_per, mask, strict=True) if m]
    n_days = len(sub_dates)
    if n_days < 2:
        raise ResearchError(f"Insufficient days ({n_days}) for MBB on periods {periods_subset}")

    names = list(daily_log_deltas.keys())
    sel_names = list(selectable_names) if selectable_names is not None else list(names)

    sliced: dict[str, np.ndarray] = {}
    for name in names:
        arr = np.asarray(daily_log_deltas[name], dtype=np.float64)
        if len(arr) != len(dates):
            raise ResearchError(f"Contrast {name} daily length {len(arr)} != {len(dates)}")
        sliced[name] = arr[mask]

    # Per-contrast slice breakdowns (period, ex-best year, ex-best 7d week, 2026_stub)
    day_ts = np.asarray(
        [int(datetime.fromisoformat(d).replace(tzinfo=UTC).timestamp()) // 86400 for d in sub_dates],
        dtype=np.int64,
    )
    week_ids = day_ts // 7

    slice_stats: dict[str, Any] = {}
    for name in names:
        d_arr = sliced[name]
        by_per: dict[str, Any] = {}
        for p in periods_subset:
            pm = np.asarray([x == p for x in sub_per], dtype=bool)
            cnt = int(np.sum(pm))
            val = float(d_arr[pm].sum()) if cnt > 0 else 0.0
            by_per[p] = {
                "days": cnt,
                "cum_log_delta": val,
                "active_diff_days": int(np.sum(np.abs(d_arr[pm]) > 1e-12)) if cnt > 0 else 0,
            }
        active_pers = [p for p in periods_subset if by_per[p]["days"] > 0]
        years_improved = sum(1 for p in active_pers if by_per[p]["cum_log_delta"] > 1e-12)
        years_active_diff = sum(1 for p in active_pers if by_per[p]["active_diff_days"] > 0)

        best_per = max(active_pers, key=lambda p: by_per[p]["cum_log_delta"])
        ex_best_year_log = float(d_arr.sum() - by_per[best_per]["cum_log_delta"])

        uniq_w, inv_w = np.unique(week_ids, return_inverse=True)
        w_sums = np.bincount(inv_w, weights=d_arr)
        best_w_idx = int(np.argmax(w_sums))
        ex_best_week_log = float(d_arr.sum() - float(w_sums[best_w_idx]))

        slice_stats[name] = {
            "cum_log_delta": float(d_arr.sum()),
            "mean_daily_log_delta": float(d_arr.mean()),
            "active_diff_days": int(np.sum(np.abs(d_arr) > 1e-12)),
            "by_period": by_per,
            "active_periods_count": len(active_pers),
            "years_with_diff": years_active_diff,
            "years_improved": years_improved,
            "ex_best_year": {
                "dropped_period": best_per,
                "dropped_cum_log_delta": by_per[best_per]["cum_log_delta"],
                "remaining_cum_log_delta": ex_best_year_log,
            },
            "ex_best_week": {
                "dropped_week_id": int(uniq_w[best_w_idx]),
                "dropped_cum_log_delta": float(w_sums[best_w_idx]),
                "remaining_cum_log_delta": ex_best_week_log,
            },
            "stub_2026_cum_log_delta": by_per.get("2026_stub", {}).get("cum_log_delta", 0.0),
        }

    by_block: dict[str, Any] = {}
    for blk in block_lengths:
        idx_mat = make_mbb_indices(n_days, blk, n_resamples=n_resamples, seed=seed)
        obs_sum: dict[str, float] = {}
        se_sum: dict[str, float] = {}
        t_obs: dict[str, float | None] = {}
        pw_ci95: dict[str, tuple[float, float]] = {}
        abs_z_sel: list[np.ndarray] = []

        for name in names:
            d_arr = sliced[name]
            tot = float(d_arr.sum())
            boot_sums = d_arr[idx_mat].sum(axis=1)
            se = float(np.std(boot_sums, ddof=1)) if n_resamples > 1 else 0.0
            ci_lo = float(np.quantile(boot_sums, 0.025))
            ci_hi = float(np.quantile(boot_sums, 0.975))

            obs_sum[name] = tot
            se_sum[name] = se
            pw_ci95[name] = (ci_lo, ci_hi)
            if se > 1e-15:
                tv: float | None = float(tot / se)
                z_boot = np.abs(boot_sums - tot) / se
            else:
                tv = 0.0 if abs(tot) <= 1e-15 else None
                z_boot = np.zeros(n_resamples, dtype=np.float64)
            t_obs[name] = tv
            if name in sel_names:
                abs_z_sel.append(z_boot)

        if abs_z_sel:
            max_abs_t = np.max(np.vstack(abs_z_sel), axis=0)
            q95_max_t = float(np.quantile(max_abs_t, 0.95))
        else:
            max_abs_t = np.zeros(n_resamples, dtype=np.float64)
            q95_max_t = 0.0

        contrasts_out: dict[str, Any] = {}
        for name in names:
            tot = obs_sum[name]
            se = se_sum[name]
            tv = t_obs[name]
            sim_lo = float(tot - q95_max_t * se) if se > 1e-15 else tot
            sim_hi = float(tot + q95_max_t * se) if se > 1e-15 else tot
            p_sim = (
                float(np.mean(max_abs_t >= abs(tv)))
                if tv is not None
                else (1.0 if abs(tot) <= 1e-15 else 0.0)
            )
            contrasts_out[name] = {
                "selectable": name in sel_names,
                "cum_log_delta": tot,
                "se_cum_log_delta": se,
                "t_stat": tv,
                "ci95_lo": pw_ci95[name][0],
                "ci95_hi": pw_ci95[name][1],
                "sim_ci95_lo": sim_lo,
                "sim_ci95_hi": sim_hi,
                "p_sim": p_sim,
                "robust_positive_sim": bool(sim_lo > 0.0 and se > 1e-15),
            }

        by_block[f"{blk}d"] = {
            "block_days": int(blk),
            "n_resamples": int(n_resamples),
            "seed": int(seed),
            "n_calendar_days": int(n_days),
            "effective_blocks_calendar": float(n_days / blk),
            "selectable_family": sel_names,
            "q95_max_abs_t": q95_max_t,
            "contrasts": contrasts_out,
        }

    return {
        "periods_subset": list(periods_subset),
        "n_calendar_days": int(n_days),
        "slices": slice_stats,
        "mbb": by_block,
    }


def evaluate_rule_alpha_gates(
    *,
    arm_id: str,
    adv_arm: dict[str, Any],
    adv_parent: dict[str, Any],
    base_arm: dict[str, Any],
    base_parent: dict[str, Any],
    mbb_vs_p: dict[str, Any],
    contrast_vs_p: str,
    mbb_vs_ctrl: dict[str, Any] | None = None,
    contrast_vs_ctrl: str | None = None,
    adv_ctrl: dict[str, Any] | None = None,
    mbb_exp_matched: dict[str, Any] | None = None,
    contrast_exp_matched: str | None = None,
    tail_retention: dict[str, Any],
    years_required: int,
) -> dict[str, Any]:
    """Apply S2_HYBRID_ML_PLAN.md §2 Economic Selection gates for an L3 Rule Alpha arm."""
    sl = mbb_vs_p["slices"][contrast_vs_p]
    b14 = mbb_vs_p["mbb"]["14d"]["contrasts"][contrast_vs_p]
    b28 = mbb_vs_p["mbb"]["28d"]["contrasts"][contrast_vs_p]

    adv_growth_vs_p = bool(sl["cum_log_delta"] > 1e-12)
    arm_rdd = adv_arm["return_over_dd"] or 0.0
    par_rdd = adv_parent["return_over_dd"] or 0.0
    adv_rdd_vs_p = bool(arm_rdd > par_rdd + 1e-12)
    base_agrees = bool(base_arm["cum_log_nav"] - base_parent["cum_log_nav"] > 1e-12)
    years_pass = bool(sl["years_improved"] >= years_required)
    tail_pass = bool(tail_retention["passes_85pct"])
    sim_pos_p = bool(b14["robust_positive_sim"] and b28["robust_positive_sim"])
    ex_best_yr_pos = bool(sl["ex_best_year"]["remaining_cum_log_delta"] > 1e-12)
    ex_best_wk_pos = bool(sl["ex_best_week"]["remaining_cum_log_delta"] > 1e-12)

    adv_growth_vs_ctrl = True
    adv_rdd_vs_ctrl = True
    sim_pos_ctrl = True
    if mbb_vs_ctrl is not None and contrast_vs_ctrl is not None and adv_ctrl is not None:
        sl_c = mbb_vs_ctrl["slices"][contrast_vs_ctrl]
        c14 = mbb_vs_ctrl["mbb"]["14d"]["contrasts"][contrast_vs_ctrl]
        c28 = mbb_vs_ctrl["mbb"]["28d"]["contrasts"][contrast_vs_ctrl]
        adv_growth_vs_ctrl = bool(sl_c["cum_log_delta"] > 1e-12)
        ctrl_rdd = adv_ctrl["return_over_dd"] or 0.0
        adv_rdd_vs_ctrl = bool(arm_rdd > ctrl_rdd + 1e-12)
        sim_pos_ctrl = bool(c14["robust_positive_sim"] and c28["robust_positive_sim"])

    exp_matched_pos = True
    if mbb_exp_matched is not None and contrast_exp_matched is not None:
        exp_matched_pos = bool(
            mbb_exp_matched["slices"][contrast_exp_matched]["cum_log_delta"] > 1e-12
        )

    gates = {
        "adv_growth_beats_P": adv_growth_vs_p,
        "adv_rdd_beats_P": adv_rdd_vs_p,
        "adv_growth_beats_ctrl": adv_growth_vs_ctrl,
        "adv_rdd_beats_ctrl": adv_rdd_vs_ctrl,
        "exposure_matched_growth_positive": exp_matched_pos,
        "base_direction_agrees": base_agrees,
        "years_improved_pass": years_pass,
        "top_decile_retention_ge_85pct": tail_pass,
        "ex_best_year_positive": ex_best_yr_pos,
        "ex_best_week_positive": ex_best_wk_pos,
        "sim_mbb_14d_28d_positive_vs_P": sim_pos_p,
        "sim_mbb_14d_28d_positive_vs_ctrl": sim_pos_ctrl,
    }

    core_directional = (
        adv_growth_vs_p
        and adv_rdd_vs_p
        and adv_growth_vs_ctrl
        and adv_rdd_vs_ctrl
        and base_agrees
        and years_pass
        and tail_pass
        and exp_matched_pos
    )
    if core_directional and sim_pos_p and sim_pos_ctrl and ex_best_yr_pos and ex_best_wk_pos:
        verdict = "ROBUST_DEV_CHALLENGER"
    elif core_directional:
        verdict = "INCONCLUSIVE_EXPLORATORY"
    else:
        verdict = "DROP"

    return {
        "arm_id": arm_id,
        "verdict": verdict,
        "years_improved": int(sl["years_improved"]),
        "years_required": int(years_required),
        "cum_log_delta_vs_P": float(sl["cum_log_delta"]),
        "t14_vs_P": b14["t_stat"],
        "t28_vs_P": b28["t_stat"],
        "sim_ci95_14d_vs_P": [b14["sim_ci95_lo"], b14["sim_ci95_hi"]],
        "sim_ci95_28d_vs_P": [b28["sim_ci95_lo"], b28["sim_ci95_hi"]],
        "p_sim_14d_vs_P": b14["p_sim"],
        "p_sim_28d_vs_P": b28["p_sim"],
        "top_decile_retention": tail_retention["retention_ratio"],
        "gates": gates,
    }


@dataclass
class L3TrialLedger:
    """Append-only exploration_log.jsonl reconciling M_v21 from prior 10 (AC-02)."""

    package_id: str = "PKG-R22-L3-RULE-C2-20261218"
    prior_m_v21: int = int(L3_IMMUTABLE_COUNTERS["M_v21_prior"])
    records: list[dict[str, Any]] = field(default_factory=list)
    charged_families: dict[str, int] = field(default_factory=dict)

    @property
    def m_v21_package_delta(self) -> int:
        return int(sum(self.charged_families.values()))

    @property
    def m_v21_cumulative(self) -> int:
        return self.prior_m_v21 + self.m_v21_package_delta

    def log(
        self,
        *,
        event: str,
        stage: str,
        family_id: str | None,
        variant_id: str,
        charge_if_new_family: bool = False,
        verdict: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        inc = 0
        if charge_if_new_family:
            if not family_id:
                raise ResearchError("charge_if_new_family=True requires family_id")
            if family_id not in self.charged_families:
                self.charged_families[family_id] = 1
                inc = 1
        rec: dict[str, Any] = {
            "seq_pkg": len(self.records) + 1,
            "package": self.package_id,
            "stage": stage,
            "event": event,
            "family_id": family_id,
            "variant_id": variant_id,
            "m_v21_increment": inc,
            "m_v21_pkg_total": self.m_v21_package_delta,
            "m_v21_cumulative": self.m_v21_cumulative,
            "immutable_counters": {
                "M_global": L3_IMMUTABLE_COUNTERS["M_global"],
                "M_2.0": L3_IMMUTABLE_COUNTERS["M_2.0"],
                "r21_wp4_seq": L3_IMMUTABLE_COUNTERS["r21_wp4_seq"],
                "K": L3_IMMUTABLE_COUNTERS["K"],
                "M_v21_prior": self.prior_m_v21,
            },
            "verdict": verdict,
            "details": sanitize_json(details or {}),
        }
        self.records.append(rec)
        return rec

    def summary(self) -> dict[str, Any]:
        return {
            "immutable_counters": dict(L3_IMMUTABLE_COUNTERS),
            "charged_families": dict(self.charged_families),
            "m_v21_package_delta": self.m_v21_package_delta,
            "m_v21_cumulative": self.m_v21_cumulative,
            "within_rule_l3_budget": self.m_v21_package_delta
            <= int(L3_IMMUTABLE_COUNTERS["M_v21_rule_l3_soft_budget"]),
            "within_pre_final_qa_cap": self.m_v21_cumulative
            <= int(L3_IMMUTABLE_COUNTERS["M_v21_pre_final_qa_soft_cap"]),
            "total_log_entries": len(self.records),
        }

    def write_jsonl(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as fh:
            for rec in self.records:
                fh.write(json.dumps(sanitize_json(rec), allow_nan=False, separators=(",", ":")))
                fh.write("\n")


__all__ = [
    "ALL_PERIODS",
    "EFFECTIVE_PORTFOLIO_EXIT_MAP",
    "EFFECTIVE_SOL_EXIT_LABEL",
    "FORWARD_PERIODS",
    "L3_IMMUTABLE_COUNTERS",
    "L3TrialLedger",
    "build_matched_origin_r_vectors",
    "compute_corrected_chronological_lbyo",
    "compute_cross_asset_loss_correlation",
    "compute_daily_risk_metrics",
    "compute_leverage_and_exposure_metrics",
    "evaluate_l3_simultaneous_mbb",
    "evaluate_rule_alpha_gates",
    "extract_daily_series",
    "period_of_date_str",
    "period_of_ms",
    "score_unified_l3",
    "top_decile_tail_retention",
]
