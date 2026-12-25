"""L1 Deep-Dive Diagnostic (0 L2 trials) for FAM-04 top L1 candidates.

Decomposes:
1) Sub-axis A (RV pairs): drift-adjusted alpha, Long vs Short by year (2022/2023/2024),
   Price vs Funding contribution, across ALL 3 pairs (ETH/BTC, SOL/BTC, SOL/ETH).
2) Sub-axis B (24-sym breadth):
   - Mechanism of b_ret_disp_24h (capitulation bounce vs breakout thrust vs own-vol proxy)
   - Mechanism of b_crowd_comp (altcoin funding + OI + perp-spot CVD crowding reversal)
   - Long vs Short by year (2022/2023/2024), Price vs Funding, median vs mean (outlier check).
"""

from __future__ import annotations

import numpy as np
import pandas as pd
from quant_research.step4.compute_gate import pinned_thread_env, tier1_light_slot
from quant_research.step4.lanes.common.eval_harness import (
    HOUR_MS,
    FundingLedger,
    causal_asof_join,
)
from quant_research.step4.lanes.w1_l4_rv.l1_scan import (
    BREADTH_PARQUET,
    EVAL_START_MS,
    PAIRS,
    causal_zscore,
    compute_exact_forward_returns,
    newey_west_tstat,
)
from quant_research.step4.lanes.w1_l4_rv.majors_panel import MAJORS, build_and_cache_majors


