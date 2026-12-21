"""L1 scale-invariant ablation & plateau scan for FAM-05 / W2-PA1-TREND-PULLBACK (0 L2 trials).

Tests:
1. Timeframe-invariant Standardized Efficiency Ratio (SER = dir_er * sqrt(W)) plateau sweep
   across 1h and 4h bars to verify monotonicity vs small-sample luck.
2. Mechanism ablation: Pure Trend vs Trend + Pullback (no reclaim) vs Trend + Pullback + Reclaim.
3. Conditioning comparison: Pure PA vs 24-sym PIT Breadth vs LSR vs Spot Absorption.
4. Asymmetric Long vs Short and BTC/ETH/SOL breakdowns + BTC spot promo audit.
"""

from __future__ import annotations

import json
from typing import Any

import numpy as np
import pandas as pd
from quant_research.step4.compute_gate import pinned_thread_env, tier1_light_slot
from quant_research.step4.lanes.w2_pa1_pullback import SYMBOLS
from quant_research.step4.lanes.w2_pa1_pullback.data_panel import (
    EVIDENCE_DIR,
    load_symbol_panel,
)
from quant_research.step4.lanes.w2_pa1_pullback.features import add_price_action_features
from quant_research.step4.lanes.w2_pa1_pullback.l1_scan import (
    evaluate_axis_on_panels,
)


def _add_scale_invariant_features(df: pd.DataFrame, bar_hours: int) -> pd.DataFrame:
    out = add_price_action_features(df, bar_hours)
    bpd = max(1, round(24 / bar_hours))
    # Standardized Efficiency Ratio (random-walk invariant ~ O(1))
    for days in (5, 7, 10, 14):
        w = days * bpd
        path = out["close"].diff().abs().rolling(w, min_periods=w).sum().replace(0.0, np.nan)
        net = out["close"] - out["close"].shift(w)
        out[f"ser_{days}d"] = (net / path) * np.sqrt(float(w))

    # Daily-scale volatility pullback (exact same economic magnitude on 1h and 4h)
    daily_vol_px = out["unit_risk_pct"] * out["close"]
    w_12h = max(2, round(12 / bar_hours))
    w_24h = max(3, bpd)
    w_48h = max(6, 2 * bpd)
    hh_48h_prev = out["high"].shift(1).rolling(w_48h, min_periods=w_24h).max()
    ll_48h_prev = out["low"].shift(1).rolling(w_48h, min_periods=w_24h).min()
    out["pb_dn_dvol"] = (hh_48h_prev - out["low"]) / daily_vol_px.replace(0.0, np.nan)
    out["pb_up_dvol"] = (out["high"] - ll_48h_prev) / daily_vol_px.replace(0.0, np.nan)
    out["pb_dn_dvol_12h"] = out["pb_dn_dvol"].rolling(w_12h, min_periods=1).max()
    out["pb_up_dvol_12h"] = out["pb_up_dvol"].rolling(w_12h, min_periods=1).max()

    # 24h return normalized by daily vol
    out["ret_24h_dvol"] = (out["close"] / out["close"].shift(w_24h) - 1.0) / out["unit_risk_pct"]
    out["ret_12h_dvol"] = (out["close"] / out["close"].shift(w_12h) - 1.0) / out["unit_risk_pct"]
    return out


