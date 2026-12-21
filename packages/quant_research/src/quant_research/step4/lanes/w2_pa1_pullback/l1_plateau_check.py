"""L1 plateau & conditioning verification for top pullback/reclaim axes (0 L2 trials)."""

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
from quant_research.step4.lanes.w2_pa1_pullback.l1_deep_probe import (
    _add_scale_invariant_features,
)
from quant_research.step4.lanes.w2_pa1_pullback.l1_scan import evaluate_axis_on_panels


def _build_specs() -> dict[str, Any]:
    specs: dict[str, Any] = {}

    # 1) Broad plateau check around PB_RSI_SER on 1h: SER in (1.5, 1.75, 2.0) x RSI in (38, 42, 45)
    for ser_th in (1.50, 1.75, 2.00):
        for rsi_lo in (38.0, 42.0, 45.0):
            rsi_hi = 100.0 - rsi_lo

            def _fn(df: pd.DataFrame, st: float = ser_th, rl: float = rsi_lo, rh: float = rsi_hi) -> np.ndarray:
                up = (df["ser_10d"] >= st) & (df["ema_5d"] > df["ema_14d"])
                dn = (df["ser_10d"] <= -st) & (df["ema_5d"] < df["ema_14d"])
                l_pb = (
                    (df["rsi_14_min_12h"] <= rl)
                    & (df["rsi_14"] > df["rsi_14"].shift(1))
                    & (df["close"] > df["open"])
                )
                s_pb = (
                    (df["rsi_14_max_12h"] >= rh)
                    & (df["rsi_14"] < df["rsi_14"].shift(1))
                    & (df["close"] < df["open"])
                )
                sig = np.zeros(len(df), dtype="int8")
                sig[(up & l_pb).fillna(False).to_numpy()] = 1
                sig[(dn & s_pb).fillna(False).to_numpy()] = -1
                return sig

            specs[f"RSI_SER{ser_th:.2f}_R{int(rsi_lo)}"] = _fn

    # 2) Conditioning tests directly on top of PB_RSI_SER1.75_R42
    def _base_rsi(df: pd.DataFrame, st: float = 1.75, rl: float = 42.0) -> tuple[pd.Series, pd.Series]:
        rh = 100.0 - rl
        up = (df["ser_10d"] >= st) & (df["ema_5d"] > df["ema_14d"])
        dn = (df["ser_10d"] <= -st) & (df["ema_5d"] < df["ema_14d"])
        l_pb = (
            (df["rsi_14_min_12h"] <= rl)
            & (df["rsi_14"] > df["rsi_14"].shift(1))
            & (df["close"] > df["open"])
        )
        s_pb = (
            (df["rsi_14_max_12h"] >= rh)
            & (df["rsi_14"] < df["rsi_14"].shift(1))
            & (df["close"] < df["open"])
        )
        return (up & l_pb).fillna(False), (dn & s_pb).fillna(False)

    def _rsi_lsr_contra(df: pd.DataFrame) -> np.ndarray:
        lm, sm = _base_rsi(df, 1.75, 42.0)
        # Retail not crowded on our side (or de-risking on pullback)
        c_l = (df["lsr_z_14d"] <= 0.5).fillna(False)
        c_s = (df["lsr_z_14d"] >= -0.5).fillna(False)
        sig = np.zeros(len(df), dtype="int8")
        sig[(lm & c_l).to_numpy()] = 1
        sig[(sm & c_s).to_numpy()] = -1
        return sig

    def _rsi_lsr_strict(df: pd.DataFrame) -> np.ndarray:
        lm, sm = _base_rsi(df, 1.75, 42.0)
        c_l = (df["lsr_z_14d"] <= 0.0).fillna(False)
        c_s = (df["lsr_z_14d"] >= 0.0).fillna(False)
        sig = np.zeros(len(df), dtype="int8")
        sig[(lm & c_l).to_numpy()] = 1
        sig[(sm & c_s).to_numpy()] = -1
        return sig

    def _rsi_breadth72(df: pd.DataFrame) -> np.ndarray:
        lm, sm = _base_rsi(df, 1.75, 42.0)
        c_l = (df["pct_pos_ret_72h"] >= 0.50).fillna(False)
        c_s = (df["pct_pos_ret_72h"] <= 0.50).fillna(False)
        sig = np.zeros(len(df), dtype="int8")
        sig[(lm & c_l).to_numpy()] = 1
        sig[(sm & c_s).to_numpy()] = -1
        return sig

    def _rsi_spot_absorb(df: pd.DataFrame) -> np.ndarray:
        lm, sm = _base_rsi(df, 1.75, 42.0)
        c_l = (df["spot_absorb_z_14d"] >= 0.0).fillna(False)
        c_s = (df["spot_absorb_z_14d"] <= 0.0).fillna(False)
        sig = np.zeros(len(df), dtype="int8")
        sig[(lm & c_l).to_numpy()] = 1
        sig[(sm & c_s).to_numpy()] = -1
        return sig

    # 3) Distinct Axis: Daily-Vol ATR Pullback + Reclaim + Contrarian LSR (1h)
    def _dvol_lsr(df: pd.DataFrame) -> np.ndarray:
        up = (df["ser_10d"] >= 1.75) & (df["ema_5d"] > df["ema_14d"])
        dn = (df["ser_10d"] <= -1.75) & (df["ema_5d"] < df["ema_14d"])
        lm = up & (df["pb_dn_dvol_12h"] >= 1.0) & (df["reclaim_ema12h"] | df["reclaim_prev_hi"]) & (df["lsr_z_14d"] <= 0.5)
        sm = dn & (df["pb_up_dvol_12h"] >= 1.0) & (df["reject_ema12h"] | df["reject_prev_lo"]) & (df["lsr_z_14d"] >= -0.5)
        sig = np.zeros(len(df), dtype="int8")
        sig[lm.fillna(False).to_numpy()] = 1
        sig[sm.fillna(False).to_numpy()] = -1
        return sig

    specs["RSI175_LSR_Z05"] = _rsi_lsr_contra
    specs["RSI175_LSR_Z00"] = _rsi_lsr_strict
    specs["RSI175_BREADTH50"] = _rsi_breadth72
    specs["RSI175_SPOT_ABS0"] = _rsi_spot_absorb
    specs["DVOL175_LSR_Z05"] = _dvol_lsr
    return specs


