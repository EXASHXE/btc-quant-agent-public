"""L1 Exploratory Scan (0 L2 trials) for FAM-01 / W1-L1 Majors Funding & Basis.

Tests 6 distinct economic sub-hypotheses across BTCUSDT, ETHUSDT, SOLUSDT on 1h & 4h bars:
- H1: Spot-perp / premium basis dislocation (level & causal z-score)
- H2: Premium velocity, acceleration & extreme-basis inflection
- H3: Funding-rate extremes, persistence & carry-adjusted returns
- H4: Funding-vs-basis divergence (real-time implied funding vs lagged settled funding)
- H5: Settlement-cycle convexity (pre/post funding squeeze)
- H6: SOL 2/4/8h cadence stress & cross-major relative basis vs BTC

Reports overlap-adjusted (Newey-West) t-stats, price-only vs total (price+funding) gross bp,
excess bp vs unconditional buy-and-hold, and 2022/2023/2024 year-by-year stability.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from quant_research.step4.lanes.w1_l1_basis.data_panel import MAJORS, SymbolPanel, load_symbol_panel

HORIZONS_H: tuple[int, ...] = (4, 12, 24, 72, 168)
RT_COST_BP: float = 20.0  # 10 bp/side adverse Taker
OUT_DIR = Path("/root/workspace/quant/evidence/PKG-STEP4-W1-L1-BASIS")


def newey_west_tstat(x: np.ndarray, max_lag: int) -> tuple[float, float, float]:
    """Return (mean, se_nw, t_nw) for 1D finite array using Bartlett kernel Newey-West SE."""
    v = x[np.isfinite(x)]
    n = len(v)
    if n < 5:
        return float("nan"), float("nan"), float("nan")
    mu = float(np.mean(v))
    d = v - mu
    gamma0 = float(np.dot(d, d) / n)
    var_hat = gamma0
    lag_cap = min(max_lag, n - 1)
    for lag in range(1, lag_cap + 1):
        w = 1.0 - lag / (lag_cap + 1.0)
        cov = float(np.dot(d[lag:], d[:-lag]) / n)
        var_hat += 2.0 * w * cov
    if var_hat <= 0.0:
        return mu, 0.0, 0.0
    se = math.sqrt(var_hat / n)
    return mu, se, (mu / se if se > 0 else 0.0)


def count_episodes(mask: np.ndarray, gap_bars: int = 12) -> int:
    """Count distinct non-overlapping signal episodes separated by at least gap_bars."""
    idx = np.flatnonzero(mask)
    if len(idx) == 0:
        return 0
    return int(1 + np.sum(np.diff(idx) > gap_bars))


def enrich_features(panels: dict[str, SymbolPanel]) -> dict[str, pd.DataFrame]:
    """Compute strictly causal L1 features for all 3 majors (including relative vs BTC)."""
    btc = panels["BTCUSDT"].bars_1h[["decision_ms", "prem_twap_8h", "cum_fr_72h", "basis_spot"]].rename(
        columns={
            "prem_twap_8h": "btc_prem_twap_8h",
            "cum_fr_72h": "btc_cum_fr_72h",
            "basis_spot": "btc_basis_spot",
        }
    )

    out: dict[str, pd.DataFrame] = {}
    for sym, panel in panels.items():
        df = panel.bars_1h.copy()
        # Causal rolling stats for premium & basis
        df["prem_4h"] = df["prem_mean"].rolling(4, min_periods=2).mean()
        df["prem_24h"] = df["prem_mean"].rolling(24, min_periods=6).mean()
        df["prem_mu_168"] = df["prem_mean"].rolling(168, min_periods=48).mean()
        df["prem_sd_168"] = df["prem_mean"].rolling(168, min_periods=48).std().replace(0.0, np.nan)
        df["prem_z_168"] = (df["prem_4h"] - df["prem_mu_168"]) / df["prem_sd_168"]

        df["prem_mu_720"] = df["prem_twap_8h"].rolling(720, min_periods=168).mean()
        df["prem_sd_720"] = df["prem_twap_8h"].rolling(720, min_periods=168).std().replace(0.0, np.nan)
        df["prem_z_720"] = (df["prem_twap_8h"] - df["prem_mu_720"]) / df["prem_sd_720"]

        # Spot-index divergence z-score
        si_mu = df["spot_index_diff"].rolling(168, min_periods=48).mean()
        si_sd = df["spot_index_diff"].rolling(168, min_periods=48).std().replace(0.0, np.nan)
        df["spot_index_z_168"] = (df["spot_index_diff"] - si_mu) / si_sd

        # H2: Velocity & acceleration of premium
        df["d_prem_4h"] = df["prem_4h"] - df["prem_4h"].shift(4)
        df["d_prem_24h"] = df["prem_twap_8h"] - df["prem_twap_8h"].shift(24)
        df["dd_prem_24h"] = df["d_prem_24h"] - df["d_prem_24h"].shift(24)

        for col in ("d_prem_4h", "d_prem_24h", "dd_prem_24h"):
            sd = df[col].rolling(168, min_periods=48).std().replace(0.0, np.nan)
            df[f"{col}_z"] = df[col] / sd

        # Recent extreme (past 24h min/max of prem_z_168) for inflection
        df["prem_z_168_min24"] = df["prem_z_168"].rolling(24, min_periods=6).min()
        df["prem_z_168_max24"] = df["prem_z_168"].rolling(24, min_periods=6).max()

        # H3: Funding causal 30d (720h) z-score
        fr_mu_720 = df["cum_fr_24h"].rolling(720, min_periods=168).mean()
        fr_sd_720 = df["cum_fr_24h"].rolling(720, min_periods=168).std().replace(0.0, np.nan)
        df["cum_fr_24h_z720"] = (df["cum_fr_24h"] - fr_mu_720) / fr_sd_720

        # H4: Funding-vs-basis divergence
        df["implied_minus_last_fr"] = df["implied_fr_8h"] - df["last_funding_rate"]
        # Annualized/comparable 8h basis vs 72h average per-8h funding
        df["fr_72h_per8h"] = df["cum_fr_72h"] / 9.0
        df["basis_minus_fr72"] = df["prem_4h"] - df["fr_72h_per8h"]

        # H6: Relative basis vs BTC (exact causal join on decision_ms)
        df = df.merge(btc, on="decision_ms", how="left")
        df["rel_prem_vs_btc"] = df["prem_twap_8h"] - df["btc_prem_twap_8h"]
        rp_mu = df["rel_prem_vs_btc"].rolling(168, min_periods=48).mean()
        rp_sd = df["rel_prem_vs_btc"].rolling(168, min_periods=48).std().replace(0.0, np.nan)
        df["rel_prem_vs_btc_z168"] = (df["rel_prem_vs_btc"] - rp_mu) / rp_sd
        df["rel_cumfr72_vs_btc"] = df["cum_fr_72h"] - df["btc_cum_fr_72h"]
        rc_mu = df["rel_cumfr72_vs_btc"].rolling(720, min_periods=168).mean()
        rc_sd = df["rel_cumfr72_vs_btc"].rolling(720, min_periods=168).std().replace(0.0, np.nan)
        df["rel_cumfr72_vs_btc_z720"] = (df["rel_cumfr72_vs_btc"] - rc_mu) / rc_sd

        out[sym] = df
    return out


def build_signals(df: pd.DataFrame, sym: str) -> list[tuple[str, str, int, pd.Series]]:
    """Return list of (family, signal_name, direction (+1/-1), boolean mask)."""
    sigs: list[tuple[str, str, int, pd.Series]] = [
        # H1: Basis Dislocation (test contrarian signs; negative sign reveals momentum!)
        ("H1", "H1a_prem_z168_lt_m2_LONG", +1, df["prem_z_168"] < -2.0),
        ("H1", "H1a_prem_z168_gt_p2_SHORT", -1, df["prem_z_168"] > 2.0),
        ("H1", "H1b_prem_z720_lt_m2_LONG", +1, df["prem_z_720"] < -2.0),
        ("H1", "H1b_prem_z720_gt_p2_SHORT", -1, df["prem_z_720"] > 2.0),
        ("H1", "H1c_prem4h_lt_m5bp_LONG", +1, df["prem_4h"] < -0.0005),
        ("H1", "H1c_prem4h_lt_m10bp_LONG", +1, df["prem_4h"] < -0.0010),
        ("H1", "H1c_prem4h_gt_p8bp_SHORT", -1, df["prem_4h"] > 0.0008),
        ("H1", "H1d_basis_spot_lt_m10bp_LONG", +1, df["basis_spot"] < -0.0010),
        ("H1", "H1d_basis_spot_gt_p10bp_SHORT", -1, df["basis_spot"] > 0.0010),
        ("H1", "H1e_spot_idx_z_lt_m25_LONG", +1, df["spot_index_z_168"] < -2.5),
        ("H1", "H1e_spot_idx_z_gt_p25_SHORT", -1, df["spot_index_z_168"] > 2.5),

        # H2: Premium Velocity & Inflection
        ("H2", "H2a_dprem4h_z_lt_m2_LONG", +1, df["d_prem_4h_z"] < -2.0),
        ("H2", "H2a_dprem4h_z_gt_p2_SHORT", -1, df["d_prem_4h_z"] > 2.0),
        ("H2", "H2b_dprem24h_z_lt_m2_LONG", +1, df["d_prem_24h_z"] < -2.0),
        ("H2", "H2b_dprem24h_z_gt_p2_SHORT", -1, df["d_prem_24h_z"] > 2.0),
        ("H2", "H2c_inflect_up_LONG", +1, (df["prem_z_168_min24"] < -1.8) & (df["d_prem_4h_z"] > 0.8)),
        ("H2", "H2c_inflect_dn_SHORT", -1, (df["prem_z_168_max24"] > 1.8) & (df["d_prem_4h_z"] < -0.8)),

        # H3: Funding Extremes & Persistence
        ("H3", "H3a_cumfr72_lt_0bp_LONG", +1, df["cum_fr_72h"] < 0.0),
        ("H3", "H3a_cumfr72_lt_m5bp_LONG", +1, df["cum_fr_72h"] < -0.0005),
        ("H3", "H3a_cumfr72_gt_p15bp_SHORT", -1, df["cum_fr_72h"] > 0.0015),
        ("H3", "H3b_cumfr168_gt_p40bp_SHORT", -1, df["cum_fr_168h"] > 0.0040),
        ("H3", "H3c_fr_neg_streak_ge3_LONG", +1, df["fr_neg_streak"] >= 3),
        ("H3", "H3c_fr_pos_streak_ge9_SHORT", -1, df["fr_pos_streak"] >= 9),
        ("H3", "H3d_cumfr24_z720_lt_m2_LONG", +1, df["cum_fr_24h_z720"] < -2.0),
        ("H3", "H3d_cumfr24_z720_gt_p2_SHORT", -1, df["cum_fr_24h_z720"] > 2.0),

        # H4: Funding-vs-Basis Divergence
        ("H4", "H4a_negfr_posbasis_LONG", +1, (df["cum_fr_24h"] < -0.0001) & (df["prem_4h"] > 0.0001)),
        ("H4", "H4b_posfr_negbasis_SHORT", -1, (df["cum_fr_24h"] > 0.0005) & (df["prem_4h"] < -0.0002)),
        ("H4", "H4c_implied_gt_last_p15bp_LONG", +1, df["implied_minus_last_fr"] > 0.00015),
        ("H4", "H4c_implied_lt_last_m15bp_SHORT", -1, df["implied_minus_last_fr"] < -0.00015),
        ("H4", "H4d_basis_minus_fr72_gt_p3bp_LONG", +1, df["basis_minus_fr72"] > 0.0003),
        ("H4", "H4d_basis_minus_fr72_lt_m5bp_SHORT", -1, df["basis_minus_fr72"] < -0.0005),

        # H5: Settlement-Cycle Convexity
        ("H5", "H5a_presettle_negfr_LONG", +1, df["hours_to_settle"].isin([1, 2]) & (df["implied_fr_8h"] < -0.0001)),
        ("H5", "H5b_presettle_posfr_SHORT", -1, df["hours_to_settle"].isin([1, 2]) & (df["implied_fr_8h"] > 0.00025)),
        ("H5", "H5c_postsettle_negfr_SHORT", -1, (df["hours_since_settle"] == 0) & (df["implied_fr_8h"] < -0.0001)),
        ("H5", "H5d_postsettle_posfr_LONG", +1, (df["hours_since_settle"] == 0) & (df["implied_fr_8h"] > 0.00025)),
    ]

    # H6: Cross-major relative basis vs BTC + SOL cadence stress
    if sym != "BTCUSDT":
        sigs.extend([
            ("H6", "H6a_rel_prem_vs_btc_z_lt_m2_LONG", +1, df["rel_prem_vs_btc_z168"] < -2.0),
            ("H6", "H6a_rel_prem_vs_btc_z_gt_p2_SHORT", -1, df["rel_prem_vs_btc_z168"] > 2.0),
            ("H6", "H6b_rel_fr72_vs_btc_z_lt_m2_LONG", +1, df["rel_cumfr72_vs_btc_z720"] < -2.0),
            ("H6", "H6b_rel_fr72_vs_btc_z_gt_p2_SHORT", -1, df["rel_cumfr72_vs_btc_z720"] > 2.0),
        ])
    if sym == "SOLUSDT":
        sigs.extend([
            ("H6", "H6c_sol_cadence_lt8h_LONG", +1, df["last_interval_hours"] < 8.0),
            ("H6", "H6d_sol_deep_neg_exNov22_LONG", +1, (df["cum_fr_24h"] < -0.0005) & (df["last_interval_hours"] >= 8.0)),
        ])
    return sigs


def evaluate_scan(
    dfs: dict[str, pd.DataFrame],
    *,
    bar_stride: int = 1,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Run L1 scan across symbols, signals, and horizons on 2022-2024 Discovery bars."""
    rows: list[dict[str, Any]] = []
    baselines: dict[str, Any] = {}

    for sym in MAJORS:
        df_full = dfs[sym]
        # Restrict evaluation to 2022..2024 (2021-12 serves purely as warm-up!)
        df = df_full[df_full["year"].isin([2022, 2023, 2024])].copy()
        if bar_stride > 1:
            df = df[df["utc_hour"] % bar_stride == 0].copy()
        df = df.reset_index(drop=True)

        # Unconditional baselines per year & overall
        sym_base: dict[str, Any] = {}
        for h in HORIZONS_H:
            col_tot = f"fwd_tot_long_{h}h"
            col_px = f"fwd_price_ret_{h}h"
            sym_base[f"{h}h"] = {
                "all_tot_bp": round(float(df[col_tot].mean() * 1e4), 2),
                "all_px_bp": round(float(df[col_px].mean() * 1e4), 2),
                "by_year_tot_bp": {
                    int(y): round(float(g[col_tot].mean() * 1e4), 2)
                    for y, g in df.groupby("year")
                },
            }
        baselines[sym] = sym_base

        sigs = build_signals(df, sym)
        for fam, sig_name, side, mask_ser in sigs:
            mask = mask_ser.fillna(False).to_numpy(dtype=bool)
            n_bars = int(np.sum(mask))
            if n_bars < 15:
                continue
            ep_gap = max(1, 12 // bar_stride)
            n_ep = count_episodes(mask, gap_bars=ep_gap)

            for h in HORIZONS_H:
                tot_col = f"fwd_tot_long_{h}h" if side == +1 else f"fwd_tot_short_{h}h"
                px_raw = df[f"fwd_price_ret_{h}h"].to_numpy(dtype="float64") * side
                fn_raw = df[f"fwd_fund_long_{h}h"].to_numpy(dtype="float64") * side
                tot_raw = df[tot_col].to_numpy(dtype="float64")

                sub_tot = tot_raw[mask]
                sub_px = px_raw[mask]
                sub_fn = fn_raw[mask]
                valid = np.isfinite(sub_tot)
                if int(np.sum(valid)) < 15:
                    continue

                # Overlap-adjusted Newey-West lag = horizon in decision bars
                nw_lag = max(1, math.ceil(h / bar_stride))
                mu_tot, _se_nw, t_nw = newey_west_tstat(sub_tot[valid] * 1e4, max_lag=nw_lag)
                mu_px = float(np.nanmean(sub_px[valid]) * 1e4)
                mu_fn = float(np.nanmean(sub_fn[valid]) * 1e4)
                uncond_bp = float(np.nanmean(tot_raw) * 1e4)
                excess_bp = mu_tot - uncond_bp

                # Year-by-year means (and counts)
                yr_vals: dict[int, float] = {}
                yr_n: dict[int, int] = {}
                yr_exc: dict[int, float] = {}
                yrs = df["year"].to_numpy()
                for y in (2022, 2023, 2024):
                    ym = mask & (yrs == y) & np.isfinite(tot_raw)
                    cnt = int(np.sum(ym))
                    yr_n[y] = cnt
                    if cnt >= 5:
                        ymu = float(np.mean(tot_raw[ym]) * 1e4)
                        ybase = float(np.nanmean(tot_raw[yrs == y]) * 1e4)
                        yr_vals[y] = round(ymu, 2)
                        yr_exc[y] = round(ymu - ybase, 2)
                    else:
                        yr_vals[y] = float("nan")
                        yr_exc[y] = float("nan")

                # Consistency checks: how many years have gross > 0 and gross > +20bp (or < -20bp if opposite sign)
                finite_y = [v for v in yr_vals.values() if np.isfinite(v)]
                finite_ye = [v for v in yr_exc.values() if np.isfinite(v)]
                sgn = 1.0 if mu_tot >= 0 else -1.0
                n_yr_same_sign = sum(1 for v in finite_y if v * sgn > 0)
                n_yr_gt20 = sum(1 for v in finite_y if v * sgn > RT_COST_BP)
                n_yr_exc_same = sum(1 for v in finite_ye if v * sgn > 0)

                rows.append({
                    "frame": f"{bar_stride}h",
                    "symbol": sym,
                    "family": fam,
                    "signal": sig_name,
                    "side": "LONG" if side == +1 else "SHORT",
                    "horizon_h": h,
                    "n_bars": int(np.sum(valid)),
                    "n_episodes": n_ep,
                    "gross_tot_bp": round(mu_tot, 2),
                    "gross_px_bp": round(mu_px, 2),
                    "gross_fund_bp": round(mu_fn, 2),
                    "uncond_bp": round(uncond_bp, 2),
                    "excess_bp": round(excess_bp, 2),
                    "net_after_20bp": round(abs(mu_tot) - RT_COST_BP, 2),
                    "t_nw": round(t_nw, 2),
                    "y2022_bp": yr_vals[2022],
                    "y2023_bp": yr_vals[2023],
                    "y2024_bp": yr_vals[2024],
                    "y2022_n": yr_n[2022],
                    "y2023_n": yr_n[2023],
                    "y2024_n": yr_n[2024],
                    "y2022_exc": yr_exc[2022],
                    "y2023_exc": yr_exc[2023],
                    "y2024_exc": yr_exc[2024],
                    "yr_same_sign": f"{n_yr_same_sign}/{len(finite_y)}",
                    "yr_gt20bp": f"{n_yr_gt20}/{len(finite_y)}",
                    "yr_exc_same": f"{n_yr_exc_same}/{len(finite_ye)}",
                })

    return pd.DataFrame(rows), baselines


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    panels = {sym: load_symbol_panel(sym) for sym in MAJORS}
    dfs = enrich_features(panels)

    res_1h, base_1h = evaluate_scan(dfs, bar_stride=1)
    res_4h, base_4h = evaluate_scan(dfs, bar_stride=4)
    res = pd.concat([res_1h, res_4h], ignore_index=True)

    res.to_csv(OUT_DIR / "l1_scan_full.csv", index=False)
    (OUT_DIR / "l1_baselines.json").write_text(
        json.dumps({"1h": base_1h, "4h": base_4h}, indent=2), encoding="utf-8"
    )

    print("=== UNCONDITIONAL BUY-AND-HOLD BASELINES (1h, tot_bp = price+funding for LONG) ===")
    for sym, d in base_1h.items():
        print(sym, {h: (v["all_tot_bp"], v["by_year_tot_bp"]) for h, v in d.items()})

    # Filter interesting candidates on 1h: |gross_tot_bp| > 20, |t_nw| >= 1.5, n_episodes >= 15
    print("\n=== TOP L1 HITS (1h, |gross_tot_bp| >= 25, |t_nw| >= 1.5, n_ep >= 15, sorted by |t_nw|) ===")
    sub = res[
        (res["frame"] == "1h")
        & (res["gross_tot_bp"].abs() >= 25.0)
        & (res["t_nw"].abs() >= 1.5)
        & (res["n_episodes"] >= 15)
    ].copy()
    sub["abs_t"] = sub["t_nw"].abs()
    cols = [
        "symbol", "family", "signal", "side", "horizon_h", "n_bars", "n_episodes",
        "gross_tot_bp", "gross_px_bp", "gross_fund_bp", "excess_bp", "t_nw",
        "y2022_bp", "y2023_bp", "y2024_bp", "yr_same_sign", "yr_exc_same",
    ]
    print(sub.sort_values("abs_t", ascending=False)[cols].head(45).to_string(index=False))

    print("\n=== HIGHEST YEAR-CONSISTENT EXCESS HITS (1h, 3/3 yr_same_sign & 3/3 yr_exc_same, |gross_tot_bp|>=20, n_ep>=10) ===")
    cons = res[
        (res["frame"] == "1h")
        & (res["yr_same_sign"] == "3/3")
        & (res["yr_exc_same"] == "3/3")
        & (res["gross_tot_bp"].abs() >= 20.0)
        & (res["n_episodes"] >= 10)
    ].copy()
    cons["abs_t"] = cons["t_nw"].abs()
    print(cons.sort_values("abs_t", ascending=False)[cols].head(40).to_string(index=False))

    print("\n=== SOL CADENCE / EXTREME DIAGNOSTIC (H6c/H6d) ===")
    sol_h6 = res[(res["frame"] == "1h") & (res["signal"].str.contains("sol_"))]
    print(sol_h6[cols].to_string(index=False))


if __name__ == "__main__":
    main()
