"""Confirmatory L2 Trials T03 & T04 + Full Falsification Suite for FAM-02 / W1-L2-OI.

Uses eval-common's shared step4.lanes.common.eval_harness exclusively.
Pre-specified from L1 Scan (zero L2 parameter search):
- T03 (FAM02_T03_CLSR_SHORT_UNWIND):
    Long-only asymmetric + CASH abstention.
    Entry: z_clsr_30d < -1.5 (global retail account L/S 30d causal z-score) on 1h bars.
    Hold: Fixed 72h (hold_bars=72, exit_on_flat=False), k+1 open fill, 10bp/side Taker,
    exact mark_klines-joined funding ledger.
- T04 (FAM02_T04_OI_DELEV_SQUEEZE):
    Long-only asymmetric + CASH abstention (OI-Price Quadrant Q2: rising price + falling coin OI).
    Entry: z_ret_72h > 0.75 & z_d_oi_72h < -0.75 on 1h bars.
    Hold: Fixed 72h (hold_bars=72, exit_on_flat=False), k+1 open fill, 10bp/side Taker,
    exact mark_klines-joined funding ledger.

Falsification probes on both T03 & T04 across BTCUSDT, ETHUSDT, SOLUSDT:
- Execution delay sweep: +0, +1, +3, +12 bars
- CRITICAL OI extra latency sweep: +0m (base +5m), +10m (+15m), +15m (+20m), +60m (+65m)
- Signal inversion probe (short instead of long on identical triggers)
- Circular & block permutation p-values (n_perm=200, block_size=72)
- 2x adverse funding stress
"""
from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from quant_research.step4.lanes.common.eval_harness import (
    FundingLedger,
    compute_trade_metrics,
    run_delay_sweep,
    run_inversion_probe,
    run_permutation_pvalue,
    simulate_l2_trades,
)
from quant_research.step4.lanes.w1_l2_oi.data import (
    SYMBOLS,
    add_oi_features,
    attach_oi_asof,
    load_raw_symbol_discovery,
    resample_klines_5m,
)

