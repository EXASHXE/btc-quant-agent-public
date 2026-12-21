"""L1 Stage-2 Deep Probe (0 L2 trials): Unconditional Drift Benchmark + Refined Structural Hypotheses.

Tests whether any genuine, excess-over-drift Swing/Range MR or Post-Capitulation Rebound
mechanism exists before spending L2 trial budget (T13, T14):
1. Unconditional Long-only drift benchmark (to verify true timing edge vs beta).
2. Band Re-Entry / Outer-Rejection Range MR (instead of breakout first-crossing).
3. Failed Breakdown (Spring / SFP) Long variants (3d/5d/7d/14d lows, 1-bar SFP vs 12h reclaim,
   with & without funding/OI/macro-regime conditioning).
4. Multi-day (12h-48h) Post-Capitulation Base Formation (avoiding 4h dead-cat bounces).
5. Macro-Regime Aligned Swing MR (Long oversold in non-waterfall / bull; Short failed breakouts
   strictly in macro bear `close < ema_720h`).
6. Cross-market Oversold vs BTC/Market Breadth Divergence (Relative Capitulation Reclaim).
"""

from __future__ import annotations

import json
import time
from typing import Any

import numpy as np
import pandas as pd
from quant_research.step4.lanes.w2_pa3_swing_mr.data_panel import (
    L1_HORIZONS_H,
    MAJORS,
    load_all_major_panels,
)
from quant_research.step4.lanes.w2_pa3_swing_mr.features import compute_swing_mr_features
from quant_research.step4.lanes.w2_pa3_swing_mr.l1_scan import (
    OUT_DIR,
    AxisSpec,
    _decluster_events,
    _s,
    _summarize_events,
)


def compute_unconditional_drift(feat_4h: dict[str, pd.DataFrame]) -> dict[str, Any]:
    """Compute unconditional non-overlapping Long gross/net return benchmark over 2022-2024."""
    out: dict[str, Any] = {}
    for h in L1_HORIZONS_H:
        frames = []
        for sym in MAJORS:
            df = feat_4h[sym]
            sig = np.ones(len(df), dtype="int64")
            ev = _decluster_events(df, sig, horizon_h=h, bar_hours=4)
            if not ev.empty:
                frames.append(ev)
        pooled = pd.concat(frames, ignore_index=True)
        out[f"{h}h"] = _summarize_events(pooled)
    return out


