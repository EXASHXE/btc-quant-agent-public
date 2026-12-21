"""L1 Scientific Scan (0 L2 trials) for FAM-03 / W1-L3 Perp-Spot Flow.

Tests 6 distinct economic sub-hypotheses across BTCUSDT, ETHUSDT, SOLUSDT on 1h & 4h bars:
- H1: Perp-vs-Spot CVD Divergence (normalized spot CVD minus perp CVD, raw & rolling-z)
- H2: Price-vs-CVD Absorption Asymmetry (return residual vs taker flow; asymmetric bid/ask absorption)
- H3: Perp/Spot Quote-Volume Share Regime Shifts (directional frenzy exhaustion + trend conditioning)
- H4: Average Trade-Size & Aggression Intensity (whale-weighted flow & spot-vs-perp size divergence)
- H5: Combined Spot-Absorption + Perp-Exhaustion Asymmetric Flow
- H6: Diagnostic Individual Legs (pure Spot CVD vs pure Perp CVD) to verify genuine cross-market alpha

Causal forward return contract:
- Decision at bar k close (decision_ms = bar[k].available_ms)
- Entry at bar k+1 open (open_ms[k+1] >= decision_ms)
- Exit at bar k+1+H open (for horizon H in bars) -> exact executable forward return!
- Compares gross move (bps) against 20bp RT adverse Taker cost, t-stat (Newey-West / overlap-adjusted),
  yearly stability across 2022, 2023, 2024, and long/short tail asymmetry.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from quant_research.step4.lanes.w1_l3_flow.data_prep import SYMBOLS, load_symbol_bundle

EVIDENCE_DIR = Path("/root/workspace/quant/evidence/PKG-STEP4-W1-L3-FLOW")
CACHE_DIR = EVIDENCE_DIR / "cache"
EPS = 1e-12


def _zscore(s: pd.Series, win: int, min_p: int | None = None) -> pd.Series:
    mp = min_p if min_p is not None else max(12, win // 4)
    mu = s.rolling(win, min_periods=mp).mean()
    sd = s.rolling(win, min_periods=mp).std()
    return (s - mu) / (sd + EPS)


def build_flow_features(df: pd.DataFrame, bar_hours: int) -> pd.DataFrame:
    """Compute strictly causal perp-spot flow features on 1h or 4h bar panel."""
    out = df.copy()
    bph = 1 if bar_hours == 1 else 4  # hours per bar

    def h2b(hours: int) -> int:
        return max(1, hours // bph)

    # Bar-level net taker quote flow & imbalance
    p_qv = out["quote_volume"].astype(float)
    s_qv = out["spot_quote_volume"].astype(float)
    p_net = (out["taker_buy_quote_volume"] - out["taker_sell_quote_volume"]).astype(float)
    s_net = (out["spot_taker_buy_quote_volume"] - out["spot_taker_sell_quote_volume"]).astype(float)

    out["imb_p"] = p_net / (p_qv + EPS)
    out["imb_s"] = s_net / (s_qv + EPS)
    out["log_ret_1"] = np.log(out["close"] / out["close"].shift(1))
    out["spot_log_ret_1"] = np.log(out["spot_close"] / out["spot_close"].shift(1))

    z_win = h2b(720)  # 30-day rolling standardization to handle zero-fee / volume regime shifts
    z_win_short = h2b(168)

    # Multi-horizon normalized CVD (volume-weighted net taker flow over W)
    for wh in (4, 24, 72, 168):
        w = h2b(wh)
        mp = max(1, w // 2)
        ncvd_p = p_net.rolling(w, min_periods=mp).sum() / (p_qv.rolling(w, min_periods=mp).sum() + EPS)
        ncvd_s = s_net.rolling(w, min_periods=mp).sum() / (s_qv.rolling(w, min_periods=mp).sum() + EPS)
        out[f"ncvd_p_{wh}h"] = ncvd_p
        out[f"ncvd_s_{wh}h"] = ncvd_s

        # H1: Spot CVD minus Perp CVD (raw & rolling-z)
        div_raw = ncvd_s - ncvd_p
        out[f"H1_cvd_div_raw_{wh}h"] = div_raw
        out[f"H1_cvd_div_z_{wh}h"] = _zscore(div_raw, z_win)
        # Also standardized leg difference (equalizes variance of spot vs perp imbalance)
        out[f"H1_cvd_zdiff_{wh}h"] = _zscore(ncvd_s, z_win) - _zscore(ncvd_p, z_win)

        # H6: Individual legs (standardized) for diagnostic attribution
        out[f"H6_spot_cvd_z_{wh}h"] = _zscore(ncvd_s, z_win)
        out[f"H6_perp_cvd_z_{wh}h"] = _zscore(ncvd_p, z_win)

    # H2: Price-vs-CVD Absorption Asymmetry
    # If sellers pound perp (ncvd_p << 0) yet price refuses to drop (ret >= 0), z(ret) - z(ncvd_p) >> 0 -> bid absorption!
    for wh in (4, 24, 72):
        w = h2b(wh)
        ret_w = np.log(out["close"] / out["close"].shift(w))
        z_ret = _zscore(ret_w, z_win)
        z_p = _zscore(out[f"ncvd_p_{wh}h"], z_win)
        z_s = _zscore(out[f"ncvd_s_{wh}h"], z_win)
        out[f"H2_abs_perp_{wh}h"] = z_ret - z_p
        out[f"H2_abs_spot_{wh}h"] = z_ret - z_s
        # Pure price-efficiency ratio: return per unit taker pressure (clamped)
        # Signed absorption: strong opposite-to-flow price resilience
        # Bid absorption (+) when z_p < -1 and z_ret > -0.5; Ask absorption (-) when z_p > +1 and z_ret < +0.5
        bid_abs = (-z_p).clip(lower=0.0) * (z_ret - z_p).clip(lower=0.0)
        ask_abs = (z_p).clip(lower=0.0) * (z_p - z_ret).clip(lower=0.0)
        out[f"H2_signed_abs_perp_{wh}h"] = bid_abs - ask_abs

    # H3: Perp/Spot Quote-Volume Share Regime Shifts
    for wh in (24, 72, 168):
        w = h2b(wh)
        mp = max(1, w // 2)
        pq = p_qv.rolling(w, min_periods=mp).sum()
        sq = s_qv.rolling(w, min_periods=mp).sum()
        share = pq / (pq + sq + EPS)
        out[f"perp_share_{wh}h"] = share
        out[f"H3_perp_share_z_{wh}h"] = _zscore(share, z_win)

    # H3a: Speculative frenzy exhaustion: high perp share shift * recent return (inverted: frenzy up -> short, flush down -> long)
    ret_24 = np.log(out["close"] / out["close"].shift(h2b(24)))
    ret_72 = np.log(out["close"] / out["close"].shift(h2b(72)))
    z_ret_24 = _zscore(ret_24, z_win)
    z_ret_72 = _zscore(ret_72, z_win)
    share_shift = out["perp_share_24h"] - out["perp_share_168h"]
    z_share_shift = _zscore(share_shift, z_win)
    out["H3_frenzy_fade_24h"] = -z_share_shift.clip(lower=0.0) * z_ret_24
    out["H3_frenzy_fade_72h"] = -out["H3_perp_share_z_24h"].clip(lower=0.0) * z_ret_72
    # H3b: Spot-driven trend continuation (low perp share = high spot share -> follow trend)
    out["H3_spot_trend_24h"] = (-out["H3_perp_share_z_24h"]).clip(lower=0.0) * z_ret_24
    out["H3_spot_trend_72h"] = (-out["H3_perp_share_z_72h"]).clip(lower=0.0) * z_ret_72

    # H4: Average Trade-Size & Aggression Intensity
    avg_sz_p = np.log((p_qv + EPS) / (out["trade_count"].astype(float) + 1.0))
    avg_sz_s = np.log((s_qv + EPS) / (out["spot_trade_count"].astype(float) + 1.0))
    z_sz_p = _zscore(avg_sz_p, z_win_short)
    z_sz_s = _zscore(avg_sz_s, z_win_short)

    # Whale-weighted aggression (trade size * signed taker imbalance)
    whale_bar_p = np.exp(z_sz_p.clip(-3, 3) * 0.5) * out["imb_p"]
    whale_bar_s = np.exp(z_sz_s.clip(-3, 3) * 0.5) * out["imb_s"]
    # Aggression intensity: net taker flow per sqrt(trade_count)
    agg_int_p = p_net / (np.sqrt(out["trade_count"].astype(float) + 1.0) * (p_qv.rolling(h2b(168), min_periods=12).mean() / (out["trade_count"].rolling(h2b(168), min_periods=12).mean() + 1.0) + EPS))
    agg_int_s = s_net / (np.sqrt(out["spot_trade_count"].astype(float) + 1.0) * (s_qv.rolling(h2b(168), min_periods=12).mean() / (out["spot_trade_count"].rolling(h2b(168), min_periods=12).mean() + 1.0) + EPS))

    for wh in (4, 24, 72):
        w = h2b(wh)
        mp = max(1, w // 2)
        out[f"H4_whale_flow_p_{wh}h"] = _zscore(whale_bar_p.rolling(w, min_periods=mp).mean(), z_win)
        out[f"H4_whale_flow_s_{wh}h"] = _zscore(whale_bar_s.rolling(w, min_periods=mp).mean(), z_win)
        out[f"H4_whale_div_sp_{wh}h"] = out[f"H4_whale_flow_s_{wh}h"] - out[f"H4_whale_flow_p_{wh}h"]
        out[f"H4_agg_int_sp_{wh}h"] = _zscore(agg_int_s.rolling(w, min_periods=mp).mean(), z_win) - _zscore(agg_int_p.rolling(w, min_periods=mp).mean(), z_win)
        out[f"H4_sz_div_sp_{wh}h"] = _zscore((avg_sz_s - avg_sz_p).rolling(w, min_periods=mp).mean(), z_win)

    # H5: Combined Spot-Absorption + Perp-Exhaustion Composite
    # Bullish: Spot buying / perp selling (H1 > 0) + Perp bid absorption (H2 > 0)
    # Bearish: Perp chasing without spot (H1 < 0) + Perp ask absorption (H2 < 0)
    out["H5_abs_cvd_combo_24h"] = 0.5 * out["H1_cvd_zdiff_24h"] + 0.5 * out["H2_abs_perp_24h"]
    out["H5_abs_cvd_combo_72h"] = 0.5 * out["H1_cvd_zdiff_72h"] + 0.5 * out["H2_abs_perp_72h"]
    # Spot-confirmed vs Perp-only divergence
    out["H5_flow_consensus_24h"] = 0.5 * out["H6_spot_cvd_z_24h"] + 0.5 * out["H6_perp_cvd_z_24h"]

    # Causal executable forward returns: enter at k+1 open, exit at k+1+H open
    # Verify next_open_ms >= decision_ms (= available_ms[k])
    next_open = out["open"].shift(-1)
    next_open_ms = out["open_ms"].shift(-1)
    valid_next = next_open_ms.notna()
    assert (next_open_ms.loc[valid_next] >= out.loc[valid_next, "decision_ms"]).all(), "k+1 open < decision_ms!"

    for hh in (4, 12, 24, 72, 168):
        if hh < bar_hours:
            continue
        hb = hh // bar_hours
        exit_open = out["open"].shift(-(1 + hb))
        out[f"fwd_ret_{hh}h"] = (exit_open - next_open) / next_open

    return out


def _nw_tstat(x: np.ndarray, lag: int) -> float:
    """Newey-West HAC t-statistic for mean of overlapping forward returns."""
    x = x[np.isfinite(x)]
    n = len(x)
    if n < 20:
        return 0.0
    mu = float(np.mean(x))
    xc = x - mu
    gamma0 = float(np.dot(xc, xc)) / n
    var = gamma0
    max_lag = min(lag, n - 1)
    for k in range(1, max_lag + 1):
        w = 1.0 - k / (max_lag + 1.0)
        gk = float(np.dot(xc[k:], xc[:-k])) / n
        var += 2.0 * w * gk
    if var <= 0.0:
        return 0.0
    se = math.sqrt(var / n)
    return mu / se if se > 0 else 0.0


def evaluate_signal_l1(
    df: pd.DataFrame,
    sig_col: str,
    horizons_h: list[int],
    bar_hours: int,
    q_thresh: float = 1.5,
) -> list[dict[str, Any]]:
    """Evaluate one feature across horizons: top/bottom tails, L/S spread, yearly stability."""
    rows = []
    # Restrict to 2022..2024 (using 2021-12 as warmup!) and valid spot coverage
    sub = df.loc[(df["year"] >= 2022) & (df["year"] <= 2024) & df["spot_close"].notna()].copy()
    sig = sub[sig_col].to_numpy(dtype=float)

    # Also compute non-overlapping / rolling quantile thresholds strictly causally
    # Using z-score thresholds (+/- q_thresh) is already strictly causal if sig is causal z-score;
    # for non-z-score signals, use causal rolling 720h quantiles.
    is_raw = sig_col.startswith(("H1_cvd_div_raw", "H2_signed", "H3_frenzy", "H3_spot_trend"))
    if is_raw:
        s_ser = sub[sig_col]
        w = max(30, 720 // bar_hours)
        hi_thr = s_ser.rolling(w, min_periods=w // 4).quantile(0.90).to_numpy(dtype=float)
        lo_thr = s_ser.rolling(w, min_periods=w // 4).quantile(0.10).to_numpy(dtype=float)
        # Ensure strict sign for asymmetric signals where 0 is inactive
        if sig_col.startswith(("H3_frenzy", "H3_spot_trend")):
            hi_thr = np.maximum(hi_thr, 0.25)
            lo_thr = np.minimum(lo_thr, -0.25)
    else:
        hi_thr = np.full(len(sub), q_thresh, dtype=float)
        lo_thr = np.full(len(sub), -q_thresh, dtype=float)

    hi_mask = np.isfinite(sig) & np.isfinite(hi_thr) & (sig >= hi_thr)
    lo_mask = np.isfinite(sig) & np.isfinite(lo_thr) & (sig <= lo_thr)
    years = sub["year"].to_numpy(dtype=np.int32)

    for hh in horizons_h:
        rcol = f"fwd_ret_{hh}h"
        if rcol not in sub.columns:
            continue
        ret = sub[rcol].to_numpy(dtype=float)
        valid = np.isfinite(ret) & np.isfinite(sig)
        if valid.sum() < 200:
            continue

        hb = max(1, hh // bar_hours)
        # Spearman/Pearson IC
        ic = float(np.corrcoef(sig[valid], ret[valid])[0, 1])

        # Long tail (sig >= hi_thr), Short tail (sig <= lo_thr -> -ret)
        m_hi = valid & hi_mask
        m_lo = valid & lo_mask
        r_hi = ret[m_hi]
        r_lo = ret[m_lo]  # raw forward return when signal is low
        n_hi, n_lo = len(r_hi), len(r_lo)

        # Gross moves in bps
        hi_bps = float(np.mean(r_hi) * 1e4) if n_hi >= 20 else float("nan")
        lo_bps = float(np.mean(r_lo) * 1e4) if n_lo >= 20 else float("nan")
        ls_bps = (hi_bps - lo_bps) / 2.0 if (np.isfinite(hi_bps) and np.isfinite(lo_bps)) else float("nan")

        # Overlap-adjusted Newey-West t-stats on full series of active-signal returns
        # Construct directional return series at every bar (0 when flat) or evaluate on thinned non-overlapping events
        # Non-overlapping subsample: stride = hb bars (strictly non-overlapping!)
        stride_idx = np.arange(0, len(sub), hb)
        r_hi_no = ret[stride_idx][m_hi[stride_idx]]
        r_lo_no = ret[stride_idx][m_lo[stride_idx]]
        n_hi_no, n_lo_no = len(r_hi_no), len(r_lo_no)
        t_hi_no = float(np.mean(r_hi_no) / (np.std(r_hi_no, ddof=1) / math.sqrt(n_hi_no))) if n_hi_no >= 15 and np.std(r_hi_no, ddof=1) > 0 else 0.0
        t_lo_no = float(np.mean(r_lo_no) / (np.std(r_lo_no, ddof=1) / math.sqrt(n_lo_no))) if n_lo_no >= 15 and np.std(r_lo_no, ddof=1) > 0 else 0.0
        # Combined L/S non-overlapping t-stat (long hi, short lo)
        ls_no = np.concatenate([r_hi_no, -r_lo_no])
        n_ls_no = len(ls_no)
        t_ls_no = float(np.mean(ls_no) / (np.std(ls_no, ddof=1) / math.sqrt(n_ls_no))) if n_ls_no >= 20 and np.std(ls_no, ddof=1) > 0 else 0.0
        ls_no_bps = float(np.mean(ls_no) * 1e4) if n_ls_no >= 20 else float("nan")

        # Full-bar NW t-stat for directional strategy (long hi, short lo, 0 flat)
        dir_ret = np.where(m_hi, ret, np.where(m_lo, -ret, np.nan))
        active_dir = dir_ret[np.isfinite(dir_ret)]
        t_ls_nw = _nw_tstat(active_dir, lag=hb)

        # Yearly stability (2022, 2023, 2024): gross bps on hi, -lo, and L/S
        yr_stats = {}
        yr_signs_ls = []
        yr_signs_hi = []
        yr_signs_lo_short = []
        for yr in (2022, 2023, 2024):
            ym = years == yr
            rh_y = ret[m_hi & ym]
            rl_y = ret[m_lo & ym]
            h_b = float(np.mean(rh_y) * 1e4) if len(rh_y) >= 10 else float("nan")
            l_b = float(np.mean(rl_y) * 1e4) if len(rl_y) >= 10 else float("nan")
            ls_b = (h_b - l_b) / 2.0 if (np.isfinite(h_b) and np.isfinite(l_b)) else float("nan")
            yr_stats[str(yr)] = {
                "hi_bps": round(h_b, 2) if np.isfinite(h_b) else None,
                "lo_bps": round(l_b, 2) if np.isfinite(l_b) else None,
                "ls_bps": round(ls_b, 2) if np.isfinite(ls_b) else None,
                "n_hi": len(rh_y),
                "n_lo": len(rl_y),
            }
            if np.isfinite(ls_b):
                yr_signs_ls.append(1 if ls_b > 0 else -1)
            if np.isfinite(h_b):
                yr_signs_hi.append(1 if h_b > 0 else -1)
            if np.isfinite(l_b):
                yr_signs_lo_short.append(1 if (-l_b) > 0 else -1)

        # Sign consistency across 3 years
        ls_consistent = (len(yr_signs_ls) == 3) and (abs(sum(yr_signs_ls)) == 3)
        hi_consistent = (len(yr_signs_hi) == 3) and (abs(sum(yr_signs_hi)) == 3)
        lo_consistent = (len(yr_signs_lo_short) == 3) and (abs(sum(yr_signs_lo_short)) == 3)

        # Check unconditional buy-and-hold drift over horizon hh for baseline comparison
        uncond_bps = float(np.mean(ret[valid]) * 1e4)

        rows.append({
            "signal": sig_col,
            "horizon_h": hh,
            "ic": round(ic, 5),
            "uncond_bps": round(uncond_bps, 2),
            "hi_bps": round(hi_bps, 2) if np.isfinite(hi_bps) else None,
            "lo_bps": round(lo_bps, 2) if np.isfinite(lo_bps) else None,
            "hi_excess_bps": round(hi_bps - uncond_bps, 2) if np.isfinite(hi_bps) else None,
            "lo_excess_bps": round(lo_bps - uncond_bps, 2) if np.isfinite(lo_bps) else None,
            "ls_bps": round(ls_bps, 2) if np.isfinite(ls_bps) else None,
            "ls_no_bps": round(ls_no_bps, 2) if np.isfinite(ls_no_bps) else None,
            "n_hi": n_hi,
            "n_lo": n_lo,
            "n_hi_no": n_hi_no,
            "n_lo_no": n_lo_no,
            "t_hi_no": round(t_hi_no, 2),
            "t_lo_no": round(t_lo_no, 2),
            "t_ls_no": round(t_ls_no, 2),
            "t_ls_nw": round(t_ls_nw, 2),
            "ls_yr_consistent": ls_consistent,
            "hi_yr_consistent": hi_consistent,
            "lo_yr_consistent": lo_consistent,
            "by_year": yr_stats,
        })
    return rows


def run_l1_scan() -> dict[str, Any]:
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)

    audits = []
    all_results: list[dict[str, Any]] = []

    for bar_hours in (1, 4):
        horizons_h = [4, 12, 24, 72, 168]
        for sym in SYMBOLS:
            panel, _fund, audit = load_symbol_bundle(sym, bar_hours=bar_hours, cache_dir=CACHE_DIR)
            audits.append(audit)
            feat_df = build_flow_features(panel, bar_hours=bar_hours)

            sig_cols = [c for c in feat_df.columns if c.startswith(("H1_", "H2_", "H3_", "H4_", "H5_", "H6_"))]
            for sc in sig_cols:
                res = evaluate_signal_l1(feat_df, sc, horizons_h, bar_hours)
                for r in res:
                    r["symbol"] = sym
                    r["bar_hours"] = bar_hours
                    all_results.append(r)

    # Zero-fee regime diagnostic on perp_share_24h across years
    regime_diag = {}
    for sym in SYMBOLS:
        panel, _, _ = load_symbol_bundle(sym, bar_hours=1, cache_dir=CACHE_DIR)
        pq = panel["quote_volume"].astype(float)
        sq = panel["spot_quote_volume"].astype(float)
        share = pq / (pq + sq + EPS)
        panel["share"] = share
        regime_diag[sym] = {
            str(yr): {
                "mean_perp_share": round(float(g["share"].mean()), 4),
                "median_perp_share": round(float(g["share"].median()), 4),
                "mean_imb_p": round(float(((g["taker_buy_quote_volume"] - g["taker_sell_quote_volume"]) / (g["quote_volume"] + EPS)).mean()), 5),
                "mean_imb_s": round(float(((g["spot_taker_buy_quote_volume"] - g["spot_taker_sell_quote_volume"]) / (g["spot_quote_volume"] + EPS)).mean()), 5),
            }
            for yr, g in panel.loc[panel["year"].between(2022, 2024)].groupby("year")
        }

    out = {
        "audits": audits,
        "regime_diag": regime_diag,
        "n_tests": len(all_results),
        "results": all_results,
    }
    out_path = EVIDENCE_DIR / "l1_scan_results.json"
    out_path.write_text(json.dumps(out, indent=2), encoding="utf-8")
    return out


if __name__ == "__main__":
    res = run_l1_scan()
    print(f"L1 Scan complete: {res['n_tests']} evaluations saved.")
    print("=== DATA AUDITS (1h) ===")
    for a in res["audits"]:
        if a["bar_hours"] == 1:
            print(a)
    print("=== REGIME DIAG ===")
    print(json.dumps(res["regime_diag"], indent=2))

    # Print top year-consistent signals with |ls_bps| > 20 bps and |t_ls_nw| >= 2.0
    df = pd.DataFrame(res["results"])
    print("\n=== TOP YEAR-CONSISTENT L/S SIGNALS (|ls_bps| >= 20, |t_ls_nw| >= 1.8) ===")
    top_ls = df.loc[df["ls_yr_consistent"] & (df["ls_bps"].abs() >= 20) & (df["t_ls_nw"].abs() >= 1.8)].copy()
    top_ls["abs_t"] = top_ls["t_ls_nw"].abs()
    top_ls = top_ls.sort_values(["abs_t", "ls_bps"], ascending=[False, False])
    cols = ["symbol", "bar_hours", "signal", "horizon_h", "ic", "hi_bps", "lo_bps", "ls_bps", "ls_no_bps", "t_ls_no", "t_ls_nw", "n_hi_no", "n_lo_no"]
    if not top_ls.empty:
        print(top_ls[cols].head(40).to_string(index=False))
    else:
        print("None passed strict filter; showing top 30 by |t_ls_nw| overall:")
        df["abs_t"] = df["t_ls_nw"].abs()
        print(df.sort_values("abs_t", ascending=False)[cols + ["ls_yr_consistent"]].head(30).to_string(index=False))

    print("\n=== TOP ASYMMETRIC SINGLE-SIDE EXCESS SIGNALS (yr-consistent, |excess| >= 25bps) ===")
    # Long side: hi_yr_consistent and hi_bps >= 30 and hi_excess_bps >= 25 and t_hi_no >= 1.5
    top_long = df.loc[df["hi_yr_consistent"] & (df["hi_bps"] >= 30) & (df["hi_excess_bps"] >= 25) & (df["t_hi_no"] >= 1.5)].sort_values("t_hi_no", ascending=False)
    print("-- LONG TAILS --")
    print(top_long[["symbol", "bar_hours", "signal", "horizon_h", "uncond_bps", "hi_bps", "hi_excess_bps", "t_hi_no", "n_hi_no"]].head(20).to_string(index=False))

    # Short side: lo_yr_consistent and lo_bps <= -30 and lo_excess_bps <= -25 and t_lo_no <= -1.5
    top_short = df.loc[df["lo_yr_consistent"] & (df["lo_bps"] <= -30) & (df["lo_excess_bps"] <= -25) & (df["t_lo_no"] <= -1.5)].sort_values("t_lo_no", ascending=True)
    print("-- SHORT TAILS (lo_bps < 0 -> profitable short) --")
    print(top_short[["symbol", "bar_hours", "signal", "horizon_h", "uncond_bps", "lo_bps", "lo_excess_bps", "t_lo_no", "n_lo_no"]].head(20).to_string(index=False))