def _make_ser_sweep_specs() -> dict[str, Any]:
    specs = {}

    # 1) SER threshold plateau with Pullback + Reclaim (EMA12h or PrevHi/Lo)
    for ser_th in (1.25, 1.50, 1.75, 2.00, 2.25, 2.50):
        def _fn(df: pd.DataFrame, th: float = ser_th) -> np.ndarray:
            up = (df["ser_10d"] >= th) & (df["ema_5d"] > df["ema_14d"])
            dn = (df["ser_10d"] <= -th) & (df["ema_5d"] < df["ema_14d"])
            l_pb = (df["z_pb_36h_min_12h"] <= -0.8) & (df["reclaim_ema12h"] | df["reclaim_prev_hi"])
            s_pb = (df["z_pb_36h_max_12h"] >= 0.8) & (df["reject_ema12h"] | df["reject_prev_lo"])
            sig = np.zeros(len(df), dtype="int8")
            sig[(up & l_pb).fillna(False).to_numpy()] = 1
            sig[(dn & s_pb).fillna(False).to_numpy()] = -1
            return sig
        specs[f"SER10_{ser_th:.2f}_ZPB08_REC"] = _fn

    # 2) Mechanism ablation at SER >= 1.75 and 2.00:
    # (a) Pure Trend Control (no pullback)
    for ser_th in (1.75, 2.00):
        def _trend_only(df: pd.DataFrame, th: float = ser_th) -> np.ndarray:
            up = (df["ser_10d"] >= th) & (df["ema_5d"] > df["ema_14d"])
            dn = (df["ser_10d"] <= -th) & (df["ema_5d"] < df["ema_14d"])
            sig = np.zeros(len(df), dtype="int8")
            sig[up.fillna(False).to_numpy()] = 1
            sig[dn.fillna(False).to_numpy()] = -1
            return sig
        specs[f"CTRL_TREND_SER{ser_th:.2f}"] = _trend_only

        # (b) Trend + Pullback WITHOUT reclaim (catch falling knife)
        def _pb_norec(df: pd.DataFrame, th: float = ser_th) -> np.ndarray:
            up = (df["ser_10d"] >= th) & (df["ema_5d"] > df["ema_14d"])
            dn = (df["ser_10d"] <= -th) & (df["ema_5d"] < df["ema_14d"])
            l_pb = (df["z_pb_36h"] <= -1.0) | (df["pb_dn_dvol"] >= 1.2)
            s_pb = (df["z_pb_36h"] >= 1.0) | (df["pb_up_dvol"] >= 1.2)
            sig = np.zeros(len(df), dtype="int8")
            sig[(up & l_pb).fillna(False).to_numpy()] = 1
            sig[(dn & s_pb).fillna(False).to_numpy()] = -1
            return sig
        specs[f"PB_NOREC_SER{ser_th:.2f}"] = _pb_norec

        # (c) Trend + Daily-Vol Pullback + Reclaim
        def _pb_dvol_rec(df: pd.DataFrame, th: float = ser_th) -> np.ndarray:
            up = (df["ser_10d"] >= th) & (df["ema_5d"] > df["ema_14d"])
            dn = (df["ser_10d"] <= -th) & (df["ema_5d"] < df["ema_14d"])
            l_pb = (df["pb_dn_dvol_12h"] >= 1.0) & (df["reclaim_ema12h"] | df["reclaim_prev_hi"])
            s_pb = (df["pb_up_dvol_12h"] >= 1.0) & (df["reject_ema12h"] | df["reject_prev_lo"])
            sig = np.zeros(len(df), dtype="int8")
            sig[(up & l_pb).fillna(False).to_numpy()] = 1
            sig[(dn & s_pb).fillna(False).to_numpy()] = -1
            return sig
        specs[f"PB_DVOL_REC_SER{ser_th:.2f}"] = _pb_dvol_rec

        # (d) Trend + RSI Pullback & Turn
        def _pb_rsi(df: pd.DataFrame, th: float = ser_th) -> np.ndarray:
            up = (df["ser_10d"] >= th) & (df["ema_5d"] > df["ema_14d"])
            dn = (df["ser_10d"] <= -th) & (df["ema_5d"] < df["ema_14d"])
            l_pb = (df["rsi_14_min_12h"] <= 42.0) & (df["rsi_14"] > df["rsi_14"].shift(1)) & (df["close"] > df["open"])
            s_pb = (df["rsi_14_max_12h"] >= 58.0) & (df["rsi_14"] < df["rsi_14"].shift(1)) & (df["close"] < df["open"])
            sig = np.zeros(len(df), dtype="int8")
            sig[(up & l_pb).fillna(False).to_numpy()] = 1
            sig[(dn & s_pb).fillna(False).to_numpy()] = -1
            return sig
        specs[f"PB_RSI_SER{ser_th:.2f}"] = _pb_rsi

    # 3) Conditioning overlays on top of SER>=1.75 + ZPB/DVOL Pullback + Reclaim
    def _base_pb_rec(df: pd.DataFrame, th: float = 1.75) -> tuple[pd.Series, pd.Series]:
        up = (df["ser_10d"] >= th) & (df["ema_5d"] > df["ema_14d"])
        dn = (df["ser_10d"] <= -th) & (df["ema_5d"] < df["ema_14d"])
        l_pb = ((df["z_pb_36h_min_12h"] <= -0.8) | (df["pb_dn_dvol_12h"] >= 1.0)) & (
            df["reclaim_ema12h"] | df["reclaim_prev_hi"]
        )
        s_pb = ((df["z_pb_36h_max_12h"] >= 0.8) | (df["pb_up_dvol_12h"] >= 1.0)) & (
            df["reject_ema12h"] | df["reject_prev_lo"]
        )
        return (up & l_pb).fillna(False), (dn & s_pb).fillna(False)

    def _cond_pure(df: pd.DataFrame) -> np.ndarray:
        l_m, s_m = _base_pb_rec(df, 1.75)
        sig = np.zeros(len(df), dtype="int8")
        sig[l_m.to_numpy()] = 1
        sig[s_m.to_numpy()] = -1
        return sig
    specs["COND_0_PURE_SER175"] = _cond_pure

    def _cond_breadth_align(df: pd.DataFrame) -> np.ndarray:
        l_m, s_m = _base_pb_rec(df, 1.75)
        b_l = (df["pct_pos_ret_72h"] >= 0.55).fillna(False)
        b_s = (df["pct_pos_ret_72h"] <= 0.45).fillna(False)
        sig = np.zeros(len(df), dtype="int8")
        sig[(l_m & b_l).to_numpy()] = 1
        sig[(s_m & b_s).to_numpy()] = -1
        return sig
    specs["COND_1_BREADTH72"] = _cond_breadth_align

    def _cond_breadth_flush(df: pd.DataFrame) -> np.ndarray:
        l_m, s_m = _base_pb_rec(df, 1.75)
        b_l = ((df["pct_pos_ret_72h"] >= 0.50) & (df["breadth_24h_min_12h"] <= 0.45)).fillna(False)
        b_s = ((df["pct_pos_ret_72h"] <= 0.50) & (df["breadth_24h_max_12h"] >= 0.55)).fillna(False)
        sig = np.zeros(len(df), dtype="int8")
        sig[(l_m & b_l).to_numpy()] = 1
        sig[(s_m & b_s).to_numpy()] = -1
        return sig
    specs["COND_2_BREADTH_FLUSH"] = _cond_breadth_flush

    def _cond_lsr_contra(df: pd.DataFrame) -> np.ndarray:
        l_m, s_m = _base_pb_rec(df, 1.75)
        c_l = (df["lsr_z_14d"] <= 0.5).fillna(False)
        c_s = (df["lsr_z_14d"] >= -0.5).fillna(False)
        sig = np.zeros(len(df), dtype="int8")
        sig[(l_m & c_l).to_numpy()] = 1
        sig[(s_m & c_s).to_numpy()] = -1
        return sig
    specs["COND_3_LSR_CONTRA"] = _cond_lsr_contra

    def _cond_spot_absorb(df: pd.DataFrame) -> np.ndarray:
        l_m, s_m = _base_pb_rec(df, 1.75)
        c_l = (df["spot_absorb_z_14d"] >= 0.0).fillna(False)
        c_s = (df["spot_absorb_z_14d"] <= 0.0).fillna(False)
        sig = np.zeros(len(df), dtype="int8")
        sig[(l_m & c_l).to_numpy()] = 1
        sig[(s_m & c_s).to_numpy()] = -1
        return sig
    specs["COND_4_SPOT_ABSORB"] = _cond_spot_absorb

    def _cond_spot_strong_4h(df: pd.DataFrame) -> np.ndarray:
        # Purely checking A7_SPOT_ABSORB_PB without strict SER to compare
        up = (df["ema_5d"] > df["ema_14d"]) & (df["ser_7d"] >= 1.25)
        dn = (df["ema_5d"] < df["ema_14d"]) & (df["ser_7d"] <= -1.25)
        l_m = up & (df["pb_dn_dvol_12h"] >= 0.8) & (df["reclaim_ema12h"] | df["reclaim_prev_hi"]) & (df["spot_absorb_z_14d"] >= 0.5)
        s_m = dn & (df["pb_up_dvol_12h"] >= 0.8) & (df["reject_ema12h"] | df["reject_prev_lo"]) & (df["spot_absorb_z_14d"] <= -0.5)
        sig = np.zeros(len(df), dtype="int8")
        sig[l_m.fillna(False).to_numpy()] = 1
        sig[s_m.fillna(False).to_numpy()] = -1
        return sig
    specs["COND_5_SPOT_STRONG"] = _cond_spot_strong_4h

    # 4) Asymmetric Long-Only pullback in structural uptrend vs Short-Only in high-SER downtrend
    def _asym_ser(df: pd.DataFrame) -> np.ndarray:
        # Uptrend pullbacks require moderate SER>=1.5; Downtrend bear-rally shorts require strong SER<=-2.0
        up = (df["ser_10d"] >= 1.50) & (df["ema_5d"] > df["ema_14d"])
        dn = (df["ser_10d"] <= -2.00) & (df["ema_5d"] < df["ema_14d"])
        l_pb = ((df["z_pb_36h_min_12h"] <= -0.8) | (df["pb_dn_dvol_12h"] >= 1.0)) & (
            df["reclaim_ema12h"] | df["reclaim_prev_hi"]
        )
        s_pb = ((df["z_pb_36h_max_12h"] >= 0.8) | (df["pb_up_dvol_12h"] >= 1.0)) & (
            df["reject_ema12h"] | df["reject_prev_lo"]
        )
        sig = np.zeros(len(df), dtype="int8")
        sig[(up & l_pb).fillna(False).to_numpy()] = 1
        sig[(dn & s_pb).fillna(False).to_numpy()] = -1
        return sig
    specs["ASYM_L150_S200_REC"] = _asym_ser

    return specs


