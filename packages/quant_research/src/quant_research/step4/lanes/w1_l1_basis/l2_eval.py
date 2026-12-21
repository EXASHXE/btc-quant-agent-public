"""L2 Execution & Falsification Runner for FAM-01 / W1-L1 Majors Funding & Basis.

Consumes reserved L2 trial IDs:
- T01: FAM01_T01_BASIS_WASHOUT_INFLECTION (H2c: causal 168h basis washout + 4h snapback inflection,
       LONG-only + cash abstention, fixed 168h hold)
- T02: FAM01_T02_FUNDING_Z720_WASHOUT (H3d: causal 30d settled-funding z-score washout,
       LONG-only + cash abstention, fixed 72h hold)

Uses eval-common's shared L2 harness (quant_research.step4.lanes.common.eval_harness) strictly on
Discovery tier (2021-12 warm-up, evaluated on 2022-01-01..2024-12-31).
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pandas as pd
from quant_research.step4.compute_gate import tier1_light_slot
from quant_research.step4.dev_loader import load_dev_dataset, load_funding
from quant_research.step4.lanes.common.eval_harness import (
    FundingLedger,
    build_funding_ledger,
    compute_trade_metrics,
    run_delay_sweep,
    run_inversion_probe,
    run_permutation_pvalue,
    simulate_l2_trades,
)
from quant_research.step4.lanes.w1_l1_basis.data_panel import MAJORS, load_symbol_panel
from quant_research.step4.lanes.w1_l1_basis.l1_scan import enrich_features

OUT_DIR = Path("/root/workspace/quant/evidence/PKG-STEP4-W1-L1-BASIS")
EVAL_START_MS = int(pd.Timestamp("2022-01-01T00:00:00Z").value // 1_000_000)


def load_common_funding_ledgers() -> dict[str, FundingLedger]:
    """Build eval-common FundingLedger per major using mark_klines (5m) causally."""
    ledgers: dict[str, FundingLedger] = {}
    with tier1_light_slot(requested_workers=2, timeout_s=300.0):
        for sym in MAJORS:
            f_raw = load_funding(sym, tier="discovery")
            m_5m = load_dev_dataset(
                sym, "mark_klines", market_type="perp", frame="5m", tier="discovery",
                columns=["open_ms", "close"],
            )
            df_led = build_funding_ledger(f_raw, m_5m, max_mark_stale_ms=600_000)
            ledgers[sym] = FundingLedger(df_led)
    return ledgers


def build_trial_signals(df: pd.DataFrame, trial_id: str) -> tuple[pd.DataFrame, int, str]:
    """Return (signals_df[decision_ms, signal], hold_bars, description) on 2022-2024 Discovery."""
    sub = df[df["open_ms"] >= EVAL_START_MS].copy()
    if trial_id == "T01":
        # H2c: Pure Basis Washout Inflection (LONG-only, CASH otherwise)
        sig = ((sub["prem_z_168_min24"] < -1.8) & (sub["d_prem_4h_z"] > 0.8)).fillna(False).astype("int64")
        desc = "H2c Basis Washout Inflection: min_24h(prem_z_168) < -1.8 AND d_prem_4h_z > +0.8 -> LONG, 168h hold"
        hold_bars = 168
    elif trial_id == "T02":
        # H3d: 30d Causal Settled-Funding Washout (LONG-only, CASH otherwise)
        sig = (sub["cum_fr_24h_z720"] < -2.0).fillna(False).astype("int64")
        desc = "H3d Settled Funding Washout: cum_fr_24h_z720 < -2.0 -> LONG, 72h hold"
        hold_bars = 72
    else:
        raise ValueError(f"Unknown trial_id: {trial_id}")

    sig_df = pd.DataFrame({
        "decision_ms": sub["decision_ms"].to_numpy(dtype="int64"),
        "signal": sig.to_numpy(dtype="int64"),
    })
    return sig_df, hold_bars, desc


def combine_equal_weight_portfolio(
    per_sym_trades: dict[str, pd.DataFrame],
    total_span_ms: int,
) -> dict[str, Any]:
    """Combine per-symbol L2 trade tables into a 1/N equal-notional 3-major portfolio summary.

    Each asset gets 1/3 fixed notional (so gross portfolio exposure when all 3 are open = 1.0x),
    and 1/3 R-weight per trade so portfolio 1R stays comparable to single-asset 1R.
    """
    frames = []
    n_syms = len(per_sym_trades)
    w = 1.0 / n_syms
    for sym, tdf in per_sym_trades.items():
        if tdf.empty:
            continue
        c = tdf.copy()
        c["symbol"] = sym
        for col in ("gross_price_pct", "funding_pct", "gross_pct", "cost_pct", "net_pct", "gross_R", "net_R"):
            c[col] = c[col] * w
        frames.append(c)
    if not frames:
        return compute_trade_metrics(pd.DataFrame(), total_span_ms=total_span_ms, leg_weight_total=w)
    all_t = pd.concat(frames, ignore_index=True)
    # Note: breakeven_bp_per_side divides gross_pct by (2 * trades * leg_weight_total) = 2 * trades * (1/3)
    # which recovers the exact average gross bp/side per trade!
    m = compute_trade_metrics(all_t, total_span_ms=total_span_ms, leg_weight_total=w)
    # Portfolio gross exposure time-in-market = weighted average of per-symbol TiM (1/N each)
    if total_span_ms > 0 and n_syms > 0:
        avg_tim = float(
            sum(float((tdf["exit_ms"] - tdf["entry_ms"]).sum()) / total_span_ms for tdf in per_sym_trades.values() if not tdf.empty)
            / n_syms
        )
        m["time_in_mkt_pct"] = min(1.0, avg_tim)
    return m


def run_trial(
    trial_id: str,
    dfs: dict[str, pd.DataFrame],
    ledgers: dict[str, FundingLedger],
    *,
    n_perm: int = 300,
) -> dict[str, Any]:
    """Execute full L2 evaluation + falsification battery for one trial across BTC/ETH/SOL."""
    per_symbol: dict[str, Any] = {}
    per_sym_trades: dict[str, pd.DataFrame] = {}
    per_sym_trades_2x: dict[str, pd.DataFrame] = {}
    desc = ""
    hold_bars = 0
    span_ms = 0

    with tier1_light_slot(requested_workers=2, timeout_s=300.0):
        for sym in MAJORS:
            df = dfs[sym]
            bars_eval = df[df["open_ms"] >= EVAL_START_MS][
                ["open_ms", "close_ms", "available_ms", "open", "high", "low", "close"]
            ].reset_index(drop=True)
            # Keep 2021-12 bars in bars_df ONLY so causal vol_lookback_bars=168 has warm history at Jan 1 2022!
            bars_full = df[
                ["open_ms", "close_ms", "available_ms", "open", "high", "low", "close"]
            ].reset_index(drop=True)
            span_ms = int(bars_eval["close_ms"].iloc[-1] - bars_eval["open_ms"].iloc[0])

            sig_df, hold_bars, desc = build_trial_signals(df, trial_id)
            ledger = ledgers[sym]

            sim_kwargs = {
                "funding_ledger": ledger,
                "cost_bp_per_side": 10.0,
                "vol_lookback_bars": 168,
                "exit_on_flat": False,
                "exit_on_flip": True,
                "hold_bars": hold_bars,
            }

            base_res = simulate_l2_trades(bars_full, sig_df, **sim_kwargs)
            # Recompute time_in_mkt over the 2022-2024 evaluation span (not including 2021-12 warm-up)
            base_metrics = compute_trade_metrics(base_res.trades, total_span_ms=span_ms, leg_weight_total=1.0)
            per_sym_trades[sym] = base_res.trades

            # Falsification 1: Delay sweep (+0/+1/+3/+12 bars)
            delays = run_delay_sweep(bars_full, sig_df, delays=(0, 1, 3, 12), **sim_kwargs)
            delay_compact = {
                f"+{d}h": {
                    "trades": m["trades"],
                    "net_pct": round(m["net_pct"], 5),
                    "net_R": round(m["net_R"], 3),
                    "R_over_DD": round(m["R_over_DD"], 3) if m["R_over_DD"] is not None else None,
                    "BE_bp_s": round(m["breakeven_bp_per_side"], 2) if m["breakeven_bp_per_side"] is not None else None,
                }
                for d, m in delays.items()
            }

            # Falsification 2: Inversion probe
            inv_m = run_inversion_probe(bars_full, sig_df, **sim_kwargs)

            # Falsification 3: 2x adverse funding stress
            adv2x_res = simulate_l2_trades(bars_full, sig_df, adverse_funding_mult=2.0, **sim_kwargs)
            adv2x_m = compute_trade_metrics(adv2x_res.trades, total_span_ms=span_ms, leg_weight_total=1.0)
            per_sym_trades_2x[sym] = adv2x_res.trades

            # Falsification 4: Circular-shift AND block permutation p-values (on net_R and net_pct)
            perm_circ_r = run_permutation_pvalue(
                bars_full, sig_df, n_perm=n_perm, block_size=24, mode="circular",
                seed=42, metric_key="net_R", **sim_kwargs,
            )
            perm_circ_pct = run_permutation_pvalue(
                bars_full, sig_df, n_perm=n_perm, block_size=24, mode="circular",
                seed=42, metric_key="net_pct", **sim_kwargs,
            )
            perm_blk_r = run_permutation_pvalue(
                bars_full, sig_df, n_perm=n_perm, block_size=168, mode="block",
                seed=101, metric_key="net_R", **sim_kwargs,
            )

            per_symbol[sym] = {
                "metrics": base_metrics,
                "falsification": {
                    "delay_sweep": delay_compact,
                    "inversion": {
                        "trades": inv_m["trades"],
                        "net_pct": round(inv_m["net_pct"], 5),
                        "net_R": round(inv_m["net_R"], 3),
                        "win_rate": round(inv_m["win_rate"], 4),
                        "BE_bp_s": round(inv_m["breakeven_bp_per_side"], 2) if inv_m["breakeven_bp_per_side"] is not None else None,
                    },
                    "adverse_funding_2x": {
                        "trades": adv2x_m["trades"],
                        "net_pct": round(adv2x_m["net_pct"], 5),
                        "net_R": round(adv2x_m["net_R"], 3),
                        "funding_pct": round(adv2x_m["funding_pct"], 5),
                        "R_over_DD": round(adv2x_m["R_over_DD"], 3) if adv2x_m["R_over_DD"] is not None else None,
                    },
                    "perm_circular_net_R": perm_circ_r,
                    "perm_circular_net_pct": perm_circ_pct,
                    "perm_block168_net_R": perm_blk_r,
                },
            }

            # Save trade log for auditability
            if not base_res.trades.empty:
                base_res.trades.to_csv(OUT_DIR / f"{trial_id}_{sym}_trades.csv", index=False)

    # Equal-weight 3-major portfolio summary + 2x funding stress
    port_m = combine_equal_weight_portfolio(per_sym_trades, total_span_ms=span_ms)
    port_2x_m = combine_equal_weight_portfolio(per_sym_trades_2x, total_span_ms=span_ms)

    return {
        "trial_id": trial_id,
        "description": desc,
        "hold_bars": hold_bars,
        "eval_period": "2022-01-01..2024-12-31 (2021-12 warm-up, tier=discovery)",
        "portfolio_eqw_3majors": port_m,
        "portfolio_eqw_3majors_2x_adv_funding": {
            "trades": port_2x_m["trades"],
            "net_pct": port_2x_m["net_pct"],
            "net_R": port_2x_m["net_R"],
            "funding_pct": port_2x_m["funding_pct"],
            "R_over_DD": port_2x_m["R_over_DD"],
        },
        "per_symbol": per_symbol,
    }


def _fmt_row(label: str, m: dict[str, Any], fals: dict[str, Any] | None = None) -> str:
    by = m["by_year"]
    y_str = "/".join(f"{by[str(y)]['net_R']:+.1f}R" for y in (2022, 2023, 2024))
    y_pct = "/".join(f"{by[str(y)]['net_pct']*100:+.1f}%" for y in (2022, 2023, 2024))
    rdd = f"{m['R_over_DD']:.2f}" if m["R_over_DD"] is not None else "N/A"
    be = f"{m['breakeven_bp_per_side']:.1f}" if m["breakeven_bp_per_side"] is not None else "N/A"
    pr = f"{m['payoff_ratio']:.2f}" if m["payoff_ratio"] is not None else "N/A"
    p_str = ""
    if fals is not None:
        p_circ = fals["perm_circular_net_R"]["p_value"]
        p_blk = fals["perm_block168_net_R"]["p_value"]
        inv_r = fals["inversion"]["net_R"]
        d12 = fals["delay_sweep"]["+12h"]["net_R"]
        f2x = fals["adverse_funding_2x"]["net_R"]
        p_str = f" | p_circ={p_circ:.3f} p_blk={p_blk:.3f} inv={inv_r:+.1f}R d12={d12:+.1f}R 2xF={f2x:+.1f}R"
    return (
        f"{label:12s} | N={m['trades']:3d} | net={m['net_pct']*100:+6.1f}% ({m['net_R']:+6.2f}R) | "
        f"R/DD={rdd:>5s} MaxDD={m['max_dd_pct']*100:5.1f}%/{m['max_dd_R']:4.1f}R | "
        f"WR={m['win_rate']*100:4.1f}% PR={pr:>4s} BE={be:>5s}bp/s | "
        f"LBTO={m['LBTO']['net_R']:+5.1f}R LBWO={m['LBWO']['net_R']:+5.1f}R | "
        f"yrR=[{y_str}] yr%=[{y_pct}] | hold={m['median_hold_h']:.0f}/{m['max_hold_h']:.0f}h "
        f"TiM={m['time_in_mkt_pct']*100:4.1f}%{p_str}"
    )


def main() -> None:
    t0 = time.time()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    panels = {sym: load_symbol_panel(sym) for sym in MAJORS}
    dfs = enrich_features(panels)
    ledgers = load_common_funding_ledgers()

    results: dict[str, Any] = {}
    for tid in ("T01", "T02"):
        res = run_trial(tid, dfs, ledgers, n_perm=300)
        results[tid] = res
        print(f"\n================ {tid}: {res['description']} ================")
        print(_fmt_row("EQW_3MAJ", res["portfolio_eqw_3majors"]))
        for sym in MAJORS:
            s_obj = res["per_symbol"][sym]
            print(_fmt_row(sym, s_obj["metrics"], s_obj["falsification"]))
            print("   delay_sweep:", s_obj["falsification"]["delay_sweep"])

    (OUT_DIR / "l2_results.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"\nSaved l2_results.json in {time.time() - t0:.1f}s")


if __name__ == "__main__":
    main()
