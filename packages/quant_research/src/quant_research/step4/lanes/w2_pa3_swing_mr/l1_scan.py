"""L1 Scan (0 L2 trials) for FAM-07 / W2-PA3 Swing / Range Trading & Post-Capitulation MR.

Evaluates 6 distinct causal MR axes (+ naive dip-buy control) across BTC/ETH/SOL on 1h & 4h bars
over Discovery (2022-01..2024-12, 2021-12 warmup):
- Forward horizons: 4h, 12h, 24h, 72h, 168h (strictly k+1 open entry + exact settled funding)
- Declustered (non-overlapping cooldown = horizon) event statistics so t-stats are not inflated
- Net of 20 bp RT Taker cost (10 bp/side)
- 2022/2023/2024 yearly stability, BTC/ETH/SOL cross-asset consistency, L vs S split, and
  2022 crash-onset (Luna/Celsius/FTX) stress diagnostic.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from quant_research.step4.lanes.w2_pa3_swing_mr.data_panel import (
    EVAL_START_MS,
    L1_HORIZONS_H,
    MAJORS,
    load_all_major_panels,
)
from quant_research.step4.lanes.w2_pa3_swing_mr.features import compute_swing_mr_features

OUT_DIR = Path("/root/workspace/quant/evidence/PKG-STEP4-W2-PA3-SWING-MR")
COST_RT_BP: float = 20.0
COST_RT_DEC: float = COST_RT_BP / 10_000.0

# Major 2022 crash windows (UTC ms) to test knife-avoidance directly
CRASH_WINDOWS_2022: tuple[tuple[str, int, int], ...] = (
    (
        "Luna_May22",
        int(pd.Timestamp("2022-05-05T00:00:00Z").value // 1_000_000),
        int(pd.Timestamp("2022-05-16T00:00:00Z").value // 1_000_000),
    ),
    (
        "Celsius_Jun22",
        int(pd.Timestamp("2022-06-10T00:00:00Z").value // 1_000_000),
        int(pd.Timestamp("2022-06-21T00:00:00Z").value // 1_000_000),
    ),
    (
        "FTX_Nov22",
        int(pd.Timestamp("2022-11-06T00:00:00Z").value // 1_000_000),
        int(pd.Timestamp("2022-11-16T00:00:00Z").value // 1_000_000),
    ),
)


@dataclass(frozen=True)
class AxisSpec:
    name: str
    axis: str
    timeframe: str  # "1h" or "4h"
    description: str
    fn: Callable[[pd.DataFrame], pd.Series]


def _s(cond_long: pd.Series | None, cond_short: pd.Series | None, index: pd.Index) -> pd.Series:
    out = pd.Series(0, index=index, dtype="int64")
    if cond_long is not None:
        out = out.mask(cond_long.fillna(False), 1)
    if cond_short is not None:
        out = out.mask(cond_short.fillna(False), -1)
    if cond_long is not None and cond_short is not None:
        both = cond_long.fillna(False) & cond_short.fillna(False)
        out = out.mask(both, 0)
    return out


def build_l1_specs() -> list[AxisSpec]:
    """Define 1 naive control + 6 distinct causal Swing/Range & Post-Capitulation MR axes."""
    specs: list[AxisSpec] = [
        # Control: Naive first-crossing dip buy (Wave 1 failure benchmark)
        AxisSpec(
            name="CTRL_NAIVE_DIP_1H",
            axis="CTRL",
            timeframe="1h",
            description="Control: Naive first-crossing ret_24h_z < -2.5 -> Long (no knife filter)",
            fn=lambda d: _s(d["ret_24h_z"] < -2.5, None, d.index),
        ),
        # --- AXIS A: Range-Regime Swing Trading (ER / Chop gated VWAP/Keltner MR) ---
        AxisSpec(
            name="A1_RANGE_VWAP_2S_1H",
            axis="A_RANGE_REGIME",
            timeframe="1h",
            description="Low-ER range (er_168h<0.22, |trend_z_168h|<1.2, atr_24/168<1.35) + |z_vwap_72h|>1.8 fade (2-sided)",
            fn=lambda d: _s(
                (d["er_168h"] < 0.22)
                & (d["trend_z_168h"].abs() < 1.2)
                & (d["atr_ratio_24_168"] < 1.35)
                & (d["z_vwap_72h"] < -1.8),
                (d["er_168h"] < 0.22)
                & (d["trend_z_168h"].abs() < 1.2)
                & (d["atr_ratio_24_168"] < 1.35)
                & (d["z_vwap_72h"] > 1.8),
                d.index,
            ),
        ),
        AxisSpec(
            name="A2_RANGE_VWAP_LONG_1H",
            axis="A_RANGE_REGIME",
            timeframe="1h",
            description="Low-ER range (er_168h<0.22, |trend_z_168h|<1.2, atr_24/168<1.35) + z_vwap_72h<-1.8 (Long only)",
            fn=lambda d: _s(
                (d["er_168h"] < 0.22)
                & (d["trend_z_168h"].abs() < 1.2)
                & (d["atr_ratio_24_168"] < 1.35)
                & (d["z_vwap_72h"] < -1.8),
                None,
                d.index,
            ),
        ),
        AxisSpec(
            name="A3_RANGE_VWAP_SHORT_1H",
            axis="A_RANGE_REGIME",
            timeframe="1h",
            description="Low-ER range (er_168h<0.22, |trend_z_168h|<1.2, atr_24/168<1.35) + z_vwap_72h>+1.8 (Short only)",
            fn=lambda d: _s(
                None,
                (d["er_168h"] < 0.22)
                & (d["trend_z_168h"].abs() < 1.2)
                & (d["atr_ratio_24_168"] < 1.35)
                & (d["z_vwap_72h"] > 1.8),
                d.index,
            ),
        ),
        AxisSpec(
            name="A4_RANGE_CHOP_VWAP_4H",
            axis="A_RANGE_REGIME",
            timeframe="4h",
            description="4h Choppiness-gated range (chop_168h>55, atr_24/168<1.3) + |z_vwap_168h|>1.7 fade (2-sided)",
            fn=lambda d: _s(
                (d["chop_168h"] > 55.0)
                & (d["atr_ratio_24_168"] < 1.30)
                & (d["z_vwap_168h"] < -1.7),
                (d["chop_168h"] > 55.0)
                & (d["atr_ratio_24_168"] < 1.30)
                & (d["z_vwap_168h"] > 1.7),
                d.index,
            ),
        ),
        # --- AXIS B: Post-Capitulation Stabilization Rebound ---
        AxisSpec(
            name="B1_POSTCAP_HL_RECLAIM_1H",
            axis="B_POST_CAP_STAB",
            timeframe="1h",
            description="Lag 4-24h flush (min_ret24z<-2.5) + higher_low_4h + atr_contract<0.75 + ret_4h>0 + reclaim_vwap12 -> Long",
            fn=lambda d: _s(
                (d["min_ret24z_lag4_24"] < -2.5)
                & (d["higher_low_4h"] == 1.0)
                & (d["atr_contract_4_24"] < 0.75)
                & (d["ret_4h"] > 0.0)
                & (d["reclaim_vwap12"] == 1.0),
                None,
                d.index,
            ),
        ),
        AxisSpec(
            name="B2_POSTCAP_72H_STAB_4H",
            axis="B_POST_CAP_STAB",
            timeframe="4h",
            description="4h Lag 4-36h 72h-flush (min_ret72z<-2.2) + higher_low_4h + ret_4h>0 + pos_in_36h_rng>0.30 -> Long",
            fn=lambda d: _s(
                (d["min_ret72z_lag4_36"] < -2.2)
                & (d["higher_low_4h"] == 1.0)
                & (d["ret_4h"] > 0.0)
                & (d["pos_in_36h_rng"] > 0.30),
                None,
                d.index,
            ),
        ),
        AxisSpec(
            name="B3_POSTCAP_STRICT_VOLC_1H",
            axis="B_POST_CAP_STAB",
            timeframe="1h",
            description="Deep flush (ret24z<-2.8 or ret72z<-2.5, lag 4-36h) + higher_low_8h + atr_contract<0.65 + ret_4h>0 -> Long",
            fn=lambda d: _s(
                ((d["min_ret24z_lag4_24"] < -2.8) | (d["min_ret72z_lag4_36"] < -2.5))
                & (d["higher_low_8h"] == 1.0)
                & (d["atr_contract_4_24"] < 0.65)
                & (d["ret_4h"] > 0.0),
                None,
                d.index,
            ),
        ),
        # --- AXIS C: Swing Failed-Breakdown / Failed-Breakout Reclaim (Liquidity Sweep) ---
        AxisSpec(
            name="C1_SWING_FAIL_LONG_4H",
            axis="C_SWING_FAIL_RECLAIM",
            timeframe="4h",
            description="4h Failed breakdown below prior 7d (168h) low + bullish close reclaim -> Long",
            fn=lambda d: _s(
                (d["reclaimed_low_168h"] == 1.0) & (d["ret_4h"] > 0.0),
                None,
                d.index,
            ),
        ),
        AxisSpec(
            name="C2_SWING_FAIL_SHORT_4H",
            axis="C_SWING_FAIL_RECLAIM",
            timeframe="4h",
            description="4h Failed breakout above prior 7d (168h) high + bearish close reject -> Short",
            fn=lambda d: _s(
                None,
                (d["rejected_high_168h"] == 1.0) & (d["ret_4h"] < 0.0),
                d.index,
            ),
        ),
        AxisSpec(
            name="C3_SWING_FAIL_2S_4H",
            axis="C_SWING_FAIL_RECLAIM",
            timeframe="4h",
            description="4h Two-sided 7d (168h) failed breakdown (Long) / failed breakout (Short)",
            fn=lambda d: _s(
                (d["reclaimed_low_168h"] == 1.0) & (d["ret_4h"] > 0.0),
                (d["rejected_high_168h"] == 1.0) & (d["ret_4h"] < 0.0),
                d.index,
            ),
        ),
        AxisSpec(
            name="C4_SWING_FAIL_14D_2S_4H",
            axis="C_SWING_FAIL_RECLAIM",
            timeframe="4h",
            description="4h Two-sided 14d (336h) failed breakdown (Long) / failed breakout (Short)",
            fn=lambda d: _s(
                (d["reclaimed_low_336h"] == 1.0) & (d["ret_4h"] > 0.0),
                (d["rejected_high_336h"] == 1.0) & (d["ret_4h"] < 0.0),
                d.index,
            ),
        ),
        # --- AXIS D: Upside Blowoff Exhaustion Fade & Climax Reversal ---
        AxisSpec(
            name="D1_BLOWOFF_FADE_SHORT_1H",
            axis="D_BLOWOFF_EXHAUST",
            timeframe="1h",
            description="Lag 4-24h upside climax (ret24z>2.5, atr_12/168>1.4) + lower_high_4h + ret_4h<0 + reject_vwap12 -> Short",
            fn=lambda d: _s(
                None,
                (d["max_ret24z_lag4_24"] > 2.5)
                & (d["atr_ratio_12_168"] > 1.4)
                & (d["lower_high_4h"] == 1.0)
                & (d["ret_4h"] < 0.0)
                & (d["reject_vwap12"] == 1.0),
                d.index,
            ),
        ),
        AxisSpec(
            name="D2_CLIMAX_2S_1H",
            axis="D_BLOWOFF_EXHAUST",
            timeframe="1h",
            description="Two-sided stabilized climax: B1 post-cap Long + D1 blowoff fade Short",
            fn=lambda d: _s(
                (d["min_ret24z_lag4_24"] < -2.5)
                & (d["higher_low_4h"] == 1.0)
                & (d["atr_contract_4_24"] < 0.75)
                & (d["ret_4h"] > 0.0)
                & (d["reclaim_vwap12"] == 1.0),
                (d["max_ret24z_lag4_24"] > 2.5)
                & (d["atr_ratio_12_168"] > 1.4)
                & (d["lower_high_4h"] == 1.0)
                & (d["ret_4h"] < 0.0)
                & (d["reject_vwap12"] == 1.0),
                d.index,
            ),
        ),
        AxisSpec(
            name="D3_BLOWOFF_72H_SHORT_4H",
            axis="D_BLOWOFF_EXHAUST",
            timeframe="4h",
            description="4h Lag 4-36h 72h upside blowoff (max_ret72z>2.5) + lower_high_4h + ret_4h<0 -> Short",
            fn=lambda d: _s(
                None,
                (d["max_ret72z_lag4_36"] > 2.5)
                & (d["lower_high_4h"] == 1.0)
                & (d["ret_4h"] < 0.0),
                d.index,
            ),
        ),
        # --- AXIS E: 24-Symbol PIT Breadth-Conditioned MR ---
        AxisSpec(
            name="E1_BREADTH_CAP_TURN_1H",
            axis="E_BREADTH_COND_MR",
            timeframe="1h",
            description="24-sym washout 4-24h ago (pos24<=0.12 & med24<-5%) + breadth turn (pos4h>=0.55 & ret4h>0) -> Long",
            fn=lambda d: _s(
                (d["brd_min_pos24_lag4_24"] <= 0.12)
                & (d["brd_min_med24_lag4_24"] < -0.05)
                & (d["brd_pct_pos_ret_4h"] >= 0.55)
                & (d["ret_4h"] > 0.0),
                None,
                d.index,
            ),
        ),
        AxisSpec(
            name="E2_BREADTH_BLOWOFF_TURN_1H",
            axis="E_BREADTH_COND_MR",
            timeframe="1h",
            description="24-sym euphoria 4-24h ago (pos24>=0.90 & med24>+5%) + breadth rollover (pos4h<=0.40 & ret4h<0) -> Short",
            fn=lambda d: _s(
                None,
                (d["brd_max_pos24_lag4_24"] >= 0.90)
                & (d["brd_max_med24_lag4_24"] > 0.05)
                & (d["brd_pct_pos_ret_4h"] <= 0.40)
                & (d["ret_4h"] < 0.0),
                d.index,
            ),
        ),
        AxisSpec(
            name="E3_BREADTH_RANGE_2S_1H",
            axis="E_BREADTH_COND_MR",
            timeframe="1h",
            description="Breadth-neutral range (0.25<=brd_pos72<=0.75, er_168h<0.25) + |z_vwap_72h|>1.8 fade (2-sided)",
            fn=lambda d: _s(
                (d["brd_pct_pos_ret_72h"] >= 0.25)
                & (d["brd_pct_pos_ret_72h"] <= 0.75)
                & (d["er_168h"] < 0.25)
                & (d["z_vwap_72h"] < -1.8),
                (d["brd_pct_pos_ret_72h"] >= 0.25)
                & (d["brd_pct_pos_ret_72h"] <= 0.75)
                & (d["er_168h"] < 0.25)
                & (d["z_vwap_72h"] > 1.8),
                d.index,
            ),
        ),
        # --- AXIS F: OI-Flush & Funding-Washout Stabilized Rebound ---
        AxisSpec(
            name="F1_OIFLUSH_STAB_LONG_1H",
            axis="F_OI_FUND_EXHAUST",
            timeframe="1h",
            description="OI flush (oi_min_chg24<-8% or oi_z<-1.8) + ret24z<-1.8 lag + higher_low_4h + ret_4h>0 -> Long",
            fn=lambda d: _s(
                ((d["oi_min_chg24_lag0_24"] < -0.08) | (d["oi_min_z_0_24"] < -1.8))
                & (d["min_ret24z_lag4_24"] < -1.8)
                & (d["higher_low_4h"] == 1.0)
                & (d["ret_4h"] > 0.0),
                None,
                d.index,
            ),
        ),
        AxisSpec(
            name="F2_OIFUND_WASHOUT_STAB_1H",
            axis="F_OI_FUND_EXHAUST",
            timeframe="1h",
            description="Funding washout (fr_z30d<-1.5 or brd_ext_neg>0.20) + OI drop<-5% + higher_low_4h + ret_4h>0 -> Long",
            fn=lambda d: _s(
                ((d["fr_sum_24h_z30d"] < -1.5) | (d["brd_pct_extreme_neg_funding"] > 0.20))
                & ((d["oi_min_chg24_lag0_24"] < -0.05) | (d["brd_min_oichg24_0_24"] < -0.05))
                & (d["higher_low_4h"] == 1.0)
                & (d["ret_4h"] > 0.0),
                None,
                d.index,
            ),
        ),
        AxisSpec(
            name="F3_OICROWD_BLOWOFF_SHORT_1H",
            axis="F_OI_FUND_EXHAUST",
            timeframe="1h",
            description="Crowded longs (oi_chg24>+8%, fr_z30d>+1.5, ret24z>+1.8 lag) + lower_high_4h + ret_4h<0 -> Short",
            fn=lambda d: _s(
                None,
                (d["oi_max_chg24_lag0_24"] > 0.08)
                & (d["fr_sum_24h_z30d"] > 1.5)
                & (d["max_ret24z_lag4_24"] > 1.8)
                & (d["lower_high_4h"] == 1.0)
                & (d["ret_4h"] < 0.0),
                d.index,
            ),
        ),
    ]
    return specs


def _decluster_events(
    df: pd.DataFrame,
    sig: np.ndarray,
    *,
    horizon_h: int,
    bar_hours: int,
) -> pd.DataFrame:
    """Select strictly non-overlapping events (cooldown = horizon_h) on eval rows (>= 2022-01-01)."""
    col_g = f"fwd_gross_{horizon_h}h"
    col_p = f"fwd_price_{horizon_h}h"
    col_f = f"fwd_fund_{horizon_h}h"
    if col_g not in df.columns:
        return pd.DataFrame()

    open_ms = df["open_ms"].to_numpy(dtype="int64")
    entry_ms = df["l1_entry_ms"].to_numpy(dtype="int64")
    gross_l = df[col_g].to_numpy(dtype="float64")
    price_l = df[col_p].to_numpy(dtype="float64")
    fund_l = df[col_f].to_numpy(dtype="float64")
    step = max(1, horizon_h // bar_hours)

    rows: list[dict[str, Any]] = []
    next_allowed = 0
    n = len(df)
    for k in range(n):
        if k < next_allowed:
            continue
        if open_ms[k] < EVAL_START_MS:
            continue
        s = int(sig[k])
        if s == 0:
            continue
        gl = gross_l[k]
        if not np.isfinite(gl):
            continue
        g_dir = float(s) * float(gl)
        p_dir = float(s) * float(price_l[k])
        f_dir = float(s) * float(fund_l[k])
        net_dir = g_dir - COST_RT_DEC
        rows.append(
            {
                "open_ms": int(open_ms[k]),
                "entry_ms": int(entry_ms[k]),
                "side": s,
                "gross_ret": g_dir,
                "price_ret": p_dir,
                "fund_ret": f_dir,
                "net_ret": net_dir,
            }
        )
        next_allowed = k + step
    return pd.DataFrame(rows)


def _summarize_events(ev: pd.DataFrame) -> dict[str, Any]:
    if ev.empty:
        return {
            "n": 0,
            "mean_gross_bp": 0.0,
            "mean_net_bp": 0.0,
            "mean_fund_bp": 0.0,
            "t_net": 0.0,
            "t_gross": 0.0,
            "win_rate": 0.0,
            "by_year_net_bp": {"2022": 0.0, "2023": 0.0, "2024": 0.0},
            "by_year_n": {"2022": 0, "2023": 0, "2024": 0},
            "pos_years": 0,
            "crash_2022_n": 0,
            "crash_2022_net_bp": 0.0,
        }
    n = len(ev)
    net = ev["net_ret"].to_numpy(dtype="float64")
    gross = ev["gross_ret"].to_numpy(dtype="float64")
    fund = ev["fund_ret"].to_numpy(dtype="float64")
    mean_net = float(np.mean(net))
    mean_gross = float(np.mean(gross))
    sd_net = float(np.std(net, ddof=1)) if n > 1 else 0.0
    sd_gross = float(np.std(gross, ddof=1)) if n > 1 else 0.0
    t_net = float(mean_net / (sd_net / np.sqrt(n))) if sd_net > 0 else 0.0
    t_gross = float(mean_gross / (sd_gross / np.sqrt(n))) if sd_gross > 0 else 0.0

    yrs = pd.to_datetime(ev["entry_ms"].to_numpy(dtype="int64"), unit="ms", utc=True).year.to_numpy()
    by_yr_bp: dict[str, float] = {}
    by_yr_n: dict[str, int] = {}
    pos_years = 0
    for y in (2022, 2023, 2024):
        m = yrs == y
        cnt = int(m.sum())
        by_yr_n[str(y)] = cnt
        bp = float(np.mean(net[m]) * 1e4) if cnt > 0 else 0.0
        by_yr_bp[str(y)] = round(bp, 1)
        if cnt > 0 and bp > 0.0:
            pos_years += 1

    # 2022 crash windows check
    ems = ev["entry_ms"].to_numpy(dtype="int64")
    crash_mask = np.zeros(n, dtype=bool)
    for _, lo_ms, hi_ms in CRASH_WINDOWS_2022:
        crash_mask |= (ems >= lo_ms) & (ems <= hi_ms)
    cn = int(crash_mask.sum())
    c_bp = float(np.mean(net[crash_mask]) * 1e4) if cn > 0 else 0.0

    return {
        "n": int(n),
        "mean_gross_bp": round(mean_gross * 1e4, 1),
        "mean_net_bp": round(mean_net * 1e4, 1),
        "mean_fund_bp": round(float(np.mean(fund)) * 1e4, 1),
        "t_net": round(t_net, 2),
        "t_gross": round(t_gross, 2),
        "win_rate": round(float(np.mean(net > 0.0)), 4),
        "by_year_net_bp": by_yr_bp,
        "by_year_n": by_yr_n,
        "pos_years": int(pos_years),
        "crash_2022_n": cn,
        "crash_2022_net_bp": round(c_bp, 1),
    }


def run_l1_scan() -> dict[str, Any]:
    t0 = time.time()
    panels = load_all_major_panels(tier="discovery", include_l1_forward=True)
    feat_1h = {sym: compute_swing_mr_features(panels[sym].bars_1h, bar_hours=1) for sym in MAJORS}
    feat_4h = {sym: compute_swing_mr_features(panels[sym].bars_4h, bar_hours=4) for sym in MAJORS}

    specs = build_l1_specs()
    results: dict[str, Any] = {}

    for spec in specs:
        bh = 1 if spec.timeframe == "1h" else 4
        data_map = feat_1h if bh == 1 else feat_4h
        horizons = [h for h in L1_HORIZONS_H if h % bh == 0]
        spec_res: dict[str, Any] = {
            "axis": spec.axis,
            "timeframe": spec.timeframe,
            "description": spec.description,
            "horizons": {},
        }
        for h in horizons:
            pooled_frames: list[pd.DataFrame] = []
            per_sym: dict[str, Any] = {}
            for sym in MAJORS:
                df = data_map[sym]
                sig = spec.fn(df).to_numpy(dtype="int64")
                ev = _decluster_events(df, sig, horizon_h=h, bar_hours=bh)
                per_sym[sym] = _summarize_events(ev)
                if not ev.empty:
                    ev_c = ev.copy()
                    ev_c["symbol"] = sym
                    pooled_frames.append(ev_c)
            pooled = pd.concat(pooled_frames, ignore_index=True) if pooled_frames else pd.DataFrame()
            pooled_sum = _summarize_events(pooled)
            pos_syms = sum(
                1 for sym in MAJORS if per_sym[sym]["n"] > 0 and per_sym[sym]["mean_net_bp"] > 0.0
            )
            pooled_sum["pos_syms"] = int(pos_syms)
            pooled_sum["per_symbol"] = {
                sym: {
                    "n": per_sym[sym]["n"],
                    "net_bp": per_sym[sym]["mean_net_bp"],
                    "t_net": per_sym[sym]["t_net"],
                }
                for sym in MAJORS
            }
            spec_res["horizons"][f"{h}h"] = pooled_sum
        results[spec.name] = spec_res

    elapsed = round(time.time() - t0, 2)
    payload = {
        "lane": "FAM-07 / W2-PA3-SWING-RANGE-MR",
        "tier": "discovery (2022-01..2024-12, 2021-12 warmup)",
        "cost_rt_bp": COST_RT_BP,
        "elapsed_s": elapsed,
        "specs": results,
    }
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "l1_scan_results.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def print_l1_summary(payload: dict[str, Any]) -> None:
    print(f"\n=== W2-PA3 L1 SCAN SUMMARY (elapsed {payload['elapsed_s']}s, net of 20bp RT + exact funding) ===")
    hdr = (
        f"{'SPEC':28s} {'TF':2s} {'H':4s} | {'N':4s} {'Gross':>6s} {'NetBp':>6s} "
        f"{'tNet':>5s} {'WR':>5s} {'Yr+':>3s} {'Sy+':>3s} | "
        f"{'22/23/24 NetBp':20s} | {'Crash22(N/bp)':14s} | {'BTC/ETH/SOL bp'}"
    )
    print(hdr)
    print("-" * len(hdr))
    for name, obj in payload["specs"].items():
        # Print best horizon (by t_net) AND 24h / 72h / 168h overview
        for h_key, st in obj["horizons"].items():
            if st["n"] == 0:
                continue
            by = st["by_year_net_bp"]
            yr_s = f"{by['2022']:+.0f}/{by['2023']:+.0f}/{by['2024']:+.0f}"
            ps = st["per_symbol"]
            sy_s = f"{ps['BTCUSDT']['net_bp']:+.0f}/{ps['ETHUSDT']['net_bp']:+.0f}/{ps['SOLUSDT']['net_bp']:+.0f}"
            cr_s = f"{st['crash_2022_n']:2d}/{st['crash_2022_net_bp']:+.0f}"
            print(
                f"{name:28s} {obj['timeframe']:2s} {h_key:4s} | {st['n']:4d} "
                f"{st['mean_gross_bp']:+6.0f} {st['mean_net_bp']:+6.0f} "
                f"{st['t_net']:+5.2f} {st['win_rate']*100:4.1f}% "
                f"{st['pos_years']:3d} {st['pos_syms']:3d} | "
                f"{yr_s:20s} | {cr_s:14s} | {sy_s}"
            )
        print("-" * len(hdr))


if __name__ == "__main__":
    res = run_l1_scan()
    print_l1_summary(res)
