"""L1 Deep-Dive Diagnostic (0 L2 trials):
1. OI Latency Sensitivity (+0m, +10m, +15m, +1h extra latency) on top L1 mechanisms.
2. Orthogonality vs pure price momentum/mean-reversion (does OI/CLSR add genuine edge?).
3. Full 4-quadrant OI-Price matrix (Q1 vs Q2 vs Q3 vs Q4) across BTC/ETH/SOL.
4. Retail CLSR (H3) symmetric & asymmetric profile across horizons & thresholds.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pandas as pd
from quant_research.step4.lanes.w1_l2_oi.data import (
    SYMBOLS,
    add_oi_features,
    attach_oi_asof,
    load_raw_symbol_discovery,
    resample_klines_5m,
)
from quant_research.step4.lanes.w1_l2_oi.l1_scan import evaluate_signal

EVIDENCE_DIR = Path("/root/workspace/quant/evidence/PKG-STEP4-W1-L2-OI")


def run_deep_dive() -> None:
    raw = {sym: load_raw_symbol_discovery(sym) for sym in SYMBOLS}

    # --- 1. OI LATENCY SENSITIVITY ON TOP CANDIDATES (1h bars) ---
    print("=== 1. OI EXTRA LATENCY SENSITIVITY (+0m, +10m, +15m, +1h) ===")
    latencies = [0, 600_000, 900_000, 3_600_000]  # extra beyond baseline +5m
    lat_results: dict[str, Any] = {}

    specs = [
        ("H3b_clsr_short_ext_24h", "BTCUSDT", lambda d: d["z_clsr_30d"] < -1.5, +1, 24),
        ("H3b_clsr_short_ext_24h", "ETHUSDT", lambda d: d["z_clsr_30d"] < -1.5, +1, 24),
        ("H3b_clsr_short_ext_24h", "SOLUSDT", lambda d: d["z_clsr_30d"] < -1.5, +1, 24),
        ("H3b_clsr_short_ext_72h", "BTCUSDT", lambda d: d["z_clsr_30d"] < -1.5, +1, 72),
        ("H3b_clsr_short_ext_72h", "ETHUSDT", lambda d: d["z_clsr_30d"] < -1.5, +1, 72),
        ("H3b_clsr_short_ext_72h", "SOLUSDT", lambda d: d["z_clsr_30d"] < -1.5, +1, 72),
        ("H3a_clsr_long_ext_24h", "BTCUSDT", lambda d: d["z_clsr_30d"] > 1.5, -1, 24),
        ("H3a_clsr_long_ext_24h", "ETHUSDT", lambda d: d["z_clsr_30d"] > 1.5, -1, 24),
        ("H3a_clsr_long_ext_24h", "SOLUSDT", lambda d: d["z_clsr_30d"] > 1.5, -1, 24),
        ("H3a_clsr_long_ext_72h", "BTCUSDT", lambda d: d["z_clsr_30d"] > 1.5, -1, 72),
        ("H3a_clsr_long_ext_72h", "ETHUSDT", lambda d: d["z_clsr_30d"] > 1.5, -1, 72),
        ("H3a_clsr_long_ext_72h", "SOLUSDT", lambda d: d["z_clsr_30d"] > 1.5, -1, 72),
        ("H3d_retlong_oiup_72h", "SOLUSDT", lambda d: (d["z_clsr_30d"] > 1.25) & (d["z_d_oi_24h"] > 0.75), -1, 72),
        ("H3d_retshort_oiup_24h", "SOLUSDT", lambda d: (d["z_clsr_30d"] < -1.25) & (d["z_d_oi_24h"] > 0.75), +1, 24),
        ("H2_Q2_short_sqz_72h", "BTCUSDT", lambda d: (d["z_ret_72h"] > 0.75) & (d["z_d_oi_72h"] < -0.75), +1, 72),
        ("H2_Q2_short_sqz_72h", "ETHUSDT", lambda d: (d["z_ret_72h"] > 0.75) & (d["z_d_oi_72h"] < -0.75), +1, 72),
        ("H2_Q2_short_sqz_72h", "SOLUSDT", lambda d: (d["z_ret_72h"] > 0.75) & (d["z_d_oi_72h"] < -0.75), +1, 72),
        ("H1a_flush_4h_12h", "BTCUSDT", lambda d: (d["z_d_oi_4h"] < -2.0) & (d["ret_4h"] < -0.015), +1, 12),
        ("H1a_flush_4h_12h", "ETHUSDT", lambda d: (d["z_d_oi_4h"] < -2.0) & (d["ret_4h"] < -0.015), +1, 12),
        ("H1a_flush_4h_12h", "SOLUSDT", lambda d: (d["z_d_oi_4h"] < -2.0) & (d["ret_4h"] < -0.015), +1, 12),
        ("H1a_flush_4h_24h", "SOLUSDT", lambda d: (d["z_d_oi_4h"] < -2.0) & (d["ret_4h"] < -0.015), +1, 24),
        ("H4c_top_pos_gt_cnt_24h", "SOLUSDT", lambda d: d["z_top_pos_vs_cnt_30d"] > 1.5, +1, 24),
        ("H4c_top_pos_gt_cnt_72h", "BTCUSDT", lambda d: d["z_top_pos_vs_cnt_30d"] > 1.5, +1, 72),
    ]

    # Precompute 1h feature dfs per (sym, latency)
    dfs: dict[tuple[str, int], pd.DataFrame] = {}
    for sym in SYMBOLS:
        base_bars = resample_klines_5m(raw[sym]["kl5"], freq="1h")
        for lat in latencies:
            b = attach_oi_asof(base_bars, raw[sym]["oi5"], extra_oi_latency_ms=lat)
            dfs[(sym, lat)] = add_oi_features(b, freq="1h")

    for name, sym, fn, d_sign, hor in specs:
        row_str = f"{name:24s} {sym:7s} "
        lat_map = {}
        for lat in latencies:
            st = evaluate_signal(dfs[(sym, lat)], fn(dfs[(sym, lat)]), d_sign, hor, "1h")
            lbl = f"+{lat // 60_000}m"
            lat_map[lbl] = {
                "n_no": st.get("n_no"),
                "no_bps": st.get("no_mean_bps"),
                "ex_bps": st.get("no_excess_bps"),
                "no_t": st.get("no_t"),
                "by_year": {y: st["by_year"][y]["no_mean_bps"] for y in ("2022", "2023", "2024")} if st.get("valid") else {},
            }
            row_str += f" {lbl}:{st.get('no_mean_bps', 0):+6.1f}bp(t={st.get('no_t', 0):+4.2f},n={st.get('n_no', 0):3d}) |"
        lat_results[f"{name}__{sym}"] = lat_map
        print(row_str)

    # --- 2. ORTHOGONALITY: CLSR vs PURE PRICE MOMENTUM, AND OI-PRICE QUADRANTS ---
    print("\n=== 2. ORTHOGONALITY CHECK (1h, baseline latency) ===")
    ortho_results: dict[str, Any] = {}
    for sym in SYMBOLS:
        df = dfs[(sym, 0)]
        sub = df[df["year"].isin([2022, 2023, 2024])].copy()
        corr_24 = sub["z_clsr_30d"].corr(sub["ret_24h"])
        corr_72 = sub["z_clsr_30d"].corr(sub["ret_72h"])
        corr_doi = sub["z_clsr_30d"].corr(sub["z_d_oi_24h"])
        print(f"\n--- {sym}: corr(z_clsr_30d, ret_24h)={corr_24:+.3f}, ret_72h={corr_72:+.3f}, z_d_oi_24h={corr_doi:+.3f} ---")

        # Compare pure price momentum vs CLSR vs CLSR orthogonalized on ret_72h
        # Compute rolling causal residual of z_clsr_30d on z_ret_72h (simple orthogonal proxy: z_clsr + z_ret_72h? wait corr is negative!)
        # Actually test 4 cells: (z_clsr < -1.5) split by (ret_72h > 0) vs (ret_72h <= 0), AND pure (z_ret_72h > 1.5) vs (z_clsr < -1.5)
        checks = [
            ("Pure_Mom_zret72>1.5 -> LONG (24h)", df["z_ret_72h"] > 1.5, +1, 24),
            ("Pure_Mom_zret72>1.5 -> LONG (72h)", df["z_ret_72h"] > 1.5, +1, 72),
            ("Pure_Dip_zret72<-1.5 -> SHORT (24h)", df["z_ret_72h"] < -1.5, -1, 24),
            ("Pure_Dip_ret4h<-1.5% -> LONG (12h)", df["ret_4h"] < -0.015, +1, 12),
            ("Flush_ret4h<-1.5%&z_doi4<-2 -> LONG (12h)", (df["ret_4h"] < -0.015) & (df["z_d_oi_4h"] < -2.0), +1, 12),
            ("NoFlush_ret4h<-1.5%&z_doi4>0 -> LONG (12h)", (df["ret_4h"] < -0.015) & (df["z_d_oi_4h"] > 0.0), +1, 12),
            ("CLSR<-1.5 ALL -> LONG (24h)", df["z_clsr_30d"] < -1.5, +1, 24),
            ("CLSR<-1.5 & ret72>0 -> LONG (24h)", (df["z_clsr_30d"] < -1.5) & (df["ret_72h"] > 0), +1, 24),
            ("CLSR<-1.5 & ret72<=0 -> LONG (24h)", (df["z_clsr_30d"] < -1.5) & (df["ret_72h"] <= 0), +1, 24),
            ("CLSR<-1.5 & zret72<1.0 -> LONG (24h)", (df["z_clsr_30d"] < -1.5) & (df["z_ret_72h"] < 1.0), +1, 24),
            ("CLSR>+1.5 ALL -> SHORT (24h)", df["z_clsr_30d"] > 1.5, -1, 24),
            ("CLSR>+1.5 & ret72<0 -> SHORT (24h)", (df["z_clsr_30d"] > 1.5) & (df["ret_72h"] < 0), -1, 24),
            ("CLSR>+1.5 & ret72>=0 -> SHORT (24h)", (df["z_clsr_30d"] > 1.5) & (df["ret_72h"] >= 0), -1, 24),
            ("Q1_ret72>0.75 & doi72>0.75 -> LONG (72h)", (df["z_ret_72h"] > 0.75) & (df["z_d_oi_72h"] > 0.75), +1, 72),
            ("Q2_ret72>0.75 & doi72<-0.75 -> LONG (72h)", (df["z_ret_72h"] > 0.75) & (df["z_d_oi_72h"] < -0.75), +1, 72),
            ("Q3_ret72<-0.75 & doi72>0.75 -> LONG (72h)", (df["z_ret_72h"] < -0.75) & (df["z_d_oi_72h"] > 0.75), +1, 72),
            ("Q4_ret72<-0.75 & doi72<-0.75 -> LONG (72h)", (df["z_ret_72h"] < -0.75) & (df["z_d_oi_72h"] < -0.75), +1, 72),
        ]
        ortho_results[sym] = {}
        for label, m, sgn, hor in checks:
            st = evaluate_signal(df, m, sgn, hor, "1h")
            ortho_results[sym][label] = st
            if st.get("valid"):
                by = st["by_year"]
                ystr = " ".join(f"{y}:{by[y]['no_mean_bps']}({by[y]['n_no']})" for y in ("2022", "2023", "2024"))
                print(
                    f"  {label:43s} n={st['n_no']:3d} no_bps={st['no_mean_bps']:+7.1f} "
                    f"ex={st['no_excess_bps']:+7.1f} t={st['no_t']:+5.2f} | {ystr}"
                )
            else:
                print(f"  {label:43s} INSUFFICIENT (n={st.get('n_bars', 0)})")

    out_path = EVIDENCE_DIR / "l1_deep_dive.json"
    out_path.write_text(
        json.dumps({"latency_sensitivity": lat_results, "orthogonality": ortho_results}, indent=2),
        encoding="utf-8",
    )
    print(f"\nSaved deep dive to {out_path}")


if __name__ == "__main__":
    run_deep_dive()
