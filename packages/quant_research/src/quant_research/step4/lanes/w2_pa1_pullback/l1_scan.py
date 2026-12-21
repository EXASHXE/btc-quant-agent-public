"""L1 multi-axis causal scan for FAM-05 / W2-PA1-TREND-PULLBACK (0 L2 trials consumed).

Evaluates 7 distinct price-action pullback/reclaim and causally conditioned axes on
1h and 4h discovery bars (2022-01..2024-12, warmed up on 2021-12) across BTC/ETH/SOL.

Forward returns use exact k+1 open execution:
  ret(H) = side * (open[k + 1 + H_bars] / open[k + 1] - 1.0)
Net return subtracts 20 bp round-trip taker cost (10 bp/side).
Events are de-overlapped with a 24h per-symbol-direction cooldown (plus full non-overlapping
check at each horizon) so t-stats are honest and not inflated by consecutive firing bars.
"""

from __future__ import annotations

import json
from collections.abc import Callable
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

HORIZONS_H: tuple[int, ...] = (12, 24, 72, 168)
COST_RT_BP: float = 20.0


def _sig_a1_ema_atr_reclaim(df: pd.DataFrame) -> np.ndarray:
    """A1: EMA(5d/14d) trend + ER chop filter + 48h ATR pullback + prior-bar reclaim."""
    up_trend = (
        (df["ema_5d"] > df["ema_14d"])
        & (df["ema_slope_5d_2d"] > 0.25)
        & (df["er_7d"] >= 0.20)
    )
    dn_trend = (
        (df["ema_5d"] < df["ema_14d"])
        & (df["ema_slope_5d_2d"] < -0.25)
        & (df["er_7d"] >= 0.20)
    )
    long_pb = (df["pb_down_atr_recent"] >= 1.25) & (df["min_dist_ema24h_12h"] <= -0.25)
    short_pb = (df["pb_up_atr_recent"] >= 1.25) & (df["max_dist_ema24h_12h"] >= 0.25)

    long_trig = df["reclaim_prev_hi"] & (df["clv"] >= 0.60)
    short_trig = df["reject_prev_lo"] & (df["clv"] <= 0.40)

    sig = np.zeros(len(df), dtype="int8")
    sig[(up_trend & long_pb & long_trig).fillna(False).to_numpy()] = 1
    sig[(dn_trend & short_pb & short_trig).fillna(False).to_numpy()] = -1
    return sig


def _sig_a2_adx_rsi_turn(df: pd.DataFrame) -> np.ndarray:
    """A2: ADX/DI structural trend + RSI(14) pullback exhaustion & upward/downward turn."""
    up_trend = (
        (df["adx_slow"] >= 20.0)
        & (df["di_plus_slow"] > df["di_minus_slow"])
        & (df["close"] > df["ema_14d"])
    )
    dn_trend = (
        (df["adx_slow"] >= 20.0)
        & (df["di_minus_slow"] > df["di_plus_slow"])
        & (df["close"] < df["ema_14d"])
    )
    long_pb = (
        (df["rsi_14_min_12h"] <= 40.0)
        & (df["rsi_14"] > df["rsi_14"].shift(1))
        & (df["rsi_14"] >= 42.0)
        & (df["close"] > df["open"])
    )
    short_pb = (
        (df["rsi_14_max_12h"] >= 60.0)
        & (df["rsi_14"] < df["rsi_14"].shift(1))
        & (df["rsi_14"] <= 58.0)
        & (df["close"] < df["open"])
    )
    sig = np.zeros(len(df), dtype="int8")
    sig[(up_trend & long_pb).fillna(False).to_numpy()] = 1
    sig[(dn_trend & short_pb).fillna(False).to_numpy()] = -1
    return sig


def _sig_a3_donchian_mid_wick(df: pd.DataFrame) -> np.ndarray:
    """A3: 14d Donchian structural channel trend + midline pullback + wick/EMA12h reclaim."""
    up_trend = (
        (df["don_mid_slope_14d"] > 0.20)
        & (df["don_pos_14d"].shift(1) <= 0.65)
        & (df["don_pos_14d"] >= 0.30)
    )
    dn_trend = (
        (df["don_mid_slope_14d"] < -0.20)
        & (df["don_pos_14d"].shift(1) >= 0.35)
        & (df["don_pos_14d"] <= 0.70)
    )
    long_trig = (df["pb_down_atr_recent"] >= 1.0) & (
        df["bull_wick_reclaim"] | df["reclaim_ema12h"]
    )
    short_trig = (df["pb_up_atr_recent"] >= 1.0) & (
        df["bear_wick_reject"] | df["reject_ema12h"]
    )
    sig = np.zeros(len(df), dtype="int8")
    sig[(up_trend & long_trig).fillna(False).to_numpy()] = 1
    sig[(dn_trend & short_trig).fillna(False).to_numpy()] = -1
    return sig


