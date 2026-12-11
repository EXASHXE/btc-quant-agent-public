"""Canonical ML-02B Layer 1 validity invariants, Layer 2 six economic gates, and Layer 3 diagnostics."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from statistics import NormalDist
from typing import Any

import numpy as np
import pandas as pd

from ..._common import DAY
from .contracts import (
    CROSS_BLOCK_72H_DISCLOSURE,
    K_DIAGNOSTIC_VARIANTS,
    ML02B_EVIDENCE_LABEL,
    ML02B_REPLAY_CLASS,
    PRIMARY_SYMBOLS,
    PilotDecisionThresholds,
)
from .models import EstimatorFamily
from .replay import DailyMtmPanel, ReplayedTradeOutcome

_EULER_MASCHERONI: float = 0.5772156649015329
_NORM = NormalDist()


# ---------------------------------------------------------------------------
# Drawdowns, Sharpe, Bartlett N_eff, PSR & DSR (Dependence-Aware)
# ---------------------------------------------------------------------------


def compute_max_drawdown_r(cum_equity_r: np.ndarray) -> float:
    """Compute maximum peak-to-trough drawdown in R (non-negative)."""
    if len(cum_equity_r) == 0:
        return 0.0
    curve = np.concatenate([[0.0], np.asarray(cum_equity_r, dtype="float64")])
    peaks = np.maximum.accumulate(curve)
    dd = peaks - curve
    return float(np.max(dd))


def compute_realized_max_dd_r(trades: Sequence[ReplayedTradeOutcome]) -> float:
    """Compute trade-closed realized maximum drawdown in R."""
    if not trades:
        return 0.0
    ordered = sorted(trades, key=lambda t: (t.exit_time_ms, t.event_id))
    cum = np.cumsum([t.net_r for t in ordered], dtype="float64")
    return compute_max_drawdown_r(cum)


def compute_bartlett_n_eff(daily_r: np.ndarray, *, max_lag: int = 14) -> float:
    """Bartlett-kernel effective sample size for autocorrelated daily returns."""
    x = np.asarray(daily_r, dtype="float64")
    n = len(x)
    if n < 3:
        return float(n)
    xc = x - float(np.mean(x))
    var = float(np.dot(xc, xc))
    if var <= 1e-18:
        return float(n)
    l_max = min(max_lag, n - 2)
    denom = 1.0
    for k in range(1, l_max + 1):
        w = 1.0 - float(k) / float(l_max + 1)
        rk = float(np.dot(xc[:-k], xc[k:])) / var
        denom += 2.0 * w * rk
    return float(max(1.0, min(float(n), float(n) / max(denom, 1.0))))


def compute_psr_and_dsr(
    daily_r: np.ndarray,
    *,
    m_primary: int,
    m_conservative: int | None = None,
    cross_trial_sr_std: float | None = None,
) -> dict[str, Any]:
    """Compute daily/annualized Sharpe, Bartlett N_eff, PSR vs 0, and dependence-aware DSR."""
    x = np.asarray(daily_r, dtype="float64")
    n = len(x)
    if n < 3:
        return {
            "n_days": n,
            "bartlett_n_eff_days": float(n),
            "unannualized_daily_sharpe": 0.0,
            "annualized_mtm_sharpe": 0.0,
            "skewness": 0.0,
            "kurtosis": 3.0,
            "psr_vs_zero": 0.5,
            "m_primary": m_primary,
            "m_conservative": m_conservative or (m_primary + K_DIAGNOSTIC_VARIANTS),
            "dsr_primary": None,
            "dsr_conservative": None,
        }
    mu = float(np.mean(x))
    sd = float(np.std(x, ddof=1))
    if sd <= 1e-15:
        return {
            "n_days": n,
            "bartlett_n_eff_days": float(n),
            "unannualized_daily_sharpe": 0.0,
            "annualized_mtm_sharpe": 0.0,
            "skewness": 0.0,
            "kurtosis": 3.0,
            "psr_vs_zero": 0.5,
            "m_primary": m_primary,
            "m_conservative": m_conservative or (m_primary + K_DIAGNOSTIC_VARIANTS),
            "dsr_primary": 0.5,
            "dsr_conservative": 0.5,
        }

    sr_daily = mu / sd
    sr_ann = sr_daily * math.sqrt(365.0)
    z = (x - mu) / sd
    skew = float(np.mean(z**3))
    kurt = float(np.mean(z**4))
    n_eff = compute_bartlett_n_eff(x)

    # Bailey & Lopez de Prado (2014) variance of SR estimator using Bartlett N_eff
    sr_var_factor = max(1.0 - skew * sr_daily + 0.25 * (kurt - 1.0) * (sr_daily**2), 1e-6)
    sr_se = math.sqrt(sr_var_factor / max(n_eff - 1.0, 1.0))
    psr = float(_NORM.cdf(sr_daily / sr_se))

    # Cross-trial variance benchmark: supplied empirical pool std or conservative unit-scale daily proxy
    sigma_sr = (
        float(cross_trial_sr_std)
        if (cross_trial_sr_std is not None and cross_trial_sr_std > 0.0)
        else max(sr_se, 1.0 / math.sqrt(max(n_eff, 2.0)))
    )

    def _sr_star(m_trials: int) -> float:
        m = max(int(m_trials), 2)
        z1 = _NORM.inv_cdf(1.0 - 1.0 / m)
        z2 = _NORM.inv_cdf(1.0 - 1.0 / (m * math.e))
        return sigma_sr * ((1.0 - _EULER_MASCHERONI) * z1 + _EULER_MASCHERONI * z2)

    m_cons = m_conservative if m_conservative is not None else (m_primary + K_DIAGNOSTIC_VARIANTS)
    sr_star_primary = _sr_star(m_primary)
    sr_star_cons = _sr_star(m_cons)
    dsr_primary = float(_NORM.cdf((sr_daily - sr_star_primary) / sr_se))
    dsr_cons = float(_NORM.cdf((sr_daily - sr_star_cons) / sr_se))

    return {
        "n_days": n,
        "bartlett_n_eff_days": round(n_eff, 4),
        "unannualized_daily_sharpe": round(sr_daily, 6),
        "annualized_mtm_sharpe": round(sr_ann, 6),
        "skewness": round(skew, 6),
        "kurtosis": round(kurt, 6),
        "sr_se_bartlett": round(sr_se, 6),
        "psr_vs_zero": round(psr, 6),
        "m_primary": int(m_primary),
        "sr_star_primary": round(sr_star_primary, 6),
        "dsr_primary": round(dsr_primary, 6),
        "m_conservative": int(m_cons),
        "sr_star_conservative": round(sr_star_cons, 6),
        "dsr_conservative": round(dsr_cons, 6),
    }


# ---------------------------------------------------------------------------
# Trade & Portfolio Summary + Block Bootstrap
# ---------------------------------------------------------------------------


def summarize_trades_and_panel(
    trades: Sequence[ReplayedTradeOutcome],
    panel: DailyMtmPanel,
    *,
    m_primary: int,
    m_conservative: int | None = None,
    cross_trial_sr_std: float | None = None,
) -> dict[str, Any]:
    """Summarize trade-level economics and daily MTM Sharpe/DD/PSR/DSR."""
    n = len(trades)
    net_rs = np.asarray([t.net_r for t in trades], dtype="float64") if n > 0 else np.empty(0)
    wins = net_rs[net_rs > 0.0]
    losses = net_rs[net_rs < 0.0]
    sum_r = float(np.sum(net_rs)) if n > 0 else 0.0
    mean_r = float(np.mean(net_rs)) if n > 0 else 0.0
    win_rate = float(len(wins) / n) if n > 0 else 0.0
    gross_win = float(np.sum(wins)) if len(wins) > 0 else 0.0
    gross_loss = abs(float(np.sum(losses))) if len(losses) > 0 else 0.0
    pf = (gross_win / gross_loss) if gross_loss > 1e-12 else (float("inf") if gross_win > 0 else 0.0)
    pf_out = None if math.isinf(pf) else round(pf, 6)

    ambiguous_cnt = sum(1 for t in trades if t.ambiguous_intrabar_tie)
    ambiguous_rate = float(ambiguous_cnt / n) if n > 0 else 0.0
    mark_cnt = sum(t.mark_kline_funding_count for t in trades)
    proxy_cnt = sum(t.proxy_5m_funding_count for t in trades)

    marked_dd = compute_max_drawdown_r(panel.cumulative_equity_r)
    realized_dd = compute_realized_max_dd_r(trades)
    sharpe_stats = compute_psr_and_dsr(
        panel.daily_mtm_r,
        m_primary=m_primary,
        m_conservative=m_conservative,
        cross_trial_sr_std=cross_trial_sr_std,
    )

    return {
        "n_trades": n,
        "n_long": sum(1 for t in trades if t.direction == 1),
        "n_short": sum(1 for t in trades if t.direction == -1),
        "win_rate": round(win_rate, 6),
        "mean_net_r": round(mean_r, 6),
        "sum_net_r": round(sum_r, 6),
        "profit_factor": pf_out,
        "marked_max_dd_r": round(marked_dd, 6),
        "realized_max_dd_r": round(realized_dd, 6),
        "active_position_days": panel.active_position_days,
        "open_at_close_days": panel.open_at_close_days,
        "nonzero_mtm_days": panel.nonzero_mtm_days,
        "mtm_conservation_abs_diff": panel.conservation_abs_diff,
        "mtm_conservation_passed": panel.conservation_passed,
        "ambiguous_tie_count": ambiguous_cnt,
        "ambiguous_tie_rate": round(ambiguous_rate, 6),
        "funding_mark_kline_count": mark_cnt,
        "funding_5m_proxy_count": proxy_cnt,
        **sharpe_stats,
    }


def paired_calendar_block_bootstrap(
    primary_daily_r: np.ndarray,
    comparator_daily_r: np.ndarray,
    *,
    block_days_list: Sequence[int] = (14, 21),
    n_resamples: int = 2000,
    seed: int = 20261209,
) -> dict[str, Any]:
    """Deterministic circular calendar-block bootstrap on paired daily MTM diff d_t = r_ML - r_comp."""
    a = np.asarray(primary_daily_r, dtype="float64")
    b = np.asarray(comparator_daily_r, dtype="float64")
    if len(a) != len(b):
        raise ValueError(f"Mismatched daily series lengths: {len(a)} vs {len(b)}")
    diff = a - b
    n = len(diff)
    obs_mean = float(np.mean(diff)) if n > 0 else 0.0
    obs_sum = float(np.sum(diff)) if n > 0 else 0.0

    results_by_block: dict[str, Any] = {}
    for b_len in block_days_list:
        rng = np.random.default_rng(seed + int(b_len))
        if n == 0:
            results_by_block[f"{b_len}d"] = {
                "block_days": int(b_len),
                "one_sided_p": 1.0,
                "ci80": [0.0, 0.0],
                "ci95": [0.0, 0.0],
            }
            continue
        k_blocks = math.ceil(n / b_len)
        starts = rng.integers(0, n, size=(n_resamples, k_blocks))
        offsets = np.arange(b_len, dtype="int64")[None, None, :]
        idx = (starts[:, :, None] + offsets) % n
        idx_flat = idx.reshape(n_resamples, k_blocks * b_len)[:, :n]
        boot_means = np.mean(diff[idx_flat], axis=1)
        # Centered null distribution for one-sided H0: E[d_t] <= 0
        null_means = boot_means - obs_mean
        p_one_sided = float((1 + np.sum(null_means >= obs_mean)) / (n_resamples + 1))
        results_by_block[f"{b_len}d"] = {
            "block_days": int(b_len),
            "n_resamples": int(n_resamples),
            "boot_mean_r_per_day": round(float(np.mean(boot_means)), 6),
            "boot_std_r_per_day": round(float(np.std(boot_means, ddof=1)), 6),
            "ci80": [
                round(float(np.quantile(boot_means, 0.10)), 6),
                round(float(np.quantile(boot_means, 0.90)), 6),
            ],
            "ci95": [
                round(float(np.quantile(boot_means, 0.025)), 6),
                round(float(np.quantile(boot_means, 0.975)), 6),
            ],
            "one_sided_p": round(p_one_sided, 6),
        }

    return {
        "n_days": n,
        "sum_diff_r": round(obs_sum, 6),
        "mean_diff_r_per_day": round(obs_mean, 6),
        "annualized_diff_r": round(obs_mean * 365.0, 6),
        "blocks": results_by_block,
    }


# ---------------------------------------------------------------------------
# Classifier Calibration, Ranking & Stability Diagnostics (Layer 3)
# ---------------------------------------------------------------------------


def compute_calibration_and_ranking_diagnostics(
    *,
    estimator_family: EstimatorFamily,
    ev_hat: np.ndarray,
    p_hat: np.ndarray | None,
    y_net_r: np.ndarray,
    train_base_rate: float,
) -> dict[str, Any]:
    """Compute OOF Brier/BSS/ECE (strictly classifier-only) + Spearman rank corr + Q4-Q1 spread."""
    y = np.asarray(y_net_r, dtype="float64")
    scores = np.asarray(ev_hat, dtype="float64")
    n = len(y)
    if n < 2:
        spearman = 0.0
        q4_q1 = 0.0
    else:
        r_s = pd.Series(scores).rank(method="average").to_numpy(dtype="float64")
        r_y = pd.Series(y).rank(method="average").to_numpy(dtype="float64")
        if float(np.std(r_s)) <= 1e-12 or float(np.std(r_y)) <= 1e-12:
            spearman = 0.0
        else:
            spearman = float(np.corrcoef(r_s, r_y)[0, 1])
        q_idx = np.argsort(scores, kind="mergesort")
        q_size = max(1, n // 4)
        q1_mean = float(np.mean(y[q_idx[:q_size]]))
        q4_mean = float(np.mean(y[q_idx[-q_size:]]))
        q4_q1 = q4_mean - q1_mean

    if estimator_family != "M_TIER1_ENET_LOGISTIC" or p_hat is None:
        return {
            "oof_brier_score": "NOT_APPLICABLE_CONTINUOUS_RANKER",
            "oof_brier_skill_score": "NOT_APPLICABLE_CONTINUOUS_RANKER",
            "oof_ece_5bin": "NOT_APPLICABLE_CONTINUOUS_RANKER",
            "oof_reliability_slope": "NOT_APPLICABLE_CONTINUOUS_RANKER",
            "oof_spearman_rank_corr": round(spearman, 6),
            "q4_minus_q1_realized_net_r_spread": round(q4_q1, 6),
        }

    p = np.clip(np.asarray(p_hat, dtype="float64"), 1e-7, 1.0 - 1e-7)
    y_bin = (y > 0.0).astype("float64")
    brier = float(np.mean((p - y_bin) ** 2)) if n > 0 else 0.0
    brier_ref = float(np.mean((train_base_rate - y_bin) ** 2)) if n > 0 else 0.0
    bss = (1.0 - brier / brier_ref) if brier_ref > 1e-12 else 0.0

    # 5-bin ECE
    edges = np.linspace(0.0, 1.0, 6)
    ece = 0.0
    if n > 0:
        for i in range(5):
            lo, hi = edges[i], edges[i + 1]
            mask = (p >= lo) & (p <= hi if i == 4 else p < hi)
            cnt = int(np.sum(mask))
            if cnt > 0:
                ece += (cnt / n) * abs(float(np.mean(p[mask])) - float(np.mean(y_bin[mask])))

    if n >= 2 and float(np.std(p)) > 1e-12:
        rel_slope = float(np.cov(p, y_bin, ddof=0)[0, 1] / np.var(p))
    else:
        rel_slope = 0.0

    return {
        "oof_brier_score": round(brier, 6),
        "oof_brier_skill_score": round(bss, 6),
        "oof_ece_5bin": round(ece, 6),
        "oof_reliability_slope": round(rel_slope, 6),
        "oof_spearman_rank_corr": round(spearman, 6),
        "q4_minus_q1_realized_net_r_spread": round(q4_q1, 6),
    }


def compute_outlier_and_slice_diagnostics(
    trades: Sequence[ReplayedTradeOutcome],
    val_fold_by_event_id: Mapping[str, str],
    regime_by_event_id: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute per-fold, 2025-2026, per-symbol, LOSO, per-regime, L1BWO, and L1BO stability."""
    by_fold: dict[str, list[float]] = defaultdict(list)
    by_symbol: dict[str, list[float]] = defaultdict(list)
    by_week: dict[int, list[float]] = defaultdict(list)
    by_regime: dict[str, list[float]] = defaultdict(list)

    for tr in trades:
        fold = val_fold_by_event_id.get(tr.event_id, "UNKNOWN")
        by_fold[fold].append(tr.net_r)
        by_symbol[tr.symbol].append(tr.net_r)
        week_id = tr.entry_open_ms // (7 * DAY)
        by_week[week_id].append(tr.net_r)
        if regime_by_event_id is not None:
            reg = str(regime_by_event_id.get(tr.event_id, "MISSING"))
            by_regime[reg].append(tr.net_r)

    fold_table = {}
    positive_folds = 0
    positive_2025_2026 = 0
    for f_id in ("F1", "F2", "F3", "F4", "F5"):
        vals = by_fold.get(f_id, [])
        s = float(sum(vals))
        m = float(s / len(vals)) if vals else 0.0
        pos = len(vals) > 0 and s > 0.0
        if pos:
            positive_folds += 1
            if f_id in ("F3", "F4", "F5"):
                positive_2025_2026 += 1
        fold_table[f_id] = {"n_trades": len(vals), "sum_net_r": round(s, 6), "mean_net_r": round(m, 6), "positive": pos}

    symbol_table = {}
    positive_symbols = 0
    for sym in PRIMARY_SYMBOLS:
        vals = by_symbol.get(sym, [])
        s = float(sum(vals))
        m = float(s / len(vals)) if vals else 0.0
        pos = len(vals) > 0 and s > 0.0
        if pos:
            positive_symbols += 1
        symbol_table[sym] = {"n_trades": len(vals), "sum_net_r": round(s, 6), "mean_net_r": round(m, 6), "positive": pos}

    loso_table = {}
    for drop_sym in PRIMARY_SYMBOLS:
        rem = [t.net_r for t in trades if t.symbol != drop_sym]
        s = float(sum(rem))
        loso_table[f"excl_{drop_sym}"] = {
            "n_trades": len(rem),
            "sum_net_r": round(s, 6),
            "mean_net_r": round(s / len(rem), 6) if rem else 0.0,
        }

    # L1BWO: remove single best calendar week by sum_net_r
    if by_week:
        best_week = max(by_week, key=lambda w: sum(by_week[w]))
        rem_week_rs = [r for w, rs in by_week.items() if w != best_week for r in rs]
        l1bwo_mean = float(sum(rem_week_rs) / len(rem_week_rs)) if rem_week_rs else 0.0
        l1bwo_sum = float(sum(rem_week_rs))
        best_week_sum = float(sum(by_week[best_week]))
    else:
        best_week = None
        l1bwo_mean = 0.0
        l1bwo_sum = 0.0
        best_week_sum = 0.0

    # L1BO: remove single best trade
    if len(trades) > 1:
        rs = sorted(t.net_r for t in trades)
        rem_ep = rs[:-1]
        l1bo_mean = float(sum(rem_ep) / len(rem_ep))
        l1bo_sum = float(sum(rem_ep))
    else:
        l1bo_mean = 0.0
        l1bo_sum = 0.0

    regime_table = {
        reg: {
            "n_trades": len(vals),
            "sum_net_r": round(float(sum(vals)), 6),
            "mean_net_r": round(float(sum(vals) / len(vals)), 6) if vals else 0.0,
        }
        for reg, vals in sorted(by_regime.items())
    }

    return {
        "folds": fold_table,
        "positive_expanding_val_folds": positive_folds,
        "positive_2025_2026_folds_count": positive_2025_2026,
        "symbols": symbol_table,
        "positive_primary_symbols": positive_symbols,
        "loso": loso_table,
        "regimes": regime_table,
        "l1bwo": {
            "best_week_id": best_week,
            "best_week_sum_r": round(best_week_sum, 6),
            "remaining_sum_r": round(l1bwo_sum, 6),
            "remaining_mean_net_r": round(l1bwo_mean, 6),
        },
        "l1bo": {
            "remaining_sum_r": round(l1bo_sum, 6),
            "remaining_mean_net_r": round(l1bo_mean, 6),
        },
    }