def main() -> None:
    specs = _build_specs()
    with tier1_light_slot(requested_workers=2, timeout_s=360.0), pinned_thread_env(1):
        panels = {}
        for sym in SYMBOLS:
            raw_p, _f, _a = load_symbol_panel(sym, 1, use_cache=True)
            panels[sym] = _add_scale_invariant_features(raw_p, 1)
        out = {name: evaluate_axis_on_panels(panels, 1, fn) for name, fn in specs.items()}

    (EVIDENCE_DIR / "l1_plateau_check.json").write_text(json.dumps(out, indent=2), encoding="utf-8")

    for hk in ("24h", "72h", "168h"):
        print(f"\n=== 1h PLATEAU & CONDITIONING CHECK (H={hk} | non-overlapping k+1 open | net >20bp RT) ===")
        hdr = (
            f"{'Spec':<20} | {'N':>4} | {'Gross':>7} | {'Net':>7} | {'t_net':>6} | "
            f"{'2022':>7} | {'2023':>7} | {'2024':>7} | {'Long':>7} | {'Short':>7} | "
            f"{'BTC':>6} | {'ETH':>6} | {'SOL':>6}"
        )
        print(hdr)
        print("-" * len(hdr))
        for name, h_map in out.items():
            d = h_map[hk]
            a = d["all"]
            print(
                f"{name:<20} | {a['n']:>4} | {a['gross_bp']:>7.1f} | {a['net_bp']:>7.1f} | "
                f"{a['t_net']:>6.2f} | {d['by_year']['2022']['net_bp']:>7.1f} | "
                f"{d['by_year']['2023']['net_bp']:>7.1f} | {d['by_year']['2024']['net_bp']:>7.1f} | "
                f"{d['by_side']['long']['net_bp']:>7.1f} | {d['by_side']['short']['net_bp']:>7.1f} | "
                f"{d['by_symbol']['BTCUSDT']['net_bp']:>6.1f} | "
                f"{d['by_symbol']['ETHUSDT']['net_bp']:>6.1f} | "
                f"{d['by_symbol']['SOLUSDT']['net_bp']:>6.1f}"
            )


if __name__ == "__main__":
    main()
