"""L1 Scan (0 L2 trials) for FAM-04:
- Sub-axis A: Market-Neutral Majors RV Pairs (ETH/BTC, SOL/BTC, SOL/ETH)
- Sub-axis B: 24-sym Causal PIT Breadth Conditioning on Majors (BTC/ETH/SOL)
Evaluates 1h & 4h decision grids across horizons 12h/24h/72h/168h/336h with exact
k+1 open fills, exact settled funding (mark_klines), Newey-West HAC t-stats,
and 2022/2023/2024 yearly stability.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from quant_research.step4.compute_gate import pinned_thread_env, tier1_light_slot
from quant_research.step4.lanes.common.eval_harness import (
    HOUR_MS,
    FundingLedger,
    assert_causal_alignment,
    causal_asof_join,
)
from quant_research.step4.lanes.w1_l4_rv.majors_panel import (
    EVIDENCE_DIR,
    MAJORS,
    build_and_cache_majors,
)

BREADTH_PARQUET = Path(
    "/root/workspace/quant/evidence/PKG-STEP4-COMMON/breadth_24sym_discovery_1h.parquet"
)
HORIZONS_H: tuple[int, ...] = (12, 24, 72, 168, 336)
EVAL_START_MS = int(pd.Timestamp("2022-01-01T00:00:00Z").value // 10**6)
PAIRS: tuple[tuple[str, str, str], ...] = (
    ("ETH_BTC", "ETHUSDT", "BTCUSDT"),
    ("SOL_BTC", "SOLUSDT", "BTCUSDT"),
    ("SOL_ETH", "SOLUSDT", "ETHUSDT"),
)


def newey_west_tstat(x: np.ndarray, max_lag: int) -> tuple[float, float]:
    """Return (mean, Newey-West Bartlett HAC t-stat) on a 1D array (dropping NaNs)."""
    v = x[np.isfinite(x)]
    n = len(v)
    if n < 30:
        return float(np.mean(v)) if n > 0 else 0.0, 0.0
    mu = float(np.mean(v))
    e = v - mu
    lag = min(max(0, int(max_lag)), n // 4)
    gamma0 = float(np.dot(e, e) / n)
    lrv = gamma0
    for k in range(1, lag + 1):
        w = 1.0 - k / (lag + 1.0)
        gk = float(np.dot(e[k:], e[:-k]) / n)
        lrv += 2.0 * w * gk
    if lrv <= 0.0:
        return mu, 0.0
    se = np.sqrt(lrv / n)
    return mu, float(mu / se)


def compute_exact_forward_returns(
    panel: pd.DataFrame,
    ledger: FundingLedger,
    horizons_h: tuple[int, ...] = HORIZONS_H,
) -> pd.DataFrame:
    """For each bar k (decision_ms = available_ms[k]), compute executable k+1 open -> k+1+H open
    price return AND exact settled funding cashflow (for side=+1 long) over (open_ms[k+1], open_ms[k+1+H]].
    """
    n = len(panel)
    open_ms = panel["open_ms"].to_numpy(dtype="int64")
    opens = panel["perp_open"].to_numpy(dtype="float64")
    out = pd.DataFrame({"open_ms": open_ms, "decision_ms": panel["available_ms"].to_numpy(dtype="int64")})

    # Precompute cumulative settled funding rate*mark_price / 1.0 is path-dependent on entry_price,
    # so vectorize using searchsorted on funding times & cumulative sum of rate*mark_price!
    # Wait: for constant quantity Q = 1 / entry_price, sum_{t in (entry, exit]} (mark_t / entry_price) * rate_t
    # = (1 / entry_price) * sum_{t in (entry, exit]} (mark_t * rate_t)!
    # That's EXACT and O(N log M) vectorized!
    f_times = ledger.times
    f_rates = ledger.rates
    f_marks = np.where(np.isfinite(ledger.marks) & (ledger.marks > 0.0), ledger.marks, np.nan)
    # Fallback mark if any single early settlement had null mark (e.g. 2021-12-01 00:00:00)
    if len(f_marks) > 0 and np.isnan(f_marks).any():
        # fill with nearest bar open
        idx_m = np.clip(np.searchsorted(open_ms, f_times, side="right") - 1, 0, n - 1)
        f_marks = np.where(np.isnan(f_marks), opens[idx_m], f_marks)
    rm_cum = np.concatenate(([0.0], np.cumsum(f_rates * f_marks)))

    # Entry at bar k+1 open
    entry_idx = np.arange(n) + 1
    valid_entry = entry_idx < n
    entry_ms = np.where(valid_entry, open_ms[np.minimum(entry_idx, n - 1)], 0)
    entry_px = np.where(valid_entry, opens[np.minimum(entry_idx, n - 1)], np.nan)
    lo_f = np.searchsorted(f_times, entry_ms, side="right")

    for h in horizons_h:
        exit_idx = entry_idx + h
        valid = exit_idx < n
        ex_idx_safe = np.minimum(exit_idx, n - 1)
        exit_ms = open_ms[ex_idx_safe]
        exit_px = opens[ex_idx_safe]
        # Verify exact bar spacing (no huge data gap)
        exact_gap = valid & ((exit_ms - entry_ms) == h * HOUR_MS)

        price_ret = np.where(exact_gap, (exit_px - entry_px) / entry_px, np.nan)
        hi_f = np.searchsorted(f_times, exit_ms, side="right")
        # Long funding cashflow = -(sum rate*mark) / entry_px
        fund_long = np.where(exact_gap, -(rm_cum[hi_f] - rm_cum[lo_f]) / entry_px, np.nan)
        out[f"fwd_price_{h}h"] = price_ret
        out[f"fwd_fund_long_{h}h"] = fund_long
        out[f"fwd_total_long_{h}h"] = price_ret + fund_long
    return out


def causal_zscore(s: pd.Series, window: int = 720, min_periods: int = 168) -> pd.Series:
    """Strictly causal rolling z-score."""
    mu = s.rolling(window, min_periods=min_periods).mean()
    sd = s.rolling(window, min_periods=min_periods).std()
    return (s - mu) / sd.replace(0.0, np.nan)


def evaluate_signal_grid(
    sig_series: pd.Series,
    fwd_ret: pd.Series,
    years: np.ndarray,
    horizon_h: int,
    *,
    bar_step_h: int = 1,
    z_window_bars: int = 720,
    z_thresh: float = 1.25,
    rt_cost_bp: float = 20.0,
) -> dict[str, Any]:
    """Evaluate a causal signal against executable forward returns (net of funding, before fees).

    Reports:
    - Non-overlapping + Newey-West HAC t-stat on signed position `pos = +1 (z>thr), -1 (z<-thr), 0 else`
    - Best direction (momentum +1 vs contrarian -1) chosen ONLY for diagnostic summary, with BOTH raw
      high-z and low-z bucket means & yearly consistency reported transparently.
    """
    z = causal_zscore(sig_series, window=z_window_bars, min_periods=max(48, z_window_bars // 4))
    zv = z.to_numpy(dtype="float64")
    rv = fwd_ret.to_numpy(dtype="float64")
    valid = np.isfinite(zv) & np.isfinite(rv)
    if valid.sum() < 200:
        return {"valid_n": int(valid.sum()), "skip": True}

    hi_mask = valid & (zv >= z_thresh)
    lo_mask = valid & (zv <= -z_thresh)
    n_hi = int(hi_mask.sum())
    n_lo = int(lo_mask.sum())
    if n_hi < 30 or n_lo < 30:
        return {"valid_n": int(valid.sum()), "n_hi": n_hi, "n_lo": n_lo, "skip": True}

    lag_bars = max(1, horizon_h // bar_step_h)
    hi_mu, hi_t = newey_west_tstat(rv[hi_mask], max_lag=lag_bars)
    lo_mu, lo_t = newey_west_tstat(rv[lo_mask], max_lag=lag_bars)

    # Signed directional series: +1 when z>=thr, -1 when z<=-thr (active bars only)
    active = hi_mask | lo_mask
    pos_mom = np.where(hi_mask, 1.0, np.where(lo_mask, -1.0, 0.0))
    # Active-bar return series (momentum orientation)
    act_ret_mom = pos_mom[active] * rv[active]
    mom_mu, mom_t = newey_west_tstat(act_ret_mom, max_lag=lag_bars)

    # Also compute non-overlapping subsample mean & t-stat (stride = lag_bars on full index)
    stride_idx = np.arange(0, len(rv), lag_bars)
    s_pos = pos_mom[stride_idx]
    s_rv = rv[stride_idx]
    s_act = (s_pos != 0) & np.isfinite(s_rv)
    nonov_n = int(s_act.sum())
    if nonov_n >= 10:
        nonov_rets = s_pos[s_act] * s_rv[s_act]
        nonov_mu = float(np.mean(nonov_rets))
        nonov_sd = float(np.std(nonov_rets, ddof=1))
        nonov_t = float(nonov_mu / (nonov_sd / np.sqrt(nonov_n))) if nonov_sd > 0 else 0.0
    else:
        nonov_mu, nonov_t = 0.0, 0.0

    # Orientation: +1 if mom_mu >= 0 else -1 (reversal)
    orient = 1 if mom_mu >= 0 else -1
    best_gross_bp = float(abs(mom_mu) * 1e4)
    best_net_bp = best_gross_bp - rt_cost_bp
    best_hac_t = float(orient * mom_t)
    best_nonov_t = float(orient * nonov_t)

    # Yearly breakdown under `orient`
    by_year: dict[str, dict[str, Any]] = {}
    pos_years = 0
    pos_net_years = 0
    for yr in (2022, 2023, 2024):
        ym = active & (years == yr)
        cnt = int(ym.sum())
        if cnt > 0:
            y_rets = orient * pos_mom[ym] * rv[ym]
            y_bp = float(np.mean(y_rets) * 1e4)
            by_year[str(yr)] = {"n": cnt, "gross_bp": round(y_bp, 2), "net_bp": round(y_bp - rt_cost_bp, 2)}
            if y_bp > 0:
                pos_years += 1
            if y_bp > rt_cost_bp:
                pos_net_years += 1
        else:
            by_year[str(yr)] = {"n": 0, "gross_bp": 0.0, "net_bp": -rt_cost_bp}

    # Long-only and short-only under `orient`
    long_m = hi_mask if orient == 1 else lo_mask
    short_m = lo_mask if orient == 1 else hi_mask
    long_bp = float(np.mean(rv[long_m]) * 1e4) if long_m.any() else 0.0
    short_bp = float(np.mean(-rv[short_m]) * 1e4) if short_m.any() else 0.0

    return {
        "skip": False,
        "valid_n": int(valid.sum()),
        "n_hi": n_hi,
        "n_lo": n_lo,
        "active_frac": round(float(active.sum() / valid.sum()), 4),
        "orient": "MOM(+1)" if orient == 1 else "REV(-1)",
        "hi_z_bp": round(hi_mu * 1e4, 2),
        "hi_z_hac_t": round(hi_t, 2),
        "lo_z_bp": round(lo_mu * 1e4, 2),
        "lo_z_hac_t": round(lo_t, 2),
        "best_gross_bp": round(best_gross_bp, 2),
        "best_net_bp": round(best_net_bp, 2),
        "best_hac_t": round(best_hac_t, 2),
        "nonov_n": nonov_n,
        "nonov_bp": round(orient * nonov_mu * 1e4, 2),
        "nonov_t": round(best_nonov_t, 2),
        "long_gross_bp": round(long_bp, 2),
        "short_gross_bp": round(short_bp, 2),
        "pos_years": pos_years,
        "pos_net_years": pos_net_years,
        "by_year": by_year,
    }


def run_subaxis_a(
    panels: dict[str, pd.DataFrame],
    fwd_map: dict[str, pd.DataFrame],
) -> list[dict[str, Any]]:
    """L1 Scan for Sub-axis A: Market-Neutral RV Pairs (ETH/BTC, SOL/BTC, SOL/ETH)."""
    results: list[dict[str, Any]] = []
    for pair_name, sym_a, sym_b in PAIRS:
        pa = panels[sym_a].copy()
        pb = panels[sym_b].copy()
        fa = fwd_map[sym_a]
        fb = fwd_map[sym_b]

        fa_ren = fa.rename(columns={c: f"{c}_a" for c in fa.columns if c.startswith("fwd_")})
        fb_ren = fb.rename(columns={c: f"{c}_b" for c in fb.columns if c.startswith("fwd_")})
        df = pa.merge(pb, on=["open_ms", "available_ms"], suffixes=("_a", "_b"))
        df = df.merge(fa_ren.drop(columns=["decision_ms"]), on="open_ms")
        df = df.merge(fb_ren.drop(columns=["decision_ms"]), on="open_ms")

        # Causal rolling 336h beta of log_ret_1h_a on log_ret_1h_b
        cov_ab = df["log_ret_1h_a"].rolling(336, min_periods=168).cov(df["log_ret_1h_b"])
        var_b = df["log_ret_1h_b"].rolling(336, min_periods=168).var()
        beta_ab = (cov_ab / var_b.replace(0.0, np.nan)).clip(0.5, 2.5)
        df["beta_ab"] = beta_ab

        # Pair signals (all strictly causal at available_ms)
        sig_dict: dict[str, pd.Series] = {
            "rv_fund_24h": df["fund_sum_24h_a"] - df["fund_sum_24h_b"],
            "rv_fund_72h": df["fund_sum_72h_a"] - df["fund_sum_72h_b"],
            "rv_fund_168h": df["fund_sum_168h_a"] - df["fund_sum_168h_b"],
            "rv_prem_24h": df["prem_mean_24h_a"] - df["prem_mean_24h_b"],
            "rv_prem_72h": df["prem_mean_72h_a"] - df["prem_mean_72h_b"],
            "rv_oi_chg_24h": df["oi_chg_24h_a"].clip(-0.5, 0.5) - df["oi_chg_24h_b"].clip(-0.5, 0.5),
            "rv_oi_chg_72h": df["oi_chg_72h_a"].clip(-0.5, 0.5) - df["oi_chg_72h_b"].clip(-0.5, 0.5),
            "rv_global_ls": df["log_global_ls_a"] - df["log_global_ls_b"],
            "rv_top_ls": df["log_top_ls_a"] - df["log_top_ls_b"],
            "rv_spot_perp_cvd_24h": df["spot_minus_perp_cvd_24h_a"] - df["spot_minus_perp_cvd_24h_b"],
            "rv_spot_perp_cvd_72h": df["spot_minus_perp_cvd_72h_a"] - df["spot_minus_perp_cvd_72h_b"],
            "rv_spot_cvd_72h": df["spot_cvd_72h_a"] - df["spot_cvd_72h_b"],
            "rv_spot_share_72h": df["spot_share_72h_a"] - df["spot_share_72h_b"],
        }
        # Relative momentum & beta-adjusted residual momentum
        for w in (24, 72, 168, 336):
            ra = df["perp_close_a"] / df["perp_close_a"].shift(w) - 1.0
            rb = df["perp_close_b"] / df["perp_close_b"].shift(w) - 1.0
            sig_dict[f"rv_mom_{w}h"] = ra - rb
            sig_dict[f"rv_resid_mom_{w}h"] = ra - df["beta_ab"] * rb

        # Filter evaluation period >= 2022-01-01 (2021-12 is causal warmup)
        eval_mask = df["open_ms"] >= EVAL_START_MS
        df_eval = df.loc[eval_mask].reset_index(drop=True)
        years_1h = pd.to_datetime(df_eval["open_ms"], unit="ms", utc=True).dt.year.to_numpy(dtype="int64")

        for grid_label, step_h in (("1h", 1), ("4h", 4)):
            idx = np.arange(0, len(df_eval), step_h)
            sub = df_eval.iloc[idx].reset_index(drop=True)
            yrs = years_1h[idx]
            z_win = 720 // step_h  # 30 days

            for sig_name, full_s in sig_dict.items():
                s_eval = full_s.loc[eval_mask].reset_index(drop=True).iloc[idx].reset_index(drop=True)
                for h in HORIZONS_H:
                    # 0.5/0.5 gross=1.0x portfolio total return (price + exact funding on both legs)
                    # Note: side=+1 => +0.5 long A, -0.5 short B.
                    # Long A funding = fwd_fund_long_A; Short B funding = -fwd_fund_long_B.
                    port_ret = 0.5 * (
                        sub[f"fwd_total_long_{h}h_a"] - sub[f"fwd_total_long_{h}h_b"]
                    )
                    # RT cost on 1.0x gross notional (0.5/leg * 2 legs * 10bp/side * 2 sides) = 20bp
                    # (equivalently 40bp on 1:1 raw spread ret_A - ret_B)
                    res = evaluate_signal_grid(
                        s_eval,
                        port_ret,
                        yrs,
                        horizon_h=h,
                        bar_step_h=step_h,
                        z_window_bars=z_win,
                        z_thresh=1.25,
                        rt_cost_bp=20.0,
                    )
                    if res.get("skip"):
                        continue
                    res.update(
                        {
                            "axis": "A_RV",
                            "target": pair_name,
                            "grid": grid_label,
                            "signal": sig_name,
                            "horizon_h": h,
                            "spread_1to1_gross_bp": round(res["best_gross_bp"] * 2.0, 2),
                            "spread_1to1_net_bp": round(res["best_gross_bp"] * 2.0 - 40.0, 2),
                        }
                    )
                    results.append(res)
    return results


def run_subaxis_b(
    panels: dict[str, pd.DataFrame],
    fwd_map: dict[str, pd.DataFrame],
    breadth: pd.DataFrame,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """L1 Scan for Sub-axis B:
    1) Direct 24-sym breadth signals -> Majors (BTC, ETH, SOL)
    2) Breadth-conditioned major trend / dynamic abstention (2x2 regime conditioning)
    """
    direct_results: list[dict[str, Any]] = []
    cond_results: list[dict[str, Any]] = []

    btc = panels["BTCUSDT"][["open_ms", "available_ms", "perp_close"]].copy()
    btc["btc_ret_24h"] = btc["perp_close"].pct_change(24)
    btc["btc_ret_72h"] = btc["perp_close"].pct_change(72)

    # Causally join breadth onto BTC grid to build derived breadth features
    b_join = causal_asof_join(
        btc.rename(columns={"available_ms": "decision_ms"}),
        breadth,
        decision_col="decision_ms",
        feature_avail_col="available_ms",
        tolerance_ms=HOUR_MS,
        label="breadth_24sym",
        allow_null_feature=True,
    )
    assert_causal_alignment(b_join["feature_available_ms"], b_join["decision_ms"], label="breadth_24sym")

    b_feats = pd.DataFrame({"open_ms": b_join["open_ms"], "decision_ms": b_join["decision_ms"]})
    b_feats["b_pct_pos_4h"] = b_join["pct_pos_ret_4h"]
    b_feats["b_pct_pos_24h"] = b_join["pct_pos_ret_24h"]
    b_feats["b_pct_pos_72h"] = b_join["pct_pos_ret_72h"]
    b_feats["b_median_ret_24h"] = b_join["median_ret_24h"]
    b_feats["b_ret_disp_24h"] = b_join["ret_dispersion_24h"]
    b_feats["b_alt_minus_btc_24h"] = b_join["median_ret_24h"] - b_join["btc_ret_24h"]
    b_feats["b_alt_minus_btc_72h_ma"] = b_feats["b_alt_minus_btc_24h"].rolling(72, min_periods=24).mean()
    b_feats["b_med_fund"] = b_join["median_funding_rate"]
    b_feats["b_med_fund_72h"] = b_join["median_funding_rate"].rolling(72, min_periods=24).mean()
    b_feats["b_med_fund_168h"] = b_join["median_funding_rate"].rolling(168, min_periods=48).mean()
    b_feats["b_fund_disp"] = b_join["funding_dispersion"]
    b_feats["b_ext_pos_fund"] = b_join["pct_extreme_pos_funding"]
    b_feats["b_ext_neg_fund"] = b_join["pct_extreme_neg_funding"]
    b_feats["b_fund_net_ext"] = b_join["pct_extreme_pos_funding"] - b_join["pct_extreme_neg_funding"]
    # Clip OI glitch on 2022-03-07 (-1.0)
    b_feats["b_med_oi_24h"] = b_join["median_oi_chg_24h"].clip(-0.3, 0.3)
    b_feats["b_med_oi_72h_ma"] = b_feats["b_med_oi_24h"].rolling(72, min_periods=24).mean()
    b_feats["b_pct_oi_exp"] = b_join["pct_oi_expanding_24h"]
    b_feats["b_med_cvd_diff_24h"] = b_join["median_perp_spot_cvd_diff_24h"]
    b_feats["b_med_cvd_diff_72h"] = b_join["median_perp_spot_cvd_diff_24h"].rolling(72, min_periods=24).mean()
    # Composite altcoin crowding index: z(med_fund) + z(pct_oi_exp) + z(perp_minus_spot_cvd)
    z_f = causal_zscore(b_feats["b_med_fund_72h"], 720, 168)
    z_o = causal_zscore(b_feats["b_pct_oi_exp"], 720, 168)
    z_c = causal_zscore(b_feats["b_med_cvd_diff_24h"], 720, 168)
    b_feats["b_crowd_comp"] = (z_f + z_o + z_c) / 3.0

    sig_cols = [c for c in b_feats.columns if c.startswith("b_")]

    for sym in MAJORS:
        p = panels[sym]
        f = fwd_map[sym]
        df = p[["open_ms", "available_ms", "perp_close"]].merge(
            f.drop(columns=["decision_ms"]), on="open_ms"
        )
        df = df.merge(b_feats.drop(columns=["decision_ms"]), on="open_ms")
        df["sym_ret_72h"] = df["perp_close"].pct_change(72)
        df["sym_ret_168h"] = df["perp_close"].pct_change(168)

        eval_mask = df["open_ms"] >= EVAL_START_MS
        df_eval = df.loc[eval_mask].reset_index(drop=True)
        years_1h = pd.to_datetime(df_eval["open_ms"], unit="ms", utc=True).dt.year.to_numpy(dtype="int64")

        # 1) Direct breadth signals
        for grid_label, step_h in (("1h", 1), ("4h", 4)):
            idx = np.arange(0, len(df_eval), step_h)
            sub = df_eval.iloc[idx].reset_index(drop=True)
            yrs = years_1h[idx]
            z_win = 720 // step_h

            for col in sig_cols:
                for h in HORIZONS_H:
                    res = evaluate_signal_grid(
                        sub[col],
                        sub[f"fwd_total_long_{h}h"],
                        yrs,
                        horizon_h=h,
                        bar_step_h=step_h,
                        z_window_bars=z_win,
                        z_thresh=1.25,
                        rt_cost_bp=20.0,
                    )
                    if res.get("skip"):
                        continue
                    res.update(
                        {
                            "axis": "B_BREADTH_DIRECT",
                            "target": sym,
                            "grid": grid_label,
                            "signal": col,
                            "horizon_h": h,
                        }
                    )
                    direct_results.append(res)

        # 2) Conditioning tests on 4h grid (clean causal trend + breadth gate / abstention)
        idx4 = np.arange(0, len(df_eval), 4)
        sub4 = df_eval.iloc[idx4].reset_index(drop=True)
        yrs4 = years_1h[idx4]
        cond_gates: dict[str, tuple[pd.Series, str]] = {
            "healthy_spot_breadth": (causal_zscore(sub4["b_med_cvd_diff_72h"], 180, 48) < 0.0, "perp_cvd < spot_cvd"),
            "non_crowded_funding": (sub4["b_ext_pos_fund"] < 0.10, "ext_pos_fund < 10%"),
            "broad_thrust_72h": (sub4["b_pct_pos_72h"] >= 0.65, "pct_pos_72h >= 65%"),
            "low_dispersion": (causal_zscore(sub4["b_ret_disp_24h"], 180, 48) < 0.5, "disp_z < 0.5"),
            "alt_leading_btc": (sub4["b_alt_minus_btc_72h_ma"] > 0.0, "alt_minus_btc_72h > 0"),
            "btc_leading_alt": (sub4["b_alt_minus_btc_72h_ma"] < 0.0, "alt_minus_btc_72h < 0"),
            "not_extreme_crowd": (causal_zscore(sub4["b_crowd_comp"], 180, 48) < 1.0, "crowd_comp_z < 1.0"),
        }
        for trend_col in ("sym_ret_72h", "sym_ret_168h"):
            trend_up = sub4[trend_col] > 0.0
            trend_dn = sub4[trend_col] < 0.0
            for h in (24, 72, 168, 336):
                rv = sub4[f"fwd_total_long_{h}h"].to_numpy(dtype="float64")
                lag = max(1, h // 4)
                # Baseline unconditional long-in-uptrend and short-in-downtrend
                base_up_m = trend_up.to_numpy() & np.isfinite(rv)
                base_dn_m = trend_dn.to_numpy() & np.isfinite(rv)
                base_up_bp = float(np.mean(rv[base_up_m]) * 1e4) if base_up_m.any() else 0.0
                base_dn_bp = float(np.mean(-rv[base_dn_m]) * 1e4) if base_dn_m.any() else 0.0

                for gname, (gmask, gdesc) in cond_gates.items():
                    gm = gmask.fillna(False).to_numpy(dtype=bool)
                    # Long when trend_up & gate
                    m_long = base_up_m & gm
                    if m_long.sum() >= 40:
                        mu_l, t_l = newey_west_tstat(rv[m_long], max_lag=lag)
                        yr_pos = sum(
                            1
                            for yr in (2022, 2023, 2024)
                            if (m_long & (yrs4 == yr)).any()
                            and float(np.mean(rv[m_long & (yrs4 == yr)])) * 1e4 > 20.0
                        )
                        yr_gr_pos = sum(
                            1
                            for yr in (2022, 2023, 2024)
                            if (m_long & (yrs4 == yr)).any()
                            and float(np.mean(rv[m_long & (yrs4 == yr)])) > 0.0
                        )
                        cond_results.append(
                            {
                                "axis": "B_COND_LONG",
                                "target": sym,
                                "trend": trend_col,
                                "gate": gname,
                                "gate_desc": gdesc,
                                "horizon_h": h,
                                "n": int(m_long.sum()),
                                "base_bp": round(base_up_bp, 2),
                                "cond_gross_bp": round(mu_l * 1e4, 2),
                                "lift_bp": round(mu_l * 1e4 - base_up_bp, 2),
                                "net_bp": round(mu_l * 1e4 - 20.0, 2),
                                "hac_t": round(t_l, 2),
                                "pos_years": yr_gr_pos,
                                "pos_net_years": yr_pos,
                                "by_year": {
                                    str(yr): round(float(np.mean(rv[m_long & (yrs4 == yr)])) * 1e4, 2)
                                    if (m_long & (yrs4 == yr)).any()
                                    else 0.0
                                    for yr in (2022, 2023, 2024)
                                },
                            }
                        )
                    # Short when trend_dn & ~gate (or trend_dn & gate)
                    m_short = base_dn_m & (~gm)
                    if m_short.sum() >= 40:
                        mu_s, t_s = newey_west_tstat(-rv[m_short], max_lag=lag)
                        yr_pos = sum(
                            1
                            for yr in (2022, 2023, 2024)
                            if (m_short & (yrs4 == yr)).any()
                            and float(np.mean(-rv[m_short & (yrs4 == yr)])) * 1e4 > 20.0
                        )
                        yr_gr_pos = sum(
                            1
                            for yr in (2022, 2023, 2024)
                            if (m_short & (yrs4 == yr)).any()
                            and float(np.mean(-rv[m_short & (yrs4 == yr)])) > 0.0
                        )
                        cond_results.append(
                            {
                                "axis": "B_COND_SHORT",
                                "target": sym,
                                "trend": trend_col,
                                "gate": f"NOT_{gname}",
                                "gate_desc": f"NOT({gdesc})",
                                "horizon_h": h,
                                "n": int(m_short.sum()),
                                "base_bp": round(base_dn_bp, 2),
                                "cond_gross_bp": round(mu_s * 1e4, 2),
                                "lift_bp": round(mu_s * 1e4 - base_dn_bp, 2),
                                "net_bp": round(mu_s * 1e4 - 20.0, 2),
                                "hac_t": round(t_s, 2),
                                "pos_years": yr_gr_pos,
                                "pos_net_years": yr_pos,
                                "by_year": {
                                    str(yr): round(float(np.mean(-rv[m_short & (yrs4 == yr)])) * 1e4, 2)
                                    if (m_short & (yrs4 == yr)).any()
                                    else 0.0
                                    for yr in (2022, 2023, 2024)
                                },
                            }
                        )

    return direct_results, cond_results


def main() -> None:
    with tier1_light_slot(requested_workers=2, timeout_s=300.0), pinned_thread_env(1):
        panels, fundings = build_and_cache_majors(force=False)
        breadth = pd.read_parquet(BREADTH_PARQUET)

        fwd_map: dict[str, pd.DataFrame] = {}
        for sym in MAJORS:
            ledger = FundingLedger(fundings[sym])
            fwd_map[sym] = compute_exact_forward_returns(panels[sym], ledger, HORIZONS_H)

        res_a = run_subaxis_a(panels, fwd_map)
        res_b_dir, res_b_cond = run_subaxis_b(panels, fwd_map, breadth)

    out_path = EVIDENCE_DIR / "l1_scan_results.json"
    payload = {
        "eval_start_utc": "2022-01-01T00:00:00Z",
        "eval_end_utc": "2024-12-31T23:00:00Z",
        "subaxis_a_count": len(res_a),
        "subaxis_b_direct_count": len(res_b_dir),
        "subaxis_b_cond_count": len(res_b_cond),
        "subaxis_a": res_a,
        "subaxis_b_direct": res_b_dir,
        "subaxis_b_cond": res_b_cond,
    }
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    # Print crisp top tables for inspection
    def _print_top(title: str, rows: list[dict[str, Any]], key: str = "best_hac_t", top_n: int = 20) -> None:
        print(f"\n=== {title} (total={len(rows)}) ===")
        filt = [r for r in rows if r.get("grid", "4h") == "4h"]
        ranked = sorted(filt, key=lambda r: (r.get("pos_net_years", 0), r.get(key, 0.0)), reverse=True)
        for r in ranked[:top_n]:
            yr = r["by_year"]
            if "signal" in r:
                y_str = f"22:{yr['2022']['gross_bp']:+.0f} 23:{yr['2023']['gross_bp']:+.0f} 24:{yr['2024']['gross_bp']:+.0f}"
                print(
                    f"{r['target']:7s} | {r['signal']:22s} | {r['horizon_h']:3d}h | {r['orient']} | "
                    f"gr={r['best_gross_bp']:+6.1f}bp net={r['best_net_bp']:+6.1f}bp | "
                    f"HAC_t={r['best_hac_t']:+5.2f} nonov_t={r['nonov_t']:+5.2f}(n={r['nonov_n']:2d}) | "
                    f"L={r['long_gross_bp']:+5.0f} S={r['short_gross_bp']:+5.0f} | "
                    f"yr+={r['pos_years']}/3 net+={r['pos_net_years']}/3 [{y_str}]"
                )
            else:
                y_str = f"22:{yr['2022']:+.0f} 23:{yr['2023']:+.0f} 24:{yr['2024']:+.0f}"
                print(
                    f"{r['axis']:12s} {r['target']:7s} | {r['trend']:11s} & {r['gate']:22s} | {r['horizon_h']:3d}h | "
                    f"n={r['n']:4d} | base={r['base_bp']:+6.1f} cond={r['cond_gross_bp']:+6.1f} "
                    f"lift={r['lift_bp']:+6.1f} net={r['net_bp']:+6.1f} | HAC_t={r['hac_t']:+5.2f} | "
                    f"yr+={r['pos_years']}/3 net+={r['pos_net_years']}/3 [{y_str}]"
                )

    _print_top("SUB-AXIS A (MAJORS RV PAIRS, 4h grid, 0.5/0.5=1.0x notional vs 20bp RT)", res_a, "best_hac_t", 25)
    _print_top("SUB-AXIS B DIRECT (24-SYM BREADTH -> MAJORS, 4h grid vs 20bp RT)", res_b_dir, "best_hac_t", 25)
    _print_top("SUB-AXIS B CONDITIONAL (TREND x BREADTH GATE, 4h grid vs 20bp RT)", res_b_cond, "hac_t", 25)


if __name__ == "__main__":
    main()