def build_stage2_specs() -> list[AxisSpec]:
    return [
        # 1. Band Re-Entry Range MR (enter ONLY when rejecting back inside band)
        AxisSpec(
            name="S1_REENTER_VWAP72_2S_4H",
            axis="S_BAND_REENTRY",
            timeframe="4h",
            description="4h Low-ER (er_168h<0.28) + outer 72h VWAP pierce & re-entry back inside (2-sided)",
            fn=lambda d: _s(
                (d["er_168h"] < 0.28) & (d["z_vwap_72h_reenter_low"] == 1.0) & (d["ret_4h"] > 0.0),
                (d["er_168h"] < 0.28) & (d["z_vwap_72h_reenter_high"] == 1.0) & (d["ret_4h"] < 0.0),
                d.index,
            ),
        ),
        AxisSpec(
            name="S2_REENTER_VWAP168_LONG_4H",
            axis="S_BAND_REENTRY",
            timeframe="4h",
            description="4h Low-ER (er_168h<0.30) + 168h VWAP lower band re-entry + ret_4h>0 (Long)",
            fn=lambda d: _s(
                (d["er_168h"] < 0.30) & (d["z_vwap_168h_reenter_low"] == 1.0) & (d["ret_4h"] > 0.0),
                None,
                d.index,
            ),
        ),
        # 2. Swing Failed-Breakdown (Spring / SFP) Long variants on 4h
        AxisSpec(
            name="S3_SFP_1BAR_LOW_7D_4H",
            axis="S_SFP_SPRING",
            timeframe="4h",
            description="4h 1-bar SFP below prior 7d (168h) low, close back above low (Long)",
            fn=lambda d: _s(d["sfp_low_168h"] == 1.0, None, d.index),
        ),
        AxisSpec(
            name="S4_SFP_1BAR_LOW_14D_4H",
            axis="S_SFP_SPRING",
            timeframe="4h",
            description="4h 1-bar SFP below prior 14d (336h) low, close back above low (Long)",
            fn=lambda d: _s(d["sfp_low_336h"] == 1.0, None, d.index),
        ),
        AxisSpec(
            name="S5_RECLAIM_LOW_5D_4H",
            axis="S_SFP_SPRING",
            timeframe="4h",
            description="4h Failed breakdown below 5d (120h) low + bullish close reclaim (Long)",
            fn=lambda d: _s((d["reclaimed_low_120h"] == 1.0) & (d["ret_4h"] > 0.0), None, d.index),
        ),
        AxisSpec(
            name="S6_RECLAIM_LOW_14D_4H",
            axis="S_SFP_SPRING",
            timeframe="4h",
            description="4h Failed breakdown below 14d (336h) low + bullish close reclaim (Long)",
            fn=lambda d: _s((d["reclaimed_low_336h"] == 1.0) & (d["ret_4h"] > 0.0), None, d.index),
        ),
        AxisSpec(
            name="S7_RECLAIM_7D_WICK_4H",
            axis="S_SFP_SPRING",
            timeframe="4h",
            description="4h Failed breakdown below 7d low + lower_wick>=0.25 + close>open (Long)",
            fn=lambda d: _s(
                (d["reclaimed_low_168h"] == 1.0) & (d["lower_wick_frac"] >= 0.25),
                None,
                d.index,
            ),
        ),
        AxisSpec(
            name="S8_RECLAIM_7D_NONCRASH_4H",
            axis="S_SFP_SPRING",
            timeframe="4h",
            description="4h Failed breakdown 7d low + NOT extreme vol waterfall (atr_24/168<1.5) (Long)",
            fn=lambda d: _s(
                (d["reclaimed_low_168h"] == 1.0)
                & (d["ret_4h"] > 0.0)
                & (d["atr_ratio_24_168"] < 1.5),
                None,
                d.index,
            ),
        ),
        AxisSpec(
            name="S9_RECLAIM_7D_FUNDNEG_4H",
            axis="S_SFP_SPRING",
            timeframe="4h",
            description="4h Failed breakdown 7d low + depressed funding (fr_z30d<0.0 or brd_ext_neg>0.05) (Long)",
            fn=lambda d: _s(
                (d["reclaimed_low_168h"] == 1.0)
                & (d["ret_4h"] > 0.0)
                & ((d["fr_sum_24h_z30d"] < 0.0) | (d["brd_pct_extreme_neg_funding"] > 0.05)),
                None,
                d.index,
            ),
        ),
        AxisSpec(
            name="S10_RECLAIM_7D_RANGE_4H",
            axis="S_SFP_SPRING",
            timeframe="4h",
            description="4h Failed breakdown 7d low ONLY in low-ER range (er_168h<0.30) (Long)",
            fn=lambda d: _s(
                (d["reclaimed_low_168h"] == 1.0)
                & (d["ret_4h"] > 0.0)
                & (d["er_168h"] < 0.30),
                None,
                d.index,
            ),
        ),
        # 3. Multi-day (12h-48h) Post-Capitulation Base Formation
        AxisSpec(
            name="S11_POSTCAP_12HBASE_4H",
            axis="S_MULTIDAY_CAP",
            timeframe="4h",
            description="4h Flush 12-48h ago (ret24z<-2.5 or ret72z<-2.5) + higher_low_12h + reclaim_vwap12 (Long)",
            fn=lambda d: _s(
                ((d["min_ret24z_lag12_48"] < -2.5) | (d["min_ret72z_lag12_48"] < -2.5))
                & (d["higher_low_12h"] == 1.0)
                & (d["reclaim_vwap12"] == 1.0)
                & (d["ret_4h"] > 0.0),
                None,
                d.index,
            ),
        ),
        AxisSpec(
            name="S12_POSTCAP_12HBASE_FUND_4H",
            axis="S_MULTIDAY_CAP",
            timeframe="4h",
            description="4h Flush 12-48h ago + funding washout (fr_z30d<-1.0) + higher_low_12h + ret_4h>0 (Long)",
            fn=lambda d: _s(
                ((d["min_ret24z_lag12_48"] < -2.0) | (d["min_ret72z_lag12_48"] < -2.0))
                & (d["fr_sum_24h_z30d"] < -1.0)
                & (d["higher_low_12h"] == 1.0)
                & (d["ret_4h"] > 0.0),
                None,
                d.index,
            ),
        ),
        # 4. Macro-Regime Aligned Swing MR (Long above 30d EMA, Short below 30d EMA)
        AxisSpec(
            name="S13_MACRO_ALIGN_PULLBACK_4H",
            axis="S_MACRO_SWING",
            timeframe="4h",
            description="4h Pullback MR aligned w/ 30d EMA: close>ema720 & z_vwap_72<-1.5 -> L; close<ema720 & z_vwap_72>+1.5 -> S",
            fn=lambda d: _s(
                (d["close"] > d["ema_720h"]) & (d["z_vwap_72h"] < -1.5) & (d["ret_4h"] > 0.0),
                (d["close"] < d["ema_720h"]) & (d["z_vwap_72h"] > 1.5) & (d["ret_4h"] < 0.0),
                d.index,
            ),
        ),
        AxisSpec(
            name="S14_MACRO_ALIGN_SFP_4H",
            axis="S_MACRO_SWING",
            timeframe="4h",
            description="4h Macro-aligned SFP: close>ema720 & reclaimed_low_168 -> L; close<ema720 & rejected_high_168 -> S",
            fn=lambda d: _s(
                (d["close"] > d["ema_720h"]) & (d["reclaimed_low_168h"] == 1.0) & (d["ret_4h"] > 0.0),
                (d["close"] < d["ema_720h"]) & (d["rejected_high_168h"] == 1.0) & (d["ret_4h"] < 0.0),
                d.index,
            ),
        ),
        AxisSpec(
            name="S15_BEAR_ONLY_BLOWOFF_S_4H",
            axis="S_MACRO_SWING",
            timeframe="4h",
            description="4h Short-only failed breakout/rip STRICTLY in macro bear (close<ema_720h & z_vwap_168>1.5 & ret4<0)",
            fn=lambda d: _s(
                None,
                (d["close"] < d["ema_720h"]) & (d["z_vwap_168h"] > 1.5) & (d["ret_4h"] < 0.0),
                d.index,
            ),
        ),
        # 5. Deep Pullback Reclaim in Uptrend / Range (Non-Waterfall Dip Reclaim)
        AxisSpec(
            name="S16_BULL_DIP_RECLAIM_4H",
            axis="S_MACRO_SWING",
            timeframe="4h",
            description="4h Long-only pullback reclaim in uptrend (close>ema_720h & z_vwap_72h<-1.6 & ret_4h>0)",
            fn=lambda d: _s(
                (d["close"] > d["ema_720h"]) & (d["z_vwap_72h"] < -1.6) & (d["ret_4h"] > 0.0),
                None,
                d.index,
            ),
        ),
    ]


