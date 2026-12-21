"""L1 Hypothesis Scan (0 L2 trials) for FAM-02 / W1-L2-MAJORS-OI-UNWIND.

Scans 6 economic sub-hypothesis families on 1h and 4h causal bars across BTCUSDT, ETHUSDT, SOLUSDT
over Discovery (2021-12..2024-12), measuring causal k+1 open -> k+1+H open forward returns at
4h, 12h, 24h, 72h, and 168h horizons with Newey-West HAC t-stats, non-overlapping episode stats,
and year-by-year (2022/2023/2024) stability.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from quant_research.step4.lanes.w1_l2_oi.data import (
    SYMBOLS,
    add_oi_features,
    attach_oi_asof,
    load_raw_symbol_discovery,
    resample_klines_5m,
)

EVIDENCE_DIR = Path("/root/workspace/quant/evidence/PKG-STEP4-W1-L2-OI")
HORIZONS: tuple[int, ...] = (4, 12, 24, 72, 168)


def newey_west_tstat(x: np.ndarray, max_lag: int) -> float:
    """Newey-West HAC t-statistic for the mean of series x (handles overlapping horizon returns)."""
    x = np.asarray(x, dtype=np.float64)
    x = x[np.isfinite(x)]
    n = len(x)
    if n < 5:
        return 0.0
    mu = float(np.mean(x))
    e = x - mu
    var0 = float(np.dot(e, e)) / n
    lag = min(max(1, int(max_lag)), n - 1)
    cov_sum = 0.0
    for k in range(1, lag + 1):
        w = 1.0 - k / (lag + 1.0)
        gam = float(np.dot(e[k:], e[:-k])) / n
        cov_sum += 2.0 * w * gam
    lrv = max(var0 + cov_sum, 1e-18)
    se = np.sqrt(lrv / n)
    return float(mu / se) if se > 0 else 0.0


def non_overlapping_subset(idx: np.ndarray, min_gap_bars: int) -> np.ndarray:
    """Greedily pick non-overlapping trigger bar indices separated by >= min_gap_bars."""
    if len(idx) == 0:
        return idx
    picked = [int(idx[0])]
    last = int(idx[0])
    for i in idx[1:]:
        ii = int(i)
        if ii - last >= min_gap_bars:
            picked.append(ii)
            last = ii
    return np.array(picked, dtype=np.int64)


def define_hypotheses(df: pd.DataFrame) -> dict[str, tuple[pd.Series, int, str]]:
    """Return dict of {name: (boolean_mask, nominal_dir (+1/-1), family)}.

    nominal_dir is the economically hypothesized direction (+1=LONG, -1=SHORT);
    if the observed signed return is strongly negative, the opposite mechanism holds.
    """
    hyps: dict[str, tuple[pd.Series, int, str]] = {}

    # H1: OI Crowding Build-up & Violent OI-Flush Exhaustion
    hyps["H1a_flush_long_liq_4h"] = (
        (df["z_d_oi_4h"] < -2.0) & (df["ret_4h"] < -0.015),
        +1,
        "H1_OI_Flush_Crowding",
    )
    hyps["H1a_flush_long_liq_24h"] = (
        (df["z_d_oi_24h"] < -1.5) & (df["ret_24h"] < -0.02),
        +1,
        "H1_OI_Flush_Crowding",
    )
    hyps["H1b_flush_short_sqz_4h"] = (
        (df["z_d_oi_4h"] < -2.0) & (df["ret_4h"] > 0.015),
        -1,
        "H1_OI_Flush_Crowding",
    )
    hyps["H1b_flush_short_sqz_24h"] = (
        (df["z_d_oi_24h"] < -1.5) & (df["ret_24h"] > 0.02),
        -1,
        "H1_OI_Flush_Crowding",
    )
    hyps["H1c_crowd_buildup_long_fade"] = (
        (df["z_d_oi_24h"] > 2.0) & (df["ret_24h"] > 0.02),
        -1,
        "H1_OI_Flush_Crowding",
    )
    hyps["H1c_crowd_buildup_short_fade"] = (
        (df["z_d_oi_24h"] > 2.0) & (df["ret_24h"] < -0.02),
        +1,
        "H1_OI_Flush_Crowding",
    )
    hyps["H1d_oi_level_extreme_high"] = (
        df["z_oi_level_30d"] > 1.75,
        -1,
        "H1_OI_Flush_Crowding",
    )
    hyps["H1d_oi_level_extreme_low"] = (
        df["z_oi_level_30d"] < -1.75,
        +1,
        "H1_OI_Flush_Crowding",
    )

    # H2: OI-Price 4-Quadrant Regime Matrix (24h and 72h)
    for w in (24, 72):
        zr = df[f"z_ret_{w}h"]
        zo = df[f"z_d_oi_{w}h"]
        hyps[f"H2_Q1_fresh_long_{w}h"] = ((zr > 0.75) & (zo > 0.75), +1, "H2_OI_Price_Quadrant")
        hyps[f"H2_Q2_short_squeeze_{w}h"] = ((zr > 0.75) & (zo < -0.75), +1, "H2_OI_Price_Quadrant")
        hyps[f"H2_Q3_fresh_short_{w}h"] = ((zr < -0.75) & (zo > 0.75), +1, "H2_OI_Price_Quadrant")
        hyps[f"H2_Q4_long_flush_{w}h"] = ((zr < -0.75) & (zo < -0.75), +1, "H2_OI_Price_Quadrant")

    # H3: Global Retail Account Count L/S Ratio Contrarian Unwind
    hyps["H3a_retail_long_extreme"] = (df["z_clsr_30d"] > 1.5, -1, "H3_Retail_CLSR")
    hyps["H3a_retail_long_vextreme"] = (df["z_clsr_30d"] > 2.0, -1, "H3_Retail_CLSR")
    hyps["H3b_retail_short_extreme"] = (df["z_clsr_30d"] < -1.5, +1, "H3_Retail_CLSR")
    hyps["H3b_retail_short_vextreme"] = (df["z_clsr_30d"] < -2.0, +1, "H3_Retail_CLSR")
    hyps["H3c_retail_surge_up"] = (df["d_clsr_24h"] > 0.15, -1, "H3_Retail_CLSR")
    hyps["H3c_retail_surge_dn"] = (df["d_clsr_24h"] < -0.15, +1, "H3_Retail_CLSR")
    hyps["H3d_retail_long_x_oi_up"] = (
        (df["z_clsr_30d"] > 1.25) & (df["z_d_oi_24h"] > 0.75),
        -1,
        "H3_Retail_CLSR",
    )
    hyps["H3d_retail_short_x_oi_up"] = (
        (df["z_clsr_30d"] < -1.25) & (df["z_d_oi_24h"] > 0.75),
        +1,
        "H3_Retail_CLSR",
    )

    # H4: Smart-Money vs Retail Positioning Divergence (mostly 2023-2024 due to 2022 nulls)
    hyps["H4a_smart_long_div"] = (df["z_smart_vs_retail_30d"] > 1.5, +1, "H4_Smart_vs_Retail")
    hyps["H4b_smart_short_div"] = (df["z_smart_vs_retail_30d"] < -1.5, -1, "H4_Smart_vs_Retail")
    hyps["H4c_top_pos_gt_cnt"] = (df["z_top_pos_vs_cnt_30d"] > 1.5, +1, "H4_Smart_vs_Retail")
    hyps["H4d_top_pos_lt_cnt"] = (df["z_top_pos_vs_cnt_30d"] < -1.5, -1, "H4_Smart_vs_Retail")
    hyps["H4e_top_pos_extreme_hi"] = (df["z_log_top_pos_30d"] > 1.5, +1, "H4_Smart_vs_Retail")
    hyps["H4e_top_pos_extreme_lo"] = (df["z_log_top_pos_30d"] < -1.5, -1, "H4_Smart_vs_Retail")

    # H5: Leverage-to-Liquidity Ratio (OI_value / 24h_quote_volume) Extremes
    hyps["H5a_high_lev_to_liq"] = (df["z_lev_to_liq_30d"] > 1.5, -1, "H5_Lev_to_Liq")
    hyps["H5a_vhigh_lev_to_liq"] = (df["z_lev_to_liq_30d"] > 2.0, -1, "H5_Lev_to_Liq")
    hyps["H5b_low_lev_to_liq"] = (df["z_lev_to_liq_30d"] < -1.5, +1, "H5_Lev_to_Liq")
    hyps["H5c_fragile_breakdown"] = (
        (df["z_lev_to_liq_30d"] > 1.0) & (df["ret_24h"] < -0.02),
        -1,
        "H5_Lev_to_Liq",
    )
    hyps["H5d_fragile_breakout"] = (
        (df["z_lev_to_liq_30d"] > 1.0) & (df["ret_24h"] > 0.02),
        +1,
        "H5_Lev_to_Liq",
    )

    # H6: OI + Taker Flow Imbalance & OI Velocity
    hyps["H6a_taker_buy_oi_up"] = (
        (df["z_taker_imb_24h"] > 1.5) & (df["z_d_oi_24h"] > 1.0),
        +1,
        "H6_OI_Taker_Flow",
    )
    hyps["H6b_taker_sell_oi_dn"] = (
        (df["z_taker_imb_24h"] < -1.5) & (df["z_d_oi_24h"] < -1.0),
        +1,
        "H6_OI_Taker_Flow",
    )
    hyps["H6c_taker_sell_oi_up"] = (
        (df["z_taker_imb_24h"] < -1.5) & (df["z_d_oi_24h"] > 1.0),
        +1,
        "H6_OI_Taker_Flow",
    )
    hyps["H6d_taker_buy_oi_dn"] = (
        (df["z_taker_imb_24h"] > 1.5) & (df["z_d_oi_24h"] < -1.0),
        +1,
        "H6_OI_Taker_Flow",
    )
    return hyps


def evaluate_signal(
    df: pd.DataFrame,
    mask: pd.Series,
    direction: int,
    horizon_h: int,
    freq: str,
) -> dict[str, Any]:
    """Compute overlapping + non-overlapping + yearly causal forward return statistics."""
    col = f"fwd_ret_{horizon_h}h"
    bph = 1 if freq == "1h" else 0.25
    h_bars = max(1, round(horizon_h * bph))

    valid = mask.fillna(False).to_numpy() & df[col].notna().to_numpy() & df["year"].isin([2022, 2023, 2024]).to_numpy()
    idxs = np.flatnonzero(valid)
    if len(idxs) < 10:
        return {"n_bars": len(idxs), "n_no": 0, "valid": False}

    signed_ret = direction * df[col].to_numpy()[idxs]
    uncond_mask = df[col].notna().to_numpy() & df["year"].isin([2022, 2023, 2024]).to_numpy()
    years = df["year"].to_numpy()

    # Excess return over same-year unconditional directional baseline
    yr_means = {
        y: float(np.mean(direction * df[col].to_numpy()[uncond_mask & (years == y)]))
        for y in (2022, 2023, 2024)
    }
    sel_years = years[idxs]
    excess_ret = np.array([signed_ret[i] - yr_means[int(sel_years[i])] for i in range(len(idxs))])

    # Non-overlapping episodes (cooldown = horizon)
    no_idxs = non_overlapping_subset(idxs, h_bars)
    no_ret = direction * df[col].to_numpy()[no_idxs]
    no_years = years[no_idxs]
    no_excess = np.array([no_ret[i] - yr_means[int(no_years[i])] for i in range(len(no_idxs))])

    by_year = {}
    for y in (2022, 2023, 2024):
        m_all = sel_years == y
        m_no = no_years == y
        by_year[str(y)] = {
            "n_bars": int(m_all.sum()),
            "mean_bps": round(float(np.mean(signed_ret[m_all]) * 1e4), 2) if m_all.sum() > 0 else None,
            "excess_bps": round(float(np.mean(excess_ret[m_all]) * 1e4), 2) if m_all.sum() > 0 else None,
            "n_no": int(m_no.sum()),
            "no_mean_bps": round(float(np.mean(no_ret[m_no]) * 1e4), 2) if m_no.sum() > 0 else None,
            "no_excess_bps": round(float(np.mean(no_excess[m_no]) * 1e4), 2) if m_no.sum() > 0 else None,
        }

    no_mean = float(np.mean(no_ret))
    no_sd = float(np.std(no_ret, ddof=1)) if len(no_ret) > 1 else 0.0
    no_t = float(no_mean / (no_sd / np.sqrt(len(no_ret)))) if no_sd > 0 else 0.0
    no_ex_mean = float(np.mean(no_excess))
    no_ex_sd = float(np.std(no_excess, ddof=1)) if len(no_excess) > 1 else 0.0
    no_ex_t = float(no_ex_mean / (no_ex_sd / np.sqrt(len(no_excess)))) if no_ex_sd > 0 else 0.0

    # Yearly sign consistency (both nominal direction and inverted direction)
    yr_no_means = [by_year[str(y)]["no_mean_bps"] for y in (2022, 2023, 2024) if by_year[str(y)]["n_no"] >= 3]
    n_yr_active = len(yr_no_means)
    yrs_pos = sum(1 for v in yr_no_means if v > 0)
    yrs_neg = sum(1 for v in yr_no_means if v < 0)
    yrs_gt20 = sum(1 for v in yr_no_means if v > 20.0)
    yrs_lt_m20 = sum(1 for v in yr_no_means if v < -20.0)

    return {
        "valid": True,
        "n_bars": len(idxs),
        "mean_bps": round(float(np.mean(signed_ret) * 1e4), 2),
        "median_bps": round(float(np.median(signed_ret) * 1e4), 2),
        "excess_bps": round(float(np.mean(excess_ret) * 1e4), 2),
        "hac_t": round(newey_west_tstat(signed_ret, h_bars), 2),
        "win_rate": round(float(np.mean(signed_ret > 0)), 4),
        "n_no": len(no_idxs),
        "no_mean_bps": round(no_mean * 1e4, 2),
        "no_median_bps": round(float(np.median(no_ret) * 1e4), 2),
        "no_excess_bps": round(no_ex_mean * 1e4, 2),
        "no_t": round(no_t, 2),
        "no_excess_t": round(no_ex_t, 2),
        "no_win_rate": round(float(np.mean(no_ret > 0)), 4),
        "n_yr_active": n_yr_active,
        "yrs_pos": yrs_pos,
        "yrs_neg": yrs_neg,
        "yrs_gt20": yrs_gt20,
        "yrs_lt_m20": yrs_lt_m20,
        "by_year": by_year,
    }


def run_l1_scan() -> dict[str, Any]:
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    raw = {sym: load_raw_symbol_discovery(sym) for sym in SYMBOLS}

    results: list[dict[str, Any]] = []
    uncond_baselines: dict[str, Any] = {}

    for freq in ("1h", "4h"):
        for sym in SYMBOLS:
            bars = resample_klines_5m(raw[sym]["kl5"], freq=freq)
            bars = attach_oi_asof(bars, raw[sym]["oi5"], extra_oi_latency_ms=0)
            df = add_oi_features(bars, freq=freq)

            # Record unconditional buy-and-hold baselines per year
            base_key = f"{sym}_{freq}"
            uncond_baselines[base_key] = {}
            for h in HORIZONS:
                sub = df[df["year"].isin([2022, 2023, 2024]) & df[f"fwd_ret_{h}h"].notna()]
                uncond_baselines[base_key][f"{h}h"] = {
                    "all_bps": round(float(sub[f"fwd_ret_{h}h"].mean() * 1e4), 2),
                    **{
                        str(y): round(float(sub.loc[sub["year"] == y, f"fwd_ret_{h}h"].mean() * 1e4), 2)
                        for y in (2022, 2023, 2024)
                    },
                }

            hyps = define_hypotheses(df)
            for hname, (mask, nom_dir, fam) in hyps.items():
                for h in HORIZONS:
                    st = evaluate_signal(df, mask, nom_dir, h, freq)
                    if not st.get("valid"):
                        continue
                    results.append(
                        {
                            "freq": freq,
                            "symbol": sym,
                            "family": fam,
                            "hypothesis": hname,
                            "nominal_dir": nom_dir,
                            "horizon_h": h,
                            **st,
                        }
                    )

    payload = {
        "tier": "discovery",
        "period": "2022-01..2024-12 (2021-12 warmup)",
        "oi_latency_ms": 300_000,
        "uncond_baselines": uncond_baselines,
        "n_rows": len(results),
        "results": results,
    }
    out_path = EVIDENCE_DIR / "l1_scan_results.json"
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    # Print ranked summary of candidates with |no_mean_bps| >= 25, n_no >= 15, and year-consistent sign
    df_res = pd.DataFrame(results)
    df_res["abs_no_bps"] = df_res["no_mean_bps"].abs()
    df_res["abs_no_t"] = df_res["no_t"].abs()
    df_res["abs_ex_t"] = df_res["no_excess_t"].abs()
    df_res["consistent_3yr"] = (df_res["n_yr_active"] == 3) & (
        (df_res["yrs_pos"] == 3) | (df_res["yrs_neg"] == 3)
    )
    df_res["consistent_2yr_h4"] = (df_res["family"] == "H4_Smart_vs_Retail") & (
        (df_res["n_yr_active"] >= 2) & ((df_res["yrs_pos"] == df_res["n_yr_active"]) | (df_res["yrs_neg"] == df_res["n_yr_active"]))
    )

    print("=== UNCONDITIONAL BUY-AND-HOLD BASELINE (1h, bps) ===")
    for sym in SYMBOLS:
        print(sym, uncond_baselines[f"{sym}_1h"])

    print("\n=== TOP YEAR-CONSISTENT L1 CANDIDATES (n_no >= 15, |no_mean_bps| >= 25, 3/3 yrs same sign or 2/2 for H4) ===")
    good = df_res[
        (df_res["n_no"] >= 15)
        & (df_res["abs_no_bps"] >= 25.0)
        & (df_res["consistent_3yr"] | df_res["consistent_2yr_h4"])
        & (df_res["abs_no_t"] >= 1.5)
    ].sort_values("abs_no_t", ascending=False)

    if good.empty:
        print("NONE matched strict filter!")
    else:
        for _, r in good.head(40).iterrows():
            by = r["by_year"]
            y_str = " ".join(
                f"{y}:{by[y]['no_mean_bps']}({by[y]['n_no']})" for y in ("2022", "2023", "2024")
            )
            eff_dir = "LONG" if (r["nominal_dir"] * np.sign(r["no_mean_bps"]) > 0) else "SHORT"
            print(
                f"{r['freq']} {r['symbol']:7s} {r['hypothesis']:28s} H={r['horizon_h']:3d}h "
                f"eff={eff_dir:5s} n_no={r['n_no']:3d} no_bps={r['no_mean_bps']:+7.1f} "
                f"ex_bps={r['no_excess_bps']:+7.1f} no_t={r['no_t']:+5.2f} ex_t={r['no_excess_t']:+5.2f} "
                f"hac_t={r['hac_t']:+5.2f} | {y_str}"
            )

    print("\n=== FAMILY-LEVEL SUMMARY (1h bars, best |no_t| per family x symbol with n_no >= 15) ===")
    sub1h = df_res[(df_res["freq"] == "1h") & (df_res["n_no"] >= 15)]
    for (fam, sym), g in sub1h.groupby(["family", "symbol"]):
        top = g.sort_values("abs_no_t", ascending=False).iloc[0]
        by = top["by_year"]
        y_str = " ".join(
            f"{y}:{by[y]['no_mean_bps']}({by[y]['n_no']})" for y in ("2022", "2023", "2024")
        )
        print(
            f"{fam:22s} {sym:7s} best={top['hypothesis']:28s} H={top['horizon_h']:3d}h "
            f"n_no={top['n_no']:3d} no_bps={top['no_mean_bps']:+7.1f} ex_bps={top['no_excess_bps']:+7.1f} "
            f"no_t={top['no_t']:+5.2f} ex_t={top['no_excess_t']:+5.2f} | {y_str}"
        )

    print(f"\nSaved full L1 scan to {out_path} ({len(results)} rows)")
    return payload


if __name__ == "__main__":
    run_l1_scan()