def _summarize_buckets(
    z: pd.Series,
    price_ret: pd.Series,
    fund_ret: pd.Series,
    years: np.ndarray,
    open_ms: np.ndarray,
    horizon_h: int,
    *,
    z_thr: float = 1.25,
    step_h: int = 4,
    label: str = "",
) -> None:
    tot = price_ret + fund_ret
    zv = z.to_numpy(dtype="float64")
    pv = price_ret.to_numpy(dtype="float64")
    fv = fund_ret.to_numpy(dtype="float64")
    tv = tot.to_numpy(dtype="float64")
    valid = np.isfinite(zv) & np.isfinite(tv)
    lag = max(1, horizon_h // step_h)

    # Unconditional drift by year
    u_all = float(np.mean(tv[valid]) * 1e4)
    u_yr = {
        yr: float(np.mean(tv[valid & (years == yr)]) * 1e4)
        for yr in (2022, 2023, 2024)
    }

    hi = valid & (zv >= z_thr)
    lo = valid & (zv <= -z_thr)
    print(f"\n--- {label} (H={horizon_h}h, uncond_drift={u_all:+.1f}bp [22:{u_yr[2022]:+.0f} 23:{u_yr[2023]:+.0f} 24:{u_yr[2024]:+.0f}]) ---")
    for name, m in (("HIGH z>=+1.25 (go LONG)", hi), ("LOW  z<=-1.25 (go LONG)", lo)):
        if m.sum() < 10:
            print(f"  {name}: n={m.sum()} (too few)")
            continue
        mu_t, t_t = newey_west_tstat(tv[m], lag)
        mu_p = float(np.mean(pv[m]))
        mu_f = float(np.mean(fv[m]))
        med_t = float(np.median(tv[m]))
        # Leave-best-month-out check
        months = pd.to_datetime(open_ms[m], unit="ms", utc=True).strftime("%Y-%m").to_numpy()
        m_df = pd.DataFrame({"m": months, "r": tv[m]})
        m_grp = m_df.groupby("m")["r"].sum()
        # Drift-adjusted excess return
        ex = tv[m] - np.array([u_yr[y] / 1e4 for y in years[m]])
        ex_mu, ex_t = newey_west_tstat(ex, lag)
        yr_str = " ".join(
            f"{yr}:{float(np.mean(tv[m & (years == yr)])*1e4):+.0f}(n={(m & (years == yr)).sum()})"
            if (m & (years == yr)).any()
            else f"{yr}:na(0)"
            for yr in (2022, 2023, 2024)
        )
        # Concentration: share of total sum from top-1 month
        tot_sum = float(np.sum(tv[m]))
        top_m_name = m_grp.abs().idxmax()
        top_m_val = float(m_grp.loc[top_m_name])
        print(
            f"  {name}: n={m.sum():4d} | tot={mu_t*1e4:+6.1f}bp (px={mu_p*1e4:+6.1f}, fund={mu_f*1e4:+5.1f}, med={med_t*1e4:+5.1f}) "
            f"| HAC_t={t_t:+5.2f} | drift_adj={ex_mu*1e4:+6.1f}bp(t={ex_t:+5.2f}) | top_mo={top_m_name}({top_m_val/max(abs(tot_sum),1e-9):+.0%}) | [{yr_str}]"
        )


def main() -> None:
    with tier1_light_slot(requested_workers=2, timeout_s=300.0), pinned_thread_env(1):
        panels, fundings = build_and_cache_majors(force=False)
        breadth = pd.read_parquet(BREADTH_PARQUET)
        fwd_map = {
            sym: compute_exact_forward_returns(panels[sym], FundingLedger(fundings[sym]), (24, 72, 168))
            for sym in MAJORS
        }

    print("=" * 100)
    print("PART 1: SUB-AXIS A (MAJORS RV PAIRS) — DRIFT-ADJUSTED & LONG/SHORT/YEAR DECOMPOSITION")
    print("=" * 100)
    for pair_name, sym_a, sym_b in PAIRS:
        pa, pb = panels[sym_a], panels[sym_b]
        fa = fwd_map[sym_a].rename(columns={c: f"{c}_a" for c in fwd_map[sym_a].columns if c.startswith("fwd_")})
        fb = fwd_map[sym_b].rename(columns={c: f"{c}_b" for c in fwd_map[sym_b].columns if c.startswith("fwd_")})
        df = pa.merge(pb, on=["open_ms", "available_ms"], suffixes=("_a", "_b"))
        df = df.merge(fa.drop(columns=["decision_ms"]), on="open_ms")
        df = df.merge(fb.drop(columns=["decision_ms"]), on="open_ms")
        df = df.loc[df["open_ms"] >= EVAL_START_MS].iloc[::4].reset_index(drop=True)
        yrs = pd.to_datetime(df["open_ms"], unit="ms", utc=True).dt.year.to_numpy(dtype="int64")
        oms = df["open_ms"].to_numpy(dtype="int64")

        sigs = {
            "rv_top_ls": df["log_top_ls_a"] - df["log_top_ls_b"],
            "rv_global_ls": df["log_global_ls_a"] - df["log_global_ls_b"],
            "rv_prem_72h": df["prem_mean_72h_a"] - df["prem_mean_72h_b"],
            "rv_fund_72h": df["fund_sum_72h_a"] - df["fund_sum_72h_b"],
            "rv_crowd_comp": (
                causal_zscore(df["prem_mean_72h_a"] - df["prem_mean_72h_b"], 180, 48)
                + causal_zscore(df["log_top_ls_a"] - df["log_top_ls_b"], 180, 48)
                + causal_zscore(df["log_global_ls_a"] - df["log_global_ls_b"], 180, 48)
            ) / 3.0,
        }
        for sname in ("rv_top_ls", "rv_prem_72h", "rv_crowd_comp"):
            z = causal_zscore(sigs[sname], 180, 48) if sname != "rv_crowd_comp" else sigs[sname]
            for h in (72, 168):
                px_r = 0.5 * (df[f"fwd_price_{h}h_a"] - df[f"fwd_price_{h}h_b"])
                fn_r = 0.5 * (df[f"fwd_fund_long_{h}h_a"] - df[f"fwd_fund_long_{h}h_b"])
                _summarize_buckets(z, px_r, fn_r, yrs, oms, h, label=f"{pair_name} | {sname}")

    print("\n" + "=" * 100)
    print("PART 2: SUB-AXIS B (24-SYM BREADTH -> MAJORS) — MECHANISM DISSECTION")
    print("=" * 100)
    btc = panels["BTCUSDT"][["open_ms", "available_ms", "perp_close"]].copy()
    b_join = causal_asof_join(
        btc.rename(columns={"available_ms": "decision_ms"}),
        breadth,
        decision_col="decision_ms",
        feature_avail_col="available_ms",
        tolerance_ms=HOUR_MS,
        label="breadth",
    )
    b_join["b_med_fund_72h"] = b_join["median_funding_rate"].rolling(72, min_periods=24).mean()
    b_join["b_med_cvd_diff_24h"] = b_join["median_perp_spot_cvd_diff_24h"]
    b_join["b_med_oi_24h"] = b_join["median_oi_chg_24h"].clip(-0.3, 0.3)
    b_join["b_crowd_comp"] = (
        causal_zscore(b_join["b_med_fund_72h"], 720, 168)
        + causal_zscore(b_join["pct_oi_expanding_24h"], 720, 168)
        + causal_zscore(b_join["b_med_cvd_diff_24h"], 720, 168)
    ) / 3.0

    # Check what market state accompanies high b_ret_disp_24h!
    b4 = b_join.loc[b_join["open_ms"] >= EVAL_START_MS].iloc[::4].reset_index(drop=True)
    z_disp = causal_zscore(b4["ret_dispersion_24h"], 180, 48)
    hi_disp = z_disp >= 1.25
    lo_disp = z_disp <= -1.25
    print("\n[DISSECTION OF b_ret_disp_24h REGIME ON 4h GRID]")
    print(f"  High disp (z>=1.25, n={hi_disp.sum()}): mean median_ret_24h={b4.loc[hi_disp, 'median_ret_24h'].mean()*1e4:+.1f}bp, "
          f"pct_down_days={(b4.loc[hi_disp, 'median_ret_24h'] < 0).mean():.1%}, "
          f"mean pct_pos_24h={b4.loc[hi_disp, 'pct_pos_ret_24h'].mean():.2f}, "
          f"mean ext_neg_fund={b4.loc[hi_disp, 'pct_extreme_neg_funding'].mean():.2f}")
    print(f"  Low  disp (z<=-1.25, n={lo_disp.sum()}): mean median_ret_24h={b4.loc[lo_disp, 'median_ret_24h'].mean()*1e4:+.1f}bp, "
          f"pct_down_days={(b4.loc[lo_disp, 'median_ret_24h'] < 0).mean():.1%}, "
          f"mean pct_pos_24h={b4.loc[lo_disp, 'pct_pos_ret_24h'].mean():.2f}")

    # Split high dispersion into UP-market vs DOWN-market dispersion & compare vs own realized vol!
    for sym in MAJORS:
        p = panels[sym][["open_ms", "perp_close", "rvol_168h"]].copy()
        p["ret_24h"] = p["perp_close"].pct_change(24)
        p["rvol_24h"] = np.log(p["perp_close"] / p["perp_close"].shift(1)).rolling(24).std() * np.sqrt(24)
        df = p.merge(fwd_map[sym].drop(columns=["decision_ms"]), on="open_ms")
        df = df.merge(
            b_join[["open_ms", "ret_dispersion_24h", "median_ret_24h", "funding_dispersion", "b_crowd_comp", "b_med_cvd_diff_24h", "b_med_fund_72h", "pct_oi_expanding_24h"]],
            on="open_ms",
        )
        df = df.loc[df["open_ms"] >= EVAL_START_MS].iloc[::4].reset_index(drop=True)
        yrs = pd.to_datetime(df["open_ms"], unit="ms", utc=True).dt.year.to_numpy(dtype="int64")
        oms = df["open_ms"].to_numpy(dtype="int64")

        z_d = causal_zscore(df["ret_dispersion_24h"], 180, 48)
        z_v = causal_zscore(df["rvol_24h"], 180, 48)
        print(f"\n[{sym} — HIGH DISPERSION SPLIT: DOWN-MKT vs UP-MKT vs OWN-RVOL_24H (H=24h, 72h)]")
        for h in (24, 72):
            tv = df[f"fwd_total_long_{h}h"].to_numpy(dtype="float64")
            for tag, m in [
                ("HighDisp ALL", (z_d >= 1.25).to_numpy()),
                ("HighDisp & MedRet<0 (crash/flush)", ((z_d >= 1.25) & (df["median_ret_24h"] < 0)).to_numpy()),
                ("HighDisp & MedRet>=0 (breakout)", ((z_d >= 1.25) & (df["median_ret_24h"] >= 0)).to_numpy()),
                ("HighOwnVol24h ALL (vol proxy)", (z_v >= 1.25).to_numpy()),
                ("HighOwnVol24h & Ret24h<0", ((z_v >= 1.25) & (df["ret_24h"] < 0)).to_numpy()),
            ]:
                m = m & np.isfinite(tv)
                mu, t = newey_west_tstat(tv[m], max(1, h // 4))
                ys = " ".join(
                    f"{yr}:{float(np.mean(tv[m & (yrs == yr)])*1e4):+.0f}"
                    if (m & (yrs == yr)).any()
                    else f"{yr}:na"
                    for yr in (2022, 2023, 2024)
                )
                print(f"  H={h:2d}h | {tag:34s} | n={m.sum():4d} | mu={mu*1e4:+6.1f}bp | HAC_t={t:+5.2f} | [{ys}]")

        # Also decompose b_crowd_comp and b_fund_disp
        _summarize_buckets(
            df["b_crowd_comp"],
            df["fwd_price_72h"],
            df["fwd_fund_long_72h"],
            yrs,
            oms,
            72,
            z_thr=1.0,
            label=f"{sym} | b_crowd_comp (z_thr=1.0)",
        )
        _summarize_buckets(
            causal_zscore(df["funding_dispersion"], 180, 48),
            df["fwd_price_24h"],
            df["fwd_fund_long_24h"],
            yrs,
            oms,
            24,
            z_thr=1.25,
            label=f"{sym} | b_fund_disp",
        )


if __name__ == "__main__":
    main()