def run_deep_probe() -> dict[str, Any]:
    specs = _make_ser_sweep_specs()
    out: dict[str, Any] = {"bar_hours": {}}
    with tier1_light_slot(requested_workers=2, timeout_s=360.0), pinned_thread_env(1):
        for bh in (1, 4):
            panels = {}
            for sym in SYMBOLS:
                raw_p, _f, _a = load_symbol_panel(sym, bh, use_cache=True)
                panels[sym] = _add_scale_invariant_features(raw_p, bh)
            tf_out = {}
            for name, fn in specs.items():
                tf_out[name] = evaluate_axis_on_panels(panels, bh, fn)
            out["bar_hours"][f"{bh}h"] = tf_out

    (EVIDENCE_DIR / "l1_deep_probe.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    return out


def _print_horizon_table(results: dict[str, Any], h_key: str = "72h") -> None:
    for tf, axes_map in results["bar_hours"].items():
        print(f"\n=== L1 DEEP PROBE ({tf} bars | H={h_key} | non-overlapping k+1 open | net >20bp RT) ===")
        header = (
            f"{'Spec':<23} | {'N':>4} | {'Gross':>7} | {'Net':>7} | {'t_net':>6} | "
            f"{'2022':>7} | {'2023':>7} | {'2024':>7} | {'Long':>7} | {'Short':>7} | "
            f"{'BTC':>6} | {'ETH':>6} | {'SOL':>6}"
        )
        print(header)
        print("-" * len(header))
        for name, h_map in axes_map.items():
            d = h_map[h_key]
            a = d["all"]
            if a["n"] == 0:
                continue
            y22 = d["by_year"]["2022"]["net_bp"]
            y23 = d["by_year"]["2023"]["net_bp"]
            y24 = d["by_year"]["2024"]["net_bp"]
            lng = d["by_side"]["long"]["net_bp"]
            sht = d["by_side"]["short"]["net_bp"]
            btc = d["by_symbol"]["BTCUSDT"]["net_bp"]
            eth = d["by_symbol"]["ETHUSDT"]["net_bp"]
            sol = d["by_symbol"]["SOLUSDT"]["net_bp"]
            print(
                f"{name:<23} | {a['n']:>4} | {a['gross_bp']:>7.1f} | {a['net_bp']:>7.1f} | "
                f"{a['t_net']:>6.2f} | {y22:>7.1f} | {y23:>7.1f} | {y24:>7.1f} | "
                f"{lng:>7.1f} | {sht:>7.1f} | {btc:>6.1f} | {eth:>6.1f} | {sol:>6.1f}"
            )


if __name__ == "__main__":
    res = run_deep_probe()
    for hk in ("24h", "72h", "168h"):
        _print_horizon_table(res, hk)