EVIDENCE_DIR = Path("/root/workspace/quant/evidence/PKG-STEP4-W1-L2-OI")
EVAL_START_MS = int(pd.Timestamp("2022-01-01T00:00:00Z").value // 10**6)
HOLD_BARS = 72
EXTRA_OI_LATENCIES_MS: tuple[int, ...] = (0, 600_000, 900_000, 3_600_000)


def signal_t03_clsr_unwind(df: pd.DataFrame) -> pd.DataFrame:
    """T03: Retail Account Short-Crowding Unwind (z_clsr_30d < -1.5 -> LONG)."""
    sub = df.loc[df["decision_ms"] >= EVAL_START_MS, ["decision_ms", "z_clsr_30d"]].copy()
    sub["signal"] = np.where(sub["z_clsr_30d"] < -1.5, 1, 0).astype("int64")
    return sub[["decision_ms", "signal"]].reset_index(drop=True)


def signal_t04_oi_delev_squeeze(df: pd.DataFrame) -> pd.DataFrame:
    """T04: OI-Price Q2 Deleveraged Short-Squeeze (z_ret_72h > 0.75 & z_d_oi_72h < -0.75 -> LONG)."""
    sub = df.loc[df["decision_ms"] >= EVAL_START_MS, ["decision_ms", "z_ret_72h", "z_d_oi_72h"]].copy()
    cond = (sub["z_ret_72h"] > 0.75) & (sub["z_d_oi_72h"] < -0.75)
    sub["signal"] = np.where(cond, 1, 0).astype("int64")
    return sub[["decision_ms", "signal"]].reset_index(drop=True)


def compute_portfolio_metrics(
    per_sym_trades: dict[str, pd.DataFrame],
    total_span_ms: int,
) -> dict[str, Any]:
    """Combine per-symbol trades into an equal-weight 3-major portfolio (1/3 notional per leg)."""
    frames = []
    n_syms = len(per_sym_trades)
    w = 1.0 / max(1, n_syms)
    for sym, tdf in per_sym_trades.items():
        if tdf.empty:
            continue
        c = tdf.copy()
        c["symbol"] = sym
        # Scale 1x notional % columns by 1/N so max gross portfolio notional = 1.0x,
        # and scale 1R columns by 1/N so portfolio unit risk = 1/N per asset.
        for col in ("net_pct", "gross_pct", "gross_price_pct", "funding_pct", "cost_pct", "net_R", "gross_R"):
            c[col] = c[col] * w
        frames.append(c)
    if not frames:
        return {"trades": 0, "net_pct": 0.0, "net_R": 0.0}
    pooled = pd.concat(frames, ignore_index=True).sort_values("exit_ms", kind="mergesort").reset_index(drop=True)
    # Use leg_weight_total = w so breakeven_bp_per_side reflects actual per-trade notional size
    m = compute_trade_metrics(pooled, total_span_ms=total_span_ms, leg_weight_total=w)
    m["portfolio_weight_per_symbol"] = w
    # Also report unscaled equal-1R pooled sum (sum of symbol net_R, DD computed on sorted exit stream)
    unscaled_frames = []
    for sym, tdf in per_sym_trades.items():
        if not tdf.empty:
            c2 = tdf.copy()
            c2["symbol"] = sym
            unscaled_frames.append(c2)
    unscaled = pd.concat(unscaled_frames, ignore_index=True).sort_values("exit_ms", kind="mergesort")
    m["unscaled_sum_net_R"] = float(unscaled["net_R"].sum())
    return m


def _compact_metrics(m: dict[str, Any]) -> dict[str, Any]:
    return {
        "trades": m["trades"],
        "net_pct": round(float(m["net_pct"]) * 100, 3),
        "gross_pct": round(float(m["gross_pct"]) * 100, 3),
        "gross_price_pct": round(float(m["gross_price_pct"]) * 100, 3),
        "funding_pct": round(float(m["funding_pct"]) * 100, 3),
        "cost_pct": round(float(m["cost_pct"]) * 100, 3),
        "net_R": round(float(m["net_R"]), 3),
        "mean_R": round(float(m["mean_R"]), 4),
        "R_over_DD": round(float(m["R_over_DD"]), 3) if m["R_over_DD"] is not None else None,
        "max_dd_pct": round(float(m["max_dd_pct"]) * 100, 3),
        "max_dd_R": round(float(m["max_dd_R"]), 3),
        "win_rate": round(float(m["win_rate"]), 4),
        "payoff_ratio": round(float(m["payoff_ratio"]), 3) if m["payoff_ratio"] is not None else None,
        "BE_bp_per_side": round(float(m["breakeven_bp_per_side"]), 2)
        if m["breakeven_bp_per_side"] is not None
        else None,
        "LBTO_net_pct": round(float(m["LBTO"]["net_pct"]) * 100, 3),
        "LBTO_net_R": round(float(m["LBTO"]["net_R"]), 3),
        "LBWO_net_pct": round(float(m["LBWO"]["net_pct"]) * 100, 3),
        "LBWO_net_R": round(float(m["LBWO"]["net_R"]), 3),
        "median_hold_h": round(float(m["median_hold_h"]), 1),
        "max_hold_h": round(float(m["max_hold_h"]), 1),
        "time_in_mkt_pct": round(float(m["time_in_mkt_pct"]) * 100, 2),
        "by_year": {
            y: {
                "trades": v["trades"],
                "net_pct": round(float(v["net_pct"]) * 100, 3),
                "net_R": round(float(v["net_R"]), 3),
                "win_rate": round(float(v["win_rate"]), 4),
            }
            for y, v in m["by_year"].items()
            if y in ("2022", "2023", "2024")
        },
        "long_vs_short": {
            side: {
                "trades": v["trades"],
                "net_pct": round(float(v["net_pct"]) * 100, 3),
                "net_R": round(float(v["net_R"]), 3),
                "win_rate": round(float(v["win_rate"]), 4),
            }
            for side, v in m["long_vs_short"].items()
        },
    }


def run_trial(
    trial_id: str,
    trial_name: str,
    sig_fn: Callable[[pd.DataFrame], pd.DataFrame],
    raw: dict[str, dict[str, pd.DataFrame]],
    base_bars: dict[str, pd.DataFrame],
    ledgers: dict[str, FundingLedger],
) -> dict[str, Any]:
    """Run one L2 trial across BTCUSDT, ETHUSDT, SOLUSDT + full falsification suite."""
    per_symbol: dict[str, Any] = {}
    base_trades: dict[str, pd.DataFrame] = {}
    lat_trades: dict[int, dict[str, pd.DataFrame]] = {lat: {} for lat in EXTRA_OI_LATENCIES_MS}

    sim_kwargs = {
        "cost_bp_per_side": 10.0,
        "vol_lookback_bars": 168,
        "vol_floor_pct": 0.002,
        "exit_on_flat": False,
        "exit_on_flip": True,
        "hold_bars": HOLD_BARS,
    }

    total_span_ms = 0
    for sym in SYMBOLS:
        # Prepare eval bars for simulator (eval_harness expects open_ms, open, close, close_ms/available_ms)
        bars_1h = base_bars[sym]
        sim_bars = bars_1h[["bar_open_ms", "decision_ms", "open", "close"]].rename(
            columns={"bar_open_ms": "open_ms", "decision_ms": "close_ms"}
        )
        total_span_ms = int(sim_bars.loc[sim_bars["close_ms"] >= EVAL_START_MS, "close_ms"].max() - EVAL_START_MS)

        # Baseline (+0m extra = +5m OI available_ms)
        df_base = add_oi_features(attach_oi_asof(bars_1h, raw[sym]["oi5"], extra_oi_latency_ms=0), freq="1h")
        sigs_base = sig_fn(df_base)
        res_base = simulate_l2_trades(sim_bars, sigs_base, funding_ledger=ledgers[sym], **sim_kwargs)
        base_trades[sym] = res_base.trades
        lat_trades[0][sym] = res_base.trades

        # 1) Delay sweep (+0/+1/+3/+12 bars)
        delay_raw = run_delay_sweep(
            sim_bars, sigs_base, delays=(0, 1, 3, 12), funding_ledger=ledgers[sym], **sim_kwargs
        )
        delay_summary = {
            f"+{d}b": {
                "trades": m["trades"],
                "net_pct": round(float(m["net_pct"]) * 100, 3),
                "net_R": round(float(m["net_R"]), 3),
                "R_over_DD": round(float(m["R_over_DD"]), 3) if m["R_over_DD"] is not None else None,
                "BE_bp": round(float(m["breakeven_bp_per_side"]), 2) if m["breakeven_bp_per_side"] is not None else None,
            }
            for d, m in delay_raw.items()
        }

        # 2) CRITICAL OI Extra Latency Sweep (+0m, +10m, +15m, +60m extra)
        oi_lat_summary: dict[str, Any] = {}
        for lat in EXTRA_OI_LATENCIES_MS:
            lbl = f"+{lat // 60_000}m"
            if lat == 0:
                m_lat = res_base.metrics
            else:
                df_l = add_oi_features(attach_oi_asof(bars_1h, raw[sym]["oi5"], extra_oi_latency_ms=lat), freq="1h")
                sigs_l = sig_fn(df_l)
                res_l = simulate_l2_trades(sim_bars, sigs_l, funding_ledger=ledgers[sym], **sim_kwargs)
                m_lat = res_l.metrics
                lat_trades[lat][sym] = res_l.trades
            oi_lat_summary[lbl] = {
                "trades": m_lat["trades"],
                "net_pct": round(float(m_lat["net_pct"]) * 100, 3),
                "net_R": round(float(m_lat["net_R"]), 3),
                "R_over_DD": round(float(m_lat["R_over_DD"]), 3) if m_lat["R_over_DD"] is not None else None,
                "BE_bp": round(float(m_lat["breakeven_bp_per_side"]), 2) if m_lat["breakeven_bp_per_side"] is not None else None,
            }

        # 3) Signal inversion probe
        inv_m = run_inversion_probe(sim_bars, sigs_base, funding_ledger=ledgers[sym], **sim_kwargs)
        inv_summary = {
            "trades": inv_m["trades"],
            "net_pct": round(float(inv_m["net_pct"]) * 100, 3),
            "net_R": round(float(inv_m["net_R"]), 3),
            "win_rate": round(float(inv_m["win_rate"]), 4),
            "BE_bp": round(float(inv_m["breakeven_bp_per_side"]), 2) if inv_m["breakeven_bp_per_side"] is not None else None,
        }

        # 4) 2x adverse funding stress
        f2x_m = simulate_l2_trades(
            sim_bars, sigs_base, funding_ledger=ledgers[sym], adverse_funding_mult=2.0, **sim_kwargs
        ).metrics
        f2x_summary = {
            "trades": f2x_m["trades"],
            "net_pct": round(float(f2x_m["net_pct"]) * 100, 3),
            "funding_pct": round(float(f2x_m["funding_pct"]) * 100, 3),
            "net_R": round(float(f2x_m["net_R"]), 3),
            "R_over_DD": round(float(f2x_m["R_over_DD"]), 3) if f2x_m["R_over_DD"] is not None else None,
        }

        # 5) Circular & block permutation p-values (n_perm=200, block_size=72)
        perm_circ_r = run_permutation_pvalue(
            sim_bars,
            sigs_base,
            n_perm=200,
            block_size=HOLD_BARS,
            mode="circular",
            seed=42,
            funding_ledger=ledgers[sym],
            metric_key="net_R",
            **sim_kwargs,
        )
        perm_blk_r = run_permutation_pvalue(
            sim_bars,
            sigs_base,
            n_perm=200,
            block_size=HOLD_BARS,
            mode="block",
            seed=43,
            funding_ledger=ledgers[sym],
            metric_key="net_R",
            **sim_kwargs,
        )

        per_symbol[sym] = {
            "baseline": _compact_metrics(res_base.metrics),
            "falsification": {
                "delay_sweep": delay_summary,
                "oi_extra_latency_sweep": oi_lat_summary,
                "inversion": inv_summary,
                "adverse_funding_2x": f2x_summary,
                "perm_circular_net_R": {
                    "observed": round(float(perm_circ_r["observed"]), 3),
                    "null_mean": round(float(perm_circ_r["null_mean"]), 3),
                    "null_p95": round(float(perm_circ_r["null_p95"]), 3),
                    "p_value": round(float(perm_circ_r["p_value"]), 4),
                    "z_score": round(float(perm_circ_r["z_score"]), 2),
                },
                "perm_block_net_R": {
                    "observed": round(float(perm_blk_r["observed"]), 3),
                    "null_mean": round(float(perm_blk_r["null_mean"]), 3),
                    "null_p95": round(float(perm_blk_r["null_p95"]), 3),
                    "p_value": round(float(perm_blk_r["p_value"]), 4),
                    "z_score": round(float(perm_blk_r["z_score"]), 2),
                },
            },
        }

    # Equal-weight 3-major portfolio baseline + OI latency sweep
    port_base = _compact_metrics(compute_portfolio_metrics(base_trades, total_span_ms))
    port_oi_lat = {}
    for lat in EXTRA_OI_LATENCIES_MS:
        lbl = f"+{lat // 60_000}m"
        pm = compute_portfolio_metrics(lat_trades[lat], total_span_ms)
        port_oi_lat[lbl] = {
            "trades": pm["trades"],
            "net_pct": round(float(pm["net_pct"]) * 100, 3),
            "net_R": round(float(pm["net_R"]), 3),
            "R_over_DD": round(float(pm["R_over_DD"]), 3) if pm["R_over_DD"] is not None else None,
            "BE_bp": round(float(pm["breakeven_bp_per_side"]), 2) if pm["breakeven_bp_per_side"] is not None else None,
        }

    return {
        "trial_id": trial_id,
        "trial_name": trial_name,
        "hold_bars": HOLD_BARS,
        "cost_bp_per_side": 10.0,
        "portfolio_eqw_3majors": {
            "baseline": port_base,
            "oi_extra_latency_sweep": port_oi_lat,
        },
        "per_symbol": per_symbol,
    }


def main() -> None:
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    raw = {sym: load_raw_symbol_discovery(sym) for sym in SYMBOLS}
    base_bars = {sym: resample_klines_5m(raw[sym]["kl5"], freq="1h") for sym in SYMBOLS}
    ledgers = {
        sym: FundingLedger.from_frames(raw[sym]["fn"], raw[sym]["mk5"])
        for sym in SYMBOLS
    }

    t03 = run_trial(
        "T03",
        "FAM02_T03_CLSR_SHORT_UNWIND",
        signal_t03_clsr_unwind,
        raw,
        base_bars,
        ledgers,
    )
    t04 = run_trial(
        "T04",
        "FAM02_T04_OI_DELEV_SQUEEZE",
        signal_t04_oi_delev_squeeze,
        raw,
        base_bars,
        ledgers,
    )

    payload = {
        "lane": "W1-L2-OI",
        "family": "FAM-02",
        "tier": "discovery",
        "eval_window": "2022-01-01..2024-12-31 (2021-12 warmup)",
        "harness": "quant_research.step4.lanes.common.eval_harness",
        "trials": {"T03": t03, "T04": t04},
    }
    out_path = EVIDENCE_DIR / "l2_trials_T03_T04.json"
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    for tid, tr in (("T03", t03), ("T04", t04)):
        print(f"\n==================== {tid}: {tr['trial_name']} ====================")
        pb = tr["portfolio_eqw_3majors"]["baseline"]
        print(
            f"PORTFOLIO (EW-3): trades={pb['trades']} net_pct={pb['net_pct']:+.2f}% net_R={pb['net_R']:+.2f} "
            f"R/DD={pb['R_over_DD']} MaxDD={pb['max_dd_pct']:.2f}%/{pb['max_dd_R']:.2f}R "
            f"WR={pb['win_rate']:.1%} PF={pb['payoff_ratio']} BE={pb['BE_bp_per_side']}bp/s "
            f"LBTO={pb['LBTO_net_R']:+.2f}R LBWO={pb['LBWO_net_R']:+.2f}R fund={pb['funding_pct']:+.2f}%"
        )
        print(
            "  PORT BY-YEAR:",
            " | ".join(f"{y}: {v['net_pct']:+.2f}% / {v['net_R']:+.2f}R (n={v['trades']})" for y, v in pb["by_year"].items()),
        )
        print("  PORT OI-LAT:", tr["portfolio_eqw_3majors"]["oi_extra_latency_sweep"])
        for sym in SYMBOLS:
            b = tr["per_symbol"][sym]["baseline"]
            f = tr["per_symbol"][sym]["falsification"]
            print(
                f"  {sym:7s}: n={b['trades']:3d} net={b['net_pct']:+6.2f}% R={b['net_R']:+6.2f} "
                f"R/DD={b['R_over_DD']!s:>5s} MaxDD={b['max_dd_pct']:5.2f}%/{b['max_dd_R']:4.2f}R "
                f"WR={b['win_rate']:.1%} pay={b['payoff_ratio']} BE={b['BE_bp_per_side']}bp/s "
                f"LBTO={b['LBTO_net_R']:+5.2f}R LBWO={b['LBWO_net_R']:+5.2f}R fund={b['funding_pct']:+5.2f}% "
                f"hold={b['median_hold_h']:.0f}/{b['max_hold_h']:.0f}h tim={b['time_in_mkt_pct']:.1f}%"
            )
            print(
                "    BY-YEAR:",
                " | ".join(f"{y}: {v['net_pct']:+.2f}%/{v['net_R']:+.2f}R(n={v['trades']})" for y, v in b["by_year"].items()),
            )
            print("    DELAY:  ", {k: f"{v['net_R']:+.2f}R({v['BE_bp']}bp)" for k, v in f["delay_sweep"].items()})
            print("    OI-LAT: ", {k: f"{v['net_R']:+.2f}R({v['BE_bp']}bp)" for k, v in f["oi_extra_latency_sweep"].items()})
            print(
                f"    INV={f['inversion']['net_R']:+.2f}R ({f['inversion']['net_pct']:+.2f}%) | "
                f"2xFUND={f['adverse_funding_2x']['net_R']:+.2f}R ({f['adverse_funding_2x']['funding_pct']:+.2f}%) | "
                f"PERM_CIRC p={f['perm_circular_net_R']['p_value']:.4f}(z={f['perm_circular_net_R']['z_score']:+.2f}) | "
                f"PERM_BLK p={f['perm_block_net_R']['p_value']:.4f}(z={f['perm_block_net_R']['z_score']:+.2f})"
            )

    print(f"\nSaved full L2 T03/T04 report to {out_path}")


if __name__ == "__main__":
    main()