# ---------------------------------------------------------------------------
# Canonical Layer 1 Validity + Layer 2 Six Economic Gates Decision Evaluator
# ---------------------------------------------------------------------------


def evaluate_canonical_pilot_decision(
    *,
    holdout_reads: int,
    identical_raw_pool_parity: bool,
    primary_s1_summary: Mapping[str, Any],
    primary_s2_summary: Mapping[str, Any],
    primary_s5_summary: Mapping[str, Any],
    paired_vs_c0: Mapping[str, Any],
    paired_vs_c1: Mapping[str, Any],
    slice_diagnostics: Mapping[str, Any],
    realized_val_fold_active_blocks: Mapping[str, int],
    primary_daily_r: np.ndarray,
    b2_daily_r: np.ndarray | None = None,
    thresholds: PilotDecisionThresholds | None = None,
) -> dict[str, Any]:
    """Evaluate exact frozen Layer 1 validity invariants and Layer 2 six economic gates (G1..G6)."""
    thr = thresholds or PilotDecisionThresholds()

    folds_ge_10 = sum(
        1 for cnt in realized_val_fold_active_blocks.values()
        if int(cnt) >= thr.min_selected_blocks_per_realized_fold
    )
    mtm_diff = float(primary_s1_summary["mtm_conservation_abs_diff"])
    amb_rate = float(primary_s1_summary["ambiguous_tie_rate"])

    layer_1 = {
        "holdout_reads_zero": int(holdout_reads) <= thr.max_holdout_reads,
        "mtm_conservation_lt_1e12": mtm_diff < thr.mtm_conservation_abs_diff_lt,
        "identical_raw_pool_parity": bool(identical_raw_pool_parity),
        "realized_val_folds_ge_10_blocks": folds_ge_10 >= thr.min_realized_val_folds_ge_10_blocks,
        "ambiguous_tie_rate_le_0_10": amb_rate <= thr.max_ambiguous_tie_rate,
    }
    layer_1_all_pass = all(layer_1.values())

    # G6: 50/50 equal-risk portfolio with Frozen B2 vs standalone B2 MaxDD (fallback <= 15.0R)
    standalone_dd = float(primary_s1_summary["marked_max_dd_r"])
    if b2_daily_r is not None and len(b2_daily_r) == len(primary_daily_r) and float(np.sum(np.abs(b2_daily_r))) > 0.0:
        b2_dd = compute_max_drawdown_r(np.cumsum(b2_daily_r))
        combo_dd = compute_max_drawdown_r(np.cumsum(0.5 * primary_daily_r + 0.5 * b2_daily_r))
        g6_pass = combo_dd <= b2_dd + 1e-12
        g6_detail = {
            "mode": "EQUAL_RISK_50_50_WITH_FROZEN_B2",
            "b2_standalone_max_dd_r": round(b2_dd, 6),
            "combo_50_50_max_dd_r": round(combo_dd, 6),
            "ml_standalone_max_dd_r": round(standalone_dd, 6),
        }
    else:
        g6_pass = standalone_dd <= thr.g6_standalone_max_dd_r_fallback_max
        g6_detail = {
            "mode": "STANDALONE_FALLBACK_LE_15R",
            "b2_standalone_max_dd_r": None,
            "combo_50_50_max_dd_r": None,
            "ml_standalone_max_dd_r": round(standalone_dd, 6),
        }

    p_14d_c0 = float(paired_vs_c0["blocks"]["14d"]["one_sided_p"])
    mean_diff_c0 = float(paired_vs_c0["mean_diff_r_per_day"])
    mean_diff_c1 = float(paired_vs_c1["mean_diff_r_per_day"])

    layer_2_gates = {
        "G1_base_s1_mean_net_r_ge_0_05": (
            float(primary_s1_summary["mean_net_r"]) >= thr.g1_base_s1_mean_net_r_min
            and float(primary_s1_summary["sum_net_r"]) > 0.0
        ),
        "G2_stress_s2_and_s5_positive": (
            float(primary_s2_summary["mean_net_r"]) > thr.g2_s2_mean_net_r_gt
            and float(primary_s5_summary["mean_net_r"]) > thr.g2_s5_mean_net_r_gt
        ),
        "G3_paired_lift_vs_c0_and_boot14d": (
            mean_diff_c0 > thr.g3_diff_c0_mean_gt
            and p_14d_c0 <= thr.g3_diff_c0_boot14d_p_max
        ),
        "G4_paired_lift_vs_c1": mean_diff_c1 > thr.g4_diff_c1_mean_gt,
        "G5_breadth_and_l1bwo": (
            int(slice_diagnostics["positive_expanding_val_folds"]) >= thr.g5_min_positive_val_folds
            and int(slice_diagnostics["positive_primary_symbols"]) >= thr.g5_min_positive_symbols
            and float(slice_diagnostics["l1bwo"]["remaining_mean_net_r"]) > thr.g5_l1bwo_mean_net_r_gt
        ),
        "G6_portfolio_risk_sanity": g6_pass,
    }
    gates_passed = sum(1 for v in layer_2_gates.values() if v)

    if not layer_1_all_pass:
        disposition = "INCONCLUSIVE"
    elif all(layer_2_gates.values()):
        disposition = "PASS_TO_STAGE2B_PROPOSAL"
    else:
        disposition = "FAIL_NO_STRATEGY_CHANGE"

    return {
        "evidence_label": ML02B_EVIDENCE_LABEL,
        "replay_class": ML02B_REPLAY_CLASS,
        "fresh_oos_claimed": False,
        "cross_block_72h_disclosure": dict(CROSS_BLOCK_72H_DISCLOSURE),
        "layer_1_validity_invariants": layer_1,
        "layer_1_all_pass": layer_1_all_pass,
        "layer_2_economic_gates": layer_2_gates,
        "layer_2_gates_passed_count": gates_passed,
        "layer_2_gates_total": len(layer_2_gates),
        "g6_detail": g6_detail,
        "disposition": disposition,
    }


__all__ = [
    "compute_bartlett_n_eff",
    "compute_calibration_and_ranking_diagnostics",
    "compute_max_drawdown_r",
    "compute_outlier_and_slice_diagnostics",
    "compute_psr_and_dsr",
    "compute_realized_max_dd_r",
    "evaluate_canonical_pilot_decision",
    "paired_calendar_block_bootstrap",
    "summarize_trades_and_panel",
]