def run_stage2_probe() -> dict[str, Any]:
    t0 = time.time()
    panels = load_all_major_panels(tier="discovery", include_l1_forward=True)
    feat_4h = {sym: compute_swing_mr_features(panels[sym].bars_4h, bar_hours=4) for sym in MAJORS}

    drift = compute_unconditional_drift(feat_4h)
    specs = build_stage2_specs()
    results: dict[str, Any] = {}

    for spec in specs:
        spec_res: dict[str, Any] = {
            "axis": spec.axis,
            "timeframe": spec.timeframe,
            "description": spec.description,
            "horizons": {},
        }
        for h in L1_HORIZONS_H:
            pooled_frames = []
            per_sym: dict[str, Any] = {}
            for sym in MAJORS:
                df = feat_4h[sym]
                sig = spec.fn(df).to_numpy(dtype="int64")
                ev = _decluster_events(df, sig, horizon_h=h, bar_hours=4)
                per_sym[sym] = _summarize_events(ev)
                if not ev.empty:
                    ev_c = ev.copy()
                    ev_c["symbol"] = sym
                    pooled_frames.append(ev_c)
            pooled = pd.concat(pooled_frames, ignore_index=True) if pooled_frames else pd.DataFrame()
            st = _summarize_events(pooled)
            # Excess gross over unconditional long drift (only informative for long-biased specs)
            drift_gross = drift[f"{h}h"]["mean_gross_bp"]
            st["excess_vs_uncond_long_bp"] = round(st["mean_gross_bp"] - drift_gross, 1)
            st["pos_syms"] = sum(
                1 for sym in MAJORS if per_sym[sym]["n"] > 0 and per_sym[sym]["mean_net_bp"] > 0.0
            )
            st["per_symbol"] = {
                sym: {
                    "n": per_sym[sym]["n"],
                    "net_bp": per_sym[sym]["mean_net_bp"],
                    "t_net": per_sym[sym]["t_net"],
                }
                for sym in MAJORS
            }
            spec_res["horizons"][f"{h}h"] = st
        results[spec.name] = spec_res

    payload = {
        "elapsed_s": round(time.time() - t0, 2),
        "unconditional_long_drift": drift,
        "specs": results,
    }
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "l1_stage2_probe.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def print_probe(payload: dict[str, Any]) -> None:
    print("\n=== UNCONDITIONAL LONG DRIFT BENCHMARK (BTC+ETH+SOL pooled, 2022-2024) ===")
    for h_key, st in payload["unconditional_long_drift"].items():
        by = st["by_year_net_bp"]
        print(
            f"  {h_key:4s} | N={st['n']:5d} | Gross={st['mean_gross_bp']:+6.1f}bp | "
            f"Net20={st['mean_net_bp']:+6.1f}bp | Fund={st['mean_fund_bp']:+5.1f}bp | "
            f"22/23/24 NetBp={by['2022']:+.0f}/{by['2023']:+.0f}/{by['2024']:+.0f}"
        )

    print(f"\n=== STAGE-2 STRUCTURAL PROBE (elapsed {payload['elapsed_s']}s) ===")
    hdr = (
        f"{'SPEC':28s} {'H':4s} | {'N':4s} {'Gross':>6s} {'NetBp':>6s} {'ExDrft':>6s} "
        f"{'tNet':>5s} {'WR':>5s} {'Yr+':>3s} {'Sy+':>3s} | "
        f"{'22/23/24 NetBp':20s} | {'Crash22':11s} | {'BTC/ETH/SOL bp'}"
    )
    print(hdr)
    print("-" * len(hdr))
    for name, obj in payload["specs"].items():
        for h_key, st in obj["horizons"].items():
            if st["n"] == 0:
                continue
            by = st["by_year_net_bp"]
            yr_s = f"{by['2022']:+.0f}/{by['2023']:+.0f}/{by['2024']:+.0f}"
            ps = st["per_symbol"]
            sy_s = f"{ps['BTCUSDT']['net_bp']:+.0f}/{ps['ETHUSDT']['net_bp']:+.0f}/{ps['SOLUSDT']['net_bp']:+.0f}"
            cr_s = f"{st['crash_2022_n']:2d}/{st['crash_2022_net_bp']:+.0f}"
            print(
                f"{name:28s} {h_key:4s} | {st['n']:4d} "
                f"{st['mean_gross_bp']:+6.0f} {st['mean_net_bp']:+6.0f} {st['excess_vs_uncond_long_bp']:+6.0f} "
                f"{st['t_net']:+5.2f} {st['win_rate']*100:4.1f}% "
                f"{st['pos_years']:3d} {st['pos_syms']:3d} | "
                f"{yr_s:20s} | {cr_s:11s} | {sy_s}"
            )
        print("-" * len(hdr))


if __name__ == "__main__":
    p = run_stage2_probe()
    print_probe(p)