def _sig_a4_zpb_ema_reclaim(df: pd.DataFrame) -> np.ndarray:
    """A4: Signed 10d Efficiency Ratio trend + 36h z-score pullback + fast EMA12h reclaim."""
    up_trend = (df["dir_er_10d"] >= 0.20) & (df["ema_5d"] > df["ema_14d"])
    dn_trend = (df["dir_er_10d"] <= -0.20) & (df["ema_5d"] < df["ema_14d"])

    long_trig = (df["z_pb_36h_min_12h"] <= -1.0) & df["reclaim_ema12h"]
    short_trig = (df["z_pb_36h_max_12h"] >= 1.0) & df["reject_ema12h"]

    sig = np.zeros(len(df), dtype="int8")
    sig[(up_trend & long_trig).fillna(False).to_numpy()] = 1
    sig[(dn_trend & short_trig).fillna(False).to_numpy()] = -1
    return sig


def _sig_a5_breadth_cond_pb(df: pd.DataFrame) -> np.ndarray:
    """A5: Structural trend + 24-sym PIT breadth 72h constructive & 4h/24h tactical flush + reclaim."""
    up_trend = (df["ema_5d"] > df["ema_14d"]) & (df["pct_pos_ret_72h"] >= 0.55)
    dn_trend = (df["ema_5d"] < df["ema_14d"]) & (df["pct_pos_ret_72h"] <= 0.45)

    long_flush = (df["breadth_24h_min_12h"] <= 0.45) | (df["breadth_4h_min_12h"] <= 0.30)
    short_bounce = (df["breadth_24h_max_12h"] >= 0.55) | (df["breadth_4h_max_12h"] >= 0.70)

    long_trig = (df["pb_down_atr_recent"] >= 1.0) & (df["reclaim_ema12h"] | df["reclaim_prev_hi"])
    short_trig = (df["pb_up_atr_recent"] >= 1.0) & (df["reject_ema12h"] | df["reject_prev_lo"])

    sig = np.zeros(len(df), dtype="int8")
    sig[(up_trend & long_flush & long_trig).fillna(False).to_numpy()] = 1
    sig[(dn_trend & short_bounce & short_trig).fillna(False).to_numpy()] = -1
    return sig


def _sig_a6_lsr_cond_pb(df: pd.DataFrame) -> np.ndarray:
    """A6: Structural trend pullback + reclaim conditioned on contrarian crowd L/S ratio."""
    up_trend = (df["ema_5d"] > df["ema_14d"]) & (df["er_7d"] >= 0.15)
    dn_trend = (df["ema_5d"] < df["ema_14d"]) & (df["er_7d"] >= 0.15)

    long_pb = ((df["pb_down_atr_recent"] >= 1.0) | (df["z_pb_36h_min_12h"] <= -0.8)) & (
        df["reclaim_ema12h"] | df["reclaim_prev_hi"]
    )
    short_pb = ((df["pb_up_atr_recent"] >= 1.0) | (df["z_pb_36h_max_12h"] >= 0.8)) & (
        df["reject_ema12h"] | df["reject_prev_lo"]
    )

    # Contrarian: retail turning bearish / de-longing on uptrend dip; retail FOMO long on bear rally
    long_lsr = (df["lsr_z_14d"] <= 0.0) & (df["lsr_chg_24h"] < 0.0)
    short_lsr = (df["lsr_z_14d"] >= 0.0) & (df["lsr_chg_24h"] > 0.0)

    sig = np.zeros(len(df), dtype="int8")
    sig[(up_trend & long_pb & long_lsr).fillna(False).to_numpy()] = 1
    sig[(dn_trend & short_pb & short_lsr).fillna(False).to_numpy()] = -1
    return sig


def _sig_a7_spot_absorb_pb(df: pd.DataFrame) -> np.ndarray:
    """A7: Structural trend pullback + reclaim conditioned on causal spot-vs-perp absorption."""
    up_trend = (df["ema_5d"] > df["ema_14d"]) & (df["er_7d"] >= 0.15)
    dn_trend = (df["ema_5d"] < df["ema_14d"]) & (df["er_7d"] >= 0.15)

    long_pb = ((df["pb_down_atr_recent"] >= 1.0) | (df["z_pb_36h_min_12h"] <= -0.8)) & (
        df["reclaim_ema12h"] | df["reclaim_prev_hi"]
    )
    short_pb = ((df["pb_up_atr_recent"] >= 1.0) | (df["z_pb_36h_max_12h"] >= 0.8)) & (
        df["reject_ema12h"] | df["reject_prev_lo"]
    )

    long_ab = df["spot_absorb_z_14d"] >= 0.5
    short_ab = df["spot_absorb_z_14d"] <= -0.5

    sig = np.zeros(len(df), dtype="int8")
    sig[(up_trend & long_pb & long_ab).fillna(False).to_numpy()] = 1
    sig[(dn_trend & short_pb & short_ab).fillna(False).to_numpy()] = -1
    return sig


