"""L2 Execution & Full Falsification Runner for FAM-07 / W2-PA3 Swing / Range & Post-Capitulation MR.

Consumes reserved L2 trial IDs (at most 2):
- T13: W2_PA3_T13_SFP14D_RECLAIM_4H
  4h 14-day Failed-Breakdown Liquidity-Sweep Reclaim (recent 12h swept below prior 14d low,
  current 4h bar closes bullishly back above prior 14d low & ret_4h > 0), LONG-only + CASH
  abstention, fixed 12h hold.
- T14: W2_PA3_T14_VWAP168_REENTER_4H
  4h Range-Regime 7-day VWAP Lower-Band Rejection Re-Entry (causal low-efficiency range
  er_168h < 0.30, prior 12h pierced z_vwap_168h < -2.0, current 4h bar re-enters inside
  -1.3 < z_vwap_168h < 0.0 with ret_4h > 0), LONG-only + CASH abstention, fixed 168h (7d) hold.

Uses shared causal L2 harness (`quant_research.step4.lanes.common.eval_harness`) strictly on
Discovery tier (`2021-12` warm-up, `2022-01-01..2024-12-31` eval), 10 bp/side adverse Taker,
exact mark_klines funding, fixed unit-risk (zero compounding), <= 21d (504h) hold cap.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from quant_research.step4.compute_gate import pinned_thread_env, tier1_light_slot
from quant_research.step4.lanes.common.eval_harness import (
    FundingLedger,
    compute_trade_metrics,
    run_delay_sweep,
    run_inversion_probe,
    run_permutation_pvalue,
    simulate_l2_trades,
)
from quant_research.step4.lanes.w2_pa3_swing_mr.data_panel import (
    EVAL_START_MS,
    MAJORS,
    load_all_major_panels,
)
from quant_research.step4.lanes.w2_pa3_swing_mr.features import compute_swing_mr_features

OUT_DIR = Path("/root/workspace/quant/evidence/PKG-STEP4-W2-PA3-SWING-MR")


def build_trial_signals(df_4h: pd.DataFrame, trial_id: str) -> tuple[pd.DataFrame, int, str]:
    """Return (signals_df[decision_ms, signal], hold_hours, description) strictly on 2022-2024."""
    sub = df_4h[df_4h["open_ms"] >= EVAL_START_MS].copy()
    if trial_id == "T13":
        cond = (sub["reclaimed_low_336h"] == 1.0) & (sub["ret_4h"] > 0.0)
        hold_hours = 12
        desc = (
            "W2_PA3_T13_SFP14D_RECLAIM_4H: 4h Failed Breakdown below prior 14d (336h) low "
            "+ bullish close reclaim (ret_4h > 0) -> LONG, CASH otherwise, 12h hold"
        )
    elif trial_id == "T14":
        cond = (
            (sub["er_168h"] < 0.30)
            & (sub["z_vwap_168h_reenter_low"] == 1.0)
            & (sub["ret_4h"] > 0.0)
        )
        hold_hours = 168
        desc = (
            "W2_PA3_T14_VWAP168_REENTER_4H: 4h Range-Regime (er_168h < 0.30) 7d-VWAP lower-band "
            "rejection re-entry (min_12h z < -2.0 -> -1.3 < z < 0, ret_4h > 0) -> LONG, 168h hold"
        )
    else:
        raise ValueError(f"Unknown trial_id: {trial_id}")

    sig_df = pd.DataFrame(
        {
            "decision_ms": sub["decision_ms"].to_numpy(dtype="int64"),
            "signal": cond.fillna(False).astype("int64").to_numpy(),
        }
    )
    return sig_df, hold_hours, desc


def combine_equal_weight_portfolio(
    per_sym_trades: dict[str, pd.DataFrame],
    total_span_ms: int,
) -> dict[str, Any]:
    """Combine per-symbol L2 trade tables into a 1/N fixed-notional 3-major portfolio."""
    frames: list[pd.DataFrame] = []
    n_syms = len(per_sym_trades)
    w = 1.0 / n_syms
    for sym, tdf in per_sym_trades.items():
        if tdf.empty:
            continue
        c = tdf.copy()
        c["symbol"] = sym
        for col in (
            "gross_price_pct",
            "funding_pct",
            "gross_pct",
            "cost_pct",
            "net_pct",
            "gross_R",
            "net_R",
        ):
            c[col] = c[col] * w
        frames.append(c)
    if not frames:
        return compute_trade_metrics(
            pd.DataFrame(), total_span_ms=total_span_ms, leg_weight_total=w
        )
    all_t = pd.concat(frames, ignore_index=True)
    m = compute_trade_metrics(all_t, total_span_ms=total_span_ms, leg_weight_total=w)
    if total_span_ms > 0 and n_syms > 0:
        avg_tim = float(
            sum(
                float((tdf["exit_ms"] - tdf["entry_ms"]).sum()) / total_span_ms
                for tdf in per_sym_trades.values()
                if not tdf.empty
            )
            / n_syms
        )
        m["time_in_mkt_pct"] = min(1.0, avg_tim)
    return m


def _run_portfolio_sync_permutation(
    bars_1h_map: dict[str, pd.DataFrame],
    sig_map: dict[str, pd.DataFrame],
    ledger_map: dict[str, FundingLedger],
    *,
    hold_hours: int,
    total_span_ms: int,
    n_perm: int = 300,
    block_size_4h: int = 42,
    mode: str = "circular",
    seed: int = 42,
) -> dict[str, Any]:
    """Synchronized cross-asset portfolio permutation preserving inter-symbol correlation."""
    sim_kw = {
        "cost_bp_per_side": 10.0,
        "vol_lookback_bars": 168,
        "exit_on_flat": False,
        "exit_on_flip": True,
        "hold_bars": hold_hours,
    }
    base_trades = {
        sym: simulate_l2_trades(
            bars_1h_map[sym],
            sig_map[sym],
            funding_ledger=ledger_map[sym],
            **sim_kw,
        ).trades
        for sym in MAJORS
    }
    base_m = combine_equal_weight_portfolio(base_trades, total_span_ms=total_span_ms)
    obs_r = float(base_m["net_R"])
    obs_pct = float(base_m["net_pct"])

    n_min = min(len(sig_map[s]) for s in MAJORS)
    blk = max(1, min(int(block_size_4h), n_min // 2))
    rng = np.random.default_rng(seed)
    null_r = np.empty(n_perm, dtype="float64")
    null_pct = np.empty(n_perm, dtype="float64")

    dec_arrays = {s: sig_map[s]["decision_ms"].to_numpy(dtype="int64")[:n_min] for s in MAJORS}
    sig_arrays = {s: sig_map[s]["signal"].to_numpy(dtype="int64")[:n_min] for s in MAJORS}

    if mode == "circular":
        lo_s = blk
        hi_s = max(lo_s + 1, n_min - blk)
        for i in range(n_perm):
            shift = int(rng.integers(lo_s, hi_s))
            perm_trades: dict[str, pd.DataFrame] = {}
            for s in MAJORS:
                pdf = pd.DataFrame(
                    {"decision_ms": dec_arrays[s], "signal": np.roll(sig_arrays[s], shift)}
                )
                perm_trades[s] = simulate_l2_trades(
                    bars_1h_map[s], pdf, funding_ledger=ledger_map[s], **sim_kw
                ).trades
            pm = combine_equal_weight_portfolio(perm_trades, total_span_ms=total_span_ms)
            null_r[i] = float(pm["net_R"])
            null_pct[i] = float(pm["net_pct"])
    elif mode == "block":
        n_blocks = (n_min + blk - 1) // blk
        for i in range(n_perm):
            order = rng.permutation(n_blocks)
            perm_trades = {}
            for s in MAJORS:
                arr = sig_arrays[s]
                blocks = [arr[j : j + blk] for j in range(0, n_min, blk)]
                p_sig = np.concatenate([blocks[j] for j in order])
                pdf = pd.DataFrame({"decision_ms": dec_arrays[s], "signal": p_sig})
                perm_trades[s] = simulate_l2_trades(
                    bars_1h_map[s], pdf, funding_ledger=ledger_map[s], **sim_kw
                ).trades
            pm = combine_equal_weight_portfolio(perm_trades, total_span_ms=total_span_ms)
            null_r[i] = float(pm["net_R"])
            null_pct[i] = float(pm["net_pct"])
    else:
        raise ValueError(f"Unknown mode: {mode}")

    def _stats(obs: float, arr: np.ndarray) -> dict[str, Any]:
        mu = float(np.mean(arr))
        sd = float(np.std(arr, ddof=1)) if len(arr) > 1 else 0.0
        p = float((1 + int(np.sum(arr >= obs))) / (1 + len(arr)))
        z = float((obs - mu) / sd) if sd > 0.0 else 0.0
        return {
            "observed": round(obs, 5),
            "p_value": round(p, 4),
            "z_score": round(z, 3),
            "null_mean": round(mu, 5),
            "null_std": round(sd, 5),
            "null_p95": round(float(np.quantile(arr, 0.95)), 5),
            "n_perm": int(n_perm),
            "mode": mode,
            "block_size_4h": int(blk),
        }

    return {"net_R": _stats(obs_r, null_r), "net_pct": _stats(obs_pct, null_pct)}


def run_trial(
    trial_id: str,
    bars_1h_map: dict[str, pd.DataFrame],
    feat_4h_map: dict[str, pd.DataFrame],
    ledger_map: dict[str, FundingLedger],
    *,
    n_perm: int = 300,
) -> dict[str, Any]:
    """Execute full L2 evaluation + falsification battery for one trial across BTC/ETH/SOL."""
    per_symbol: dict[str, Any] = {}
    per_sym_trades: dict[str, pd.DataFrame] = {}
    per_sym_trades_2x: dict[str, pd.DataFrame] = {}
    per_sym_trades_inv: dict[str, pd.DataFrame] = {}
    per_sym_delays_1h: dict[int, dict[str, pd.DataFrame]] = {d: {} for d in (0, 1, 3, 12)}
    per_sym_delays_4h: dict[int, dict[str, pd.DataFrame]] = {d: {} for d in (0, 4, 12, 48)}
    sig_map: dict[str, pd.DataFrame] = {}
    desc = ""
    hold_hours = 0
    span_ms = 0

    with (
        pinned_thread_env(1),
        tier1_light_slot(requested_workers=2, timeout_s=360.0),
    ):
        for sym in MAJORS:
            b1h = bars_1h_map[sym]
            b1h_eval = b1h[b1h["open_ms"] >= EVAL_START_MS]
            span_ms = int(b1h_eval["close_ms"].iloc[-1] - b1h_eval["open_ms"].iloc[0])

            sig_df, hold_hours, desc = build_trial_signals(feat_4h_map[sym], trial_id)
            sig_map[sym] = sig_df
            ledger = ledger_map[sym]

            sim_kwargs = {
                "funding_ledger": ledger,
                "cost_bp_per_side": 10.0,
                "vol_lookback_bars": 168,
                "exit_on_flat": False,
                "exit_on_flip": True,
                "hold_bars": hold_hours,
            }

            base_res = simulate_l2_trades(b1h, sig_df, **sim_kwargs)
            base_m = compute_trade_metrics(
                base_res.trades, total_span_ms=span_ms, leg_weight_total=1.0
            )
            per_sym_trades[sym] = base_res.trades

            # Falsification 1a: Delay sweep in 1h bars (+0/+1/+3/+12h)
            delays_1h = run_delay_sweep(b1h, sig_df, delays=(0, 1, 3, 12), **sim_kwargs)
            for d in (0, 1, 3, 12):
                per_sym_delays_1h[d][sym] = simulate_l2_trades(
                    b1h, sig_df, delay_bars=d, **sim_kwargs
                ).trades
            delay_1h_compact = {
                f"+{d}h": {
                    "trades": m["trades"],
                    "net_pct": round(m["net_pct"], 5),
                    "net_R": round(m["net_R"], 3),
                    "R_over_DD": round(m["R_over_DD"], 3) if m["R_over_DD"] is not None else None,
                    "BE_bp_s": (
                        round(m["breakeven_bp_per_side"], 2)
                        if m["breakeven_bp_per_side"] is not None
                        else None
                    ),
                }
                for d, m in delays_1h.items()
            }

            # Falsification 1b: Delay sweep in 4h signal bars (+0/+1/+3/+12 4h-bars = +0/+4/+12/+48h)
            delays_4h = run_delay_sweep(b1h, sig_df, delays=(0, 4, 12, 48), **sim_kwargs)
            for d in (0, 4, 12, 48):
                per_sym_delays_4h[d][sym] = simulate_l2_trades(
                    b1h, sig_df, delay_bars=d, **sim_kwargs
                ).trades
            delay_4h_compact = {
                f"+{d // 4}b4h({d}h)": {
                    "trades": m["trades"],
                    "net_pct": round(m["net_pct"], 5),
                    "net_R": round(m["net_R"], 3),
                    "BE_bp_s": (
                        round(m["breakeven_bp_per_side"], 2)
                        if m["breakeven_bp_per_side"] is not None
                        else None
                    ),
                }
                for d, m in delays_4h.items()
            }

            # Falsification 2: Inversion probe
            inv_res = simulate_l2_trades(b1h, sig_df, invert_signals=True, **sim_kwargs)
            inv_m = run_inversion_probe(b1h, sig_df, **sim_kwargs)
            per_sym_trades_inv[sym] = inv_res.trades

            # Falsification 3: 2x adverse funding stress
            adv2x_res = simulate_l2_trades(b1h, sig_df, adverse_funding_mult=2.0, **sim_kwargs)
            adv2x_m = compute_trade_metrics(
                adv2x_res.trades, total_span_ms=span_ms, leg_weight_total=1.0
            )
            per_sym_trades_2x[sym] = adv2x_res.trades

            # Falsification 4: Circular-shift & Block permutation p-values (per symbol)
            # 6 bars on 4h = 24h; 42 bars on 4h = 168h (7d)
            perm_circ_r = run_permutation_pvalue(
                b1h,
                sig_df,
                n_perm=n_perm,
                block_size=6,
                mode="circular",
                seed=42,
                metric_key="net_R",
                **sim_kwargs,
            )
            perm_circ_pct = run_permutation_pvalue(
                b1h,
                sig_df,
                n_perm=n_perm,
                block_size=6,
                mode="circular",
                seed=42,
                metric_key="net_pct",
                **sim_kwargs,
            )
            perm_blk_r = run_permutation_pvalue(
                b1h,
                sig_df,
                n_perm=n_perm,
                block_size=42,
                mode="block",
                seed=101,
                metric_key="net_R",
                **sim_kwargs,
            )

            per_symbol[sym] = {
                "metrics": base_m,
                "falsification": {
                    "delay_sweep_1h": delay_1h_compact,
                    "delay_sweep_4h": delay_4h_compact,
                    "inversion": {
                        "trades": inv_m["trades"],
                        "net_pct": round(inv_m["net_pct"], 5),
                        "net_R": round(inv_m["net_R"], 3),
                        "win_rate": round(inv_m["win_rate"], 4),
                        "BE_bp_s": (
                            round(inv_m["breakeven_bp_per_side"], 2)
                            if inv_m["breakeven_bp_per_side"] is not None
                            else None
                        ),
                    },
                    "adverse_funding_2x": {
                        "trades": adv2x_m["trades"],
                        "net_pct": round(adv2x_m["net_pct"], 5),
                        "net_R": round(adv2x_m["net_R"], 3),
                        "funding_pct": round(adv2x_m["funding_pct"], 5),
                        "R_over_DD": (
                            round(adv2x_m["R_over_DD"], 3)
                            if adv2x_m["R_over_DD"] is not None
                            else None
                        ),
                    },
                    "perm_circular_net_R": perm_circ_r,
                    "perm_circular_net_pct": perm_circ_pct,
                    "perm_block7d_net_R": perm_blk_r,
                },
            }

            if not base_res.trades.empty:
                base_res.trades.to_csv(OUT_DIR / f"{trial_id}_{sym}_trades.csv", index=False)

        # Portfolio equal-weight metrics & synchronized portfolio falsification
        port_m = combine_equal_weight_portfolio(per_sym_trades, total_span_ms=span_ms)
        port_2x_m = combine_equal_weight_portfolio(per_sym_trades_2x, total_span_ms=span_ms)
        port_inv_m = combine_equal_weight_portfolio(per_sym_trades_inv, total_span_ms=span_ms)
        port_delays_1h = {
            f"+{d}h": {
                k: combine_equal_weight_portfolio(per_sym_delays_1h[d], total_span_ms=span_ms)[k]
                for k in ("trades", "net_pct", "net_R", "R_over_DD", "breakeven_bp_per_side")
            }
            for d in (0, 1, 3, 12)
        }
        port_delays_4h = {
            f"+{d // 4}b4h({d}h)": {
                k: combine_equal_weight_portfolio(per_sym_delays_4h[d], total_span_ms=span_ms)[k]
                for k in ("trades", "net_pct", "net_R", "R_over_DD", "breakeven_bp_per_side")
            }
            for d in (0, 4, 12, 48)
        }
        port_perm_circ = _run_portfolio_sync_permutation(
            bars_1h_map,
            sig_map,
            ledger_map,
            hold_hours=hold_hours,
            total_span_ms=span_ms,
            n_perm=n_perm,
            block_size_4h=6,
            mode="circular",
            seed=42,
        )
        port_perm_blk = _run_portfolio_sync_permutation(
            bars_1h_map,
            sig_map,
            ledger_map,
            hold_hours=hold_hours,
            total_span_ms=span_ms,
            n_perm=n_perm,
            block_size_4h=42,
            mode="block",
            seed=101,
        )

    return {
        "trial_id": trial_id,
        "description": desc,
        "hold_hours": hold_hours,
        "eval_period": "2022-01-01..2024-12-31 (2021-12 warm-up, tier=discovery)",
        "portfolio_eqw_3majors": port_m,
        "portfolio_falsification": {
            "delay_sweep_1h": port_delays_1h,
            "delay_sweep_4h": port_delays_4h,
            "inversion": {
                "trades": port_inv_m["trades"],
                "net_pct": port_inv_m["net_pct"],
                "net_R": port_inv_m["net_R"],
                "win_rate": port_inv_m["win_rate"],
                "BE_bp_s": port_inv_m["breakeven_bp_per_side"],
            },
            "adverse_funding_2x": {
                "trades": port_2x_m["trades"],
                "net_pct": port_2x_m["net_pct"],
                "net_R": port_2x_m["net_R"],
                "funding_pct": port_2x_m["funding_pct"],
                "R_over_DD": port_2x_m["R_over_DD"],
            },
            "perm_sync_circular": port_perm_circ,
            "perm_sync_block7d": port_perm_blk,
        },
        "per_symbol": per_symbol,
    }


def _fmt_row(label: str, m: dict[str, Any], extra: str = "") -> str:
    by = m["by_year"]
    y_r = "/".join(f"{by[str(y)]['net_R']:+.1f}R" for y in (2022, 2023, 2024))
    y_p = "/".join(f"{by[str(y)]['net_pct']*100:+.1f}%" for y in (2022, 2023, 2024))
    rdd = f"{m['R_over_DD']:.2f}" if m["R_over_DD"] is not None else "N/A"
    be = f"{m['breakeven_bp_per_side']:.1f}" if m["breakeven_bp_per_side"] is not None else "N/A"
    pr = f"{m['payoff_ratio']:.2f}" if m["payoff_ratio"] is not None else "N/A"
    return (
        f"{label:10s} | N={m['trades']:3d} | net={m['net_pct']*100:+6.1f}% ({m['net_R']:+6.2f}R) | "
        f"R/DD={rdd:>5s} MaxDD={m['max_dd_pct']*100:4.1f}%/{m['max_dd_R']:4.1f}R | "
        f"WR={m['win_rate']*100:4.1f}% PR={pr:>4s} BE={be:>5s}bp/s | "
        f"LBTO={m['LBTO']['net_R']:+5.1f}R LBWO={m['LBWO']['net_R']:+5.1f}R | "
        f"yrR=[{y_r}] yr%=[{y_p}] | hold={m['median_hold_h']:.0f}/{m['max_hold_h']:.0f}h "
        f"TiM={m['time_in_mkt_pct']*100:4.1f}%{extra}"
    )


def main() -> None:
    t0 = time.time()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    panels = load_all_major_panels(tier="discovery", include_l1_forward=False)
    bars_1h_map = {
        sym: panels[sym]
        .bars_1h[["open_ms", "close_ms", "available_ms", "open", "high", "low", "close"]]
        .reset_index(drop=True)
        for sym in MAJORS
    }
    feat_4h_map = {
        sym: compute_swing_mr_features(panels[sym].bars_4h, bar_hours=4) for sym in MAJORS
    }
    ledger_map = {sym: panels[sym].funding_ledger for sym in MAJORS}

    results: dict[str, Any] = {}
    for tid in ("T13", "T14"):
        res = run_trial(tid, bars_1h_map, feat_4h_map, ledger_map, n_perm=300)
        results[tid] = res
        pf = res["portfolio_falsification"]
        p_ext = (
            f" | p_circR={pf['perm_sync_circular']['net_R']['p_value']:.3f}"
            f" p_blkR={pf['perm_sync_block7d']['net_R']['p_value']:.3f}"
            f" p_circ%={pf['perm_sync_circular']['net_pct']['p_value']:.3f}"
            f" inv={pf['inversion']['net_R']:+.1f}R"
            f" 2xF={pf['adverse_funding_2x']['net_R']:+.1f}R"
        )
        print(f"\n================ {tid}: {res['description']} ================")
        print(_fmt_row("EQW_3MAJ", res["portfolio_eqw_3majors"], p_ext))
        print("   port_delay_1h:", {k: round(v["net_R"], 2) for k, v in pf["delay_sweep_1h"].items()})
        print("   port_delay_4h:", {k: round(v["net_R"], 2) for k, v in pf["delay_sweep_4h"].items()})
        for sym in MAJORS:
            so = res["per_symbol"][sym]
            sf = so["falsification"]
            s_ext = (
                f" | p_circR={sf['perm_circular_net_R']['p_value']:.3f}"
                f" p_blkR={sf['perm_block7d_net_R']['p_value']:.3f}"
                f" inv={sf['inversion']['net_R']:+.1f}R"
                f" 2xF={sf['adverse_funding_2x']['net_R']:+.1f}R"
            )
            print(_fmt_row(sym, so["metrics"], s_ext))
            print("   delay_1h:", {k: v["net_R"] for k, v in sf["delay_sweep_1h"].items()})

    (OUT_DIR / "l2_results.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"\nSaved l2_results.json in {time.time() - t0:.1f}s")


if __name__ == "__main__":
    main()