def _sig_a8_deep_pb_no_reclaim(df: pd.DataFrame) -> np.ndarray:
    """A8 (Ablation control): Deep pullback inside EMA trend WITHOUT waiting for reclaim bar."""
    up_trend = (df["ema_5d"] > df["ema_14d"]) & (df["er_7d"] >= 0.20)
    dn_trend = (df["ema_5d"] < df["ema_14d"]) & (df["er_7d"] >= 0.20)

    long_pb = (df["pb_down_atr_48h"] >= 1.5) & (df["z_pb_36h"] <= -1.25)
    short_pb = (df["pb_up_atr_48h"] >= 1.5) & (df["z_pb_36h"] >= 1.25)

    sig = np.zeros(len(df), dtype="int8")
    sig[(up_trend & long_pb).fillna(False).to_numpy()] = 1
    sig[(dn_trend & short_pb).fillna(False).to_numpy()] = -1
    return sig


AXES: dict[str, Callable[[pd.DataFrame], np.ndarray]] = {
    "A1_EMA_ATR_RECLAIM": _sig_a1_ema_atr_reclaim,
    "A2_ADX_RSI_TURN": _sig_a2_adx_rsi_turn,
    "A3_DONCHIAN_MID_WICK": _sig_a3_donchian_mid_wick,
    "A4_ZPB_EMA_RECLAIM": _sig_a4_zpb_ema_reclaim,
    "A5_BREADTH_COND_PB": _sig_a5_breadth_cond_pb,
    "A6_LSR_COND_PB": _sig_a6_lsr_cond_pb,
    "A7_SPOT_ABSORB_PB": _sig_a7_spot_absorb_pb,
    "A8_DEEP_PB_NO_RECLAIM": _sig_a8_deep_pb_no_reclaim,
}


def _deoverlap_events(sig: np.ndarray, eval_mask: np.ndarray, cooldown_bars: int) -> np.ndarray:
    """Keep distinct pullback events spaced by >= cooldown_bars per symbol (causal)."""
    out = np.zeros_like(sig)
    last_idx = -10**9
    for i in range(len(sig)):
        if not eval_mask[i] or sig[i] == 0:
            continue
        if i - last_idx >= cooldown_bars:
            out[i] = sig[i]
            last_idx = i
    return out


def _stats_from_bps(gross_bps: np.ndarray) -> dict[str, Any]:
    n = len(gross_bps)
    if n == 0:
        return {
            "n": 0,
            "gross_bp": 0.0,
            "net_bp": 0.0,
            "t_gross": 0.0,
            "t_net": 0.0,
            "wr_net": 0.0,
        }
    net_bps = gross_bps - COST_RT_BP
    mean_g = float(np.mean(gross_bps))
    mean_n = float(np.mean(net_bps))
    sd = float(np.std(gross_bps, ddof=1)) if n > 1 else 0.0
    se = sd / np.sqrt(n) if n > 1 and sd > 0.0 else 0.0
    return {
        "n": n,
        "gross_bp": round(mean_g, 2),
        "net_bp": round(mean_n, 2),
        "t_gross": round(mean_g / se, 2) if se > 0.0 else 0.0,
        "t_net": round(mean_n / se, 2) if se > 0.0 else 0.0,
        "wr_net": round(float(np.mean(net_bps > 0.0)), 4),
    }


def evaluate_axis_on_panels(
    panels_by_sym: dict[str, pd.DataFrame],
    bar_hours: int,
    axis_fn: Callable[[pd.DataFrame], np.ndarray],
) -> dict[str, Any]:
    """Evaluate one axis across BTC/ETH/SOL at 12h/24h/72h/168h with k+1 open execution."""
    results_by_h: dict[str, Any] = {}
    for h_hours in HORIZONS_H:
        h_bars = round(h_hours / bar_hours)
        # Non-overlapping cooldown = h_bars (strictly non-overlapping forward windows per symbol!)
        cooldown_bars = h_bars

        all_rows: list[dict[str, Any]] = []
        for sym, df in panels_by_sym.items():
            raw_sig = axis_fn(df)
            eval_mask = df["is_eval"].to_numpy(dtype=bool)
            ev_sig = _deoverlap_events(raw_sig, eval_mask, cooldown_bars=cooldown_bars)

            opens = df["open"].to_numpy(dtype="float64")
            years = df["year"].to_numpy(dtype="int32")
            n_bars = len(df)

            idxs = np.flatnonzero(ev_sig != 0)
            for idx in idxs:
                entry_idx = idx + 1
                exit_idx = entry_idx + h_bars
                if exit_idx >= n_bars:
                    continue
                side = int(ev_sig[idx])
                ret_bp = float(side * (opens[exit_idx] / opens[entry_idx] - 1.0) * 1e4)
                all_rows.append(
                    {
                        "symbol": sym,
                        "year": int(years[entry_idx]),
                        "side": side,
                        "gross_bp": ret_bp,
                    }
                )

        ev_df = pd.DataFrame(all_rows)
        if ev_df.empty:
            results_by_h[f"{h_hours}h"] = {"all": _stats_from_bps(np.empty(0))}
            continue

        by_year = {}
        for yr in (2022, 2023, 2024):
            sub = ev_df.loc[ev_df["year"] == yr, "gross_bp"].to_numpy(dtype="float64")
            by_year[str(yr)] = _stats_from_bps(sub)

        by_side = {
            "long": _stats_from_bps(
                ev_df.loc[ev_df["side"] == 1, "gross_bp"].to_numpy(dtype="float64")
            ),
            "short": _stats_from_bps(
                ev_df.loc[ev_df["side"] == -1, "gross_bp"].to_numpy(dtype="float64")
            ),
        }
        by_sym = {
            sym: _stats_from_bps(
                ev_df.loc[ev_df["symbol"] == sym, "gross_bp"].to_numpy(dtype="float64")
            )
            for sym in SYMBOLS
        }

        pos_years = sum(1 for yr in ("2022", "2023", "2024") if by_year[yr]["net_bp"] > 0.0)
        results_by_h[f"{h_hours}h"] = {
            "all": _stats_from_bps(ev_df["gross_bp"].to_numpy(dtype="float64")),
            "pos_years_net": pos_years,
            "by_year": by_year,
            "by_side": by_side,
            "by_symbol": by_sym,
        }
    return results_by_h


def run_l1_scan() -> dict[str, Any]:
    """Execute full L1 scan on 1h and 4h panels across BTC/ETH/SOL."""
    with tier1_light_slot(requested_workers=2, timeout_s=360.0), pinned_thread_env(1):
        out: dict[str, Any] = {"bar_hours": {}}
        for bh in (1, 4):
            panels: dict[str, pd.DataFrame] = {}
            for sym in SYMBOLS:
                raw_panel, _fund, _audit = load_symbol_panel(sym, bh, use_cache=True)
                panels[sym] = add_price_action_features(raw_panel, bh)

            tf_res: dict[str, Any] = {}
            for name, fn in AXES.items():
                tf_res[name] = evaluate_axis_on_panels(panels, bh, fn)
            out["bar_hours"][f"{bh}h"] = tf_res

    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    (EVIDENCE_DIR / "l1_scan_results.json").write_text(
        json.dumps(out, indent=2), encoding="utf-8"
    )
    return out


def _print_compact_table(results: dict[str, Any]) -> None:
    for tf, axes_map in results["bar_hours"].items():
        print(f"\n=== L1 SCAN ({tf} bars, strict non-overlapping events, k+1 open fill, >20bp RT cost) ===")
        header = (
            f"{'Axis':<23} | {'H':<4} | {'N':>4} | {'Gross':>7} | {'Net':>7} | "
            f"{'t_net':>6} | {'2022':>7} | {'2023':>7} | {'2024':>7} | "
            f"{'Long':>7} | {'Short':>7} | {'BTC':>6} | {'ETH':>6} | {'SOL':>6}"
        )
        print(header)
        print("-" * len(header))
        for axis, h_map in axes_map.items():
            for h_key in ("12h", "24h", "72h", "168h"):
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
                    f"{axis:<23} | {h_key:<4} | {a['n']:>4} | {a['gross_bp']:>7.1f} | "
                    f"{a['net_bp']:>7.1f} | {a['t_net']:>6.2f} | {y22:>7.1f} | {y23:>7.1f} | "
                    f"{y24:>7.1f} | {lng:>7.1f} | {sht:>7.1f} | {btc:>6.1f} | {eth:>6.1f} | {sol:>6.1f}"
                )


if __name__ == "__main__":
    res = run_l1_scan()
    _print_compact_table(res)
