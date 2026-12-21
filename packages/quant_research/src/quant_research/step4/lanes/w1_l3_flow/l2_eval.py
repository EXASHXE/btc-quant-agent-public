"""L2 Execution & Falsification Runner for FAM-03 / W1-L3 Perp-Spot Flow.

Frozen Trials (NO L2 parameter tuning):
- T05: SPOT_ABSORB_REGIME_72H
  Price-vs-Spot-CVD passive absorption (z_30d(ret_72h) - z_30d(ncvd_spot_72h))
  with spot-dominated liquidity regime gate (perp_share_z_72h < 0.0 -> dynamic CASH abstention
  when perp leverage share is elevated), 4h bars, |z| >= 1.5, 72h (18-bar) hold / flip exit.
- T06: WHALE_PERP_SPOT_DIV_72H
  Pure-flow whale-weighted perp-minus-spot taker CVD divergence (ZERO price-return input),
  4h bars, |z| >= 1.5, 72h (18-bar) hold / flip exit.

Uses eval-common's eval_harness exclusively for:
- causal FundingLedger.from_frames(funding, mark_klines_5m)
- simulate_l2_trades (k+1 open fill >= decision_ms, 10bp/side Taker, exact funding, <=504h cap,
  zero compounding, both 1x fixed-notional % and vol-normalized 1R)
- falsification probes: delay (+1/+3/+12 bars), inversion, circular permutation p-value,
  2x adverse funding stress, plus mechanism-attribution placebo (plain ret_72h).
"""
from __future__ import annotations

import json
from typing import Any

import numpy as np
import pandas as pd
from quant_research.step4.compute_gate import pinned_thread_env, tier1_light_slot
from quant_research.step4.dev_loader import load_dev_dataset, load_funding
from quant_research.step4.lanes.common.eval_harness import (
    HOUR_MS,
    FundingLedger,
    assert_causal_alignment,
    compute_trade_metrics,
    run_delay_sweep,
    run_inversion_probe,
    run_permutation_pvalue,
    simulate_l2_trades,
)
from quant_research.step4.lanes.w1_l3_flow.data_prep import (
    FUNDING_COLS,
    MARK_COLS,
    SYMBOLS,
    load_symbol_bundle,
)
from quant_research.step4.lanes.w1_l3_flow.l1_scan import (
    CACHE_DIR,
    EVIDENCE_DIR,
    _zscore,
    build_flow_features,
)

DISCOVERY_EVAL_START_MS = int(pd.Timestamp("2022-01-01T00:00:00Z").value // 10**6)
HOLD_BARS_4H = 18  # 72h on 4h bars (<< 504h hard cap)
BAR_HOURS = 4


def _build_eval_funding_ledgers() -> dict[str, tuple[FundingLedger, dict[str, Any]]]:
    """Load raw funding & 5m mark_klines via dev_loader and build eval_harness FundingLedgers."""
    ledgers: dict[str, tuple[FundingLedger, dict[str, Any]]] = {}
    with tier1_light_slot(requested_workers=2, timeout_s=300.0), pinned_thread_env(1):
        for sym in SYMBOLS:
            fd = load_funding(sym, tier="discovery", columns=FUNDING_COLS)
            mk = load_dev_dataset(
                sym, "mark_klines", market_type="perp", frame="5m",
                tier="discovery", columns=MARK_COLS,
            )
            ledger = FundingLedger.from_frames(fd, mk)
            df_l = ledger.df
            info = {
                "n_settlements": len(df_l),
                "n_stale_mark": int(df_l["mark_stale"].sum()) if "mark_stale" in df_l.columns else 0,
                "intervals": {
                    str(int(k)): int(v)
                    for k, v in df_l["interval_hours"].dropna().value_counts().to_dict().items()
                },
            }
            ledgers[sym] = (ledger, info)
    return ledgers


def _make_signals_df(feat_df: pd.DataFrame, sig_arr: np.ndarray) -> pd.DataFrame:
    """Create strictly causal signals_df restricted to 2022-01-01..2024-12-31 (2021-12 warmup=0)."""
    dec = feat_df["decision_ms"].to_numpy(dtype="int64")
    # Verify feature availability <= decision_ms
    valid_spot = feat_df["spot_available_ms"].notna()
    assert_causal_alignment(
        feat_df.loc[valid_spot, "spot_available_ms"],
        feat_df.loc[valid_spot, "decision_ms"],
        label="spot_klines",
    )
    # Zero out 2021-12 warmup & bars with missing spot
    active = (feat_df["open_ms"].to_numpy(dtype="int64") >= DISCOVERY_EVAL_START_MS) & valid_spot.to_numpy()
    clean_sig = np.where(active, sig_arr, 0).astype("int64")
    return pd.DataFrame({"decision_ms": dec, "signal": clean_sig})


def _combine_portfolio_trades(
    trades_by_sym: dict[str, pd.DataFrame],
    symbols: tuple[str, ...],
    total_span_ms: int,
) -> dict[str, Any]:
    """Compute equal-weight (1/N per symbol) portfolio L2 metrics from per-symbol trade ledgers."""
    parts = []
    w = 1.0 / float(len(symbols))
    for sym in symbols:
        t = trades_by_sym[sym]
        if t.empty:
            continue
        tc = t.copy()
        tc["symbol"] = sym
        for col in ("gross_price_pct", "funding_pct", "gross_pct", "cost_pct", "net_pct", "gross_R", "net_R"):
            tc[col] = tc[col] * w
        parts.append(tc)
    if not parts:
        return compute_trade_metrics(pd.DataFrame(), total_span_ms=total_span_ms, leg_weight_total=1.0)
    all_t = pd.concat(parts, ignore_index=True).sort_values("exit_ms", kind="mergesort").reset_index(drop=True)
    # Note: because each trade's pct/cost was scaled by w=1/N, leg_weight_total=w keeps BE (bp/s) exact!
    return compute_trade_metrics(all_t, total_span_ms=total_span_ms, leg_weight_total=w)


def _compact_metrics(m: dict[str, Any]) -> dict[str, Any]:
    """Round metrics cleanly for JSON/reporting."""
    def r(v: Any, nd: int = 4) -> Any:
        if v is None:
            return None
        if isinstance(v, (int, np.integer)):
            return int(v)
        if isinstance(v, (float, np.floating)):
            return round(float(v), nd) if np.isfinite(v) else None
        return v

    return {
        "trades": int(m["trades"]),
        "net_pct": r(m["net_pct"] * 100.0, 2),  # expressed in % (e.g. 12.34 means +12.34%)
        "gross_pct": r(m["gross_pct"] * 100.0, 2),
        "gross_price_pct": r(m["gross_price_pct"] * 100.0, 2),
        "funding_pct": r(m["funding_pct"] * 100.0, 2),
        "cost_pct": r(m["cost_pct"] * 100.0, 2),
        "net_R": r(m["net_R"], 2),
        "mean_R": r(m["mean_R"], 4),
        "R_over_DD": r(m["R_over_DD"], 2),
        "max_dd_pct": r(m["max_dd_pct"] * 100.0, 2),
        "max_dd_R": r(m["max_dd_R"], 2),
        "win_rate_pct": r(m["win_rate"] * 100.0, 2),
        "payoff_ratio": r(m["payoff_ratio"], 3),
        "breakeven_bp_per_side": r(m["breakeven_bp_per_side"], 2),
        "LBTO": {
            "net_pct": r(m["LBTO"]["net_pct"] * 100.0, 2),
            "net_R": r(m["LBTO"]["net_R"], 2),
        },
        "LBWO": {
            "net_pct": r(m["LBWO"]["net_pct"] * 100.0, 2),
            "net_R": r(m["LBWO"]["net_R"], 2),
        },
        "by_year": {
            yr: {
                "trades": int(d["trades"]),
                "net_pct": r(d["net_pct"] * 100.0, 2),
                "net_R": r(d["net_R"], 2),
                "win_rate_pct": r(d["win_rate"] * 100.0, 2),
            }
            for yr, d in m["by_year"].items()
            if yr in ("2022", "2023", "2024")
        },
        "long_vs_short": {
            side: {
                "trades": int(d["trades"]),
                "net_pct": r(d["net_pct"] * 100.0, 2),
                "net_R": r(d["net_R"], 2),
                "win_rate_pct": r(d["win_rate"] * 100.0, 2),
            }
            for side, d in m["long_vs_short"].items()
        },
        "median_hold_h": r(m["median_hold_h"], 1),
        "max_hold_h": r(m["max_hold_h"], 1),
        "time_in_mkt_pct": r(m["time_in_mkt_pct"] * 100.0, 2),
    }


def _eval_trial(
    trial_id: str,
    description: str,
    panels: dict[str, pd.DataFrame],
    ledgers: dict[str, FundingLedger],
    signals_by_sym: dict[str, pd.DataFrame],
    *,
    run_perm: bool = True,
    n_perm: int = 200,
) -> dict[str, Any]:
    sim_kw = {
        "cost_bp_per_side": 10.0,
        "max_hold_ms": 504 * HOUR_MS,
        "vol_lookback_bars": 168,  # 28d on 4h bars (cleanly warmed up by 2021-12)
        "exit_on_flat": False,
        "exit_on_flip": True,
        "hold_bars": HOLD_BARS_4H,
    }

    per_symbol: dict[str, Any] = {}
    trades_by_sym: dict[str, pd.DataFrame] = {}
    eval_span_ms = int(
        pd.Timestamp("2025-01-01T00:00:00Z").value // 10**6 - DISCOVERY_EVAL_START_MS
    )

    for sym in SYMBOLS:
        bars = panels[sym]
        sig_df = signals_by_sym[sym]
        ledger = ledgers[sym]

        base = simulate_l2_trades(bars, sig_df, funding_ledger=ledger, **sim_kw)
        trades_by_sym[sym] = base.trades

        # Recompute metrics over the exact 2022-2024 span for accurate time_in_mkt_pct
        m_base = compute_trade_metrics(base.trades, total_span_ms=eval_span_ms, leg_weight_total=1.0)

        # Falsification 1: Delay sweep (+1, +3, +12 bars = +4h, +12h, +48h)
        delays_raw = run_delay_sweep(bars, sig_df, delays=(0, 1, 3, 12), funding_ledger=ledger, **sim_kw)
        delay_summary = {
            f"+{d}bar({d*BAR_HOURS}h)": {
                "trades": int(dm["trades"]),
                "net_pct": round(dm["net_pct"] * 100.0, 2),
                "net_R": round(dm["net_R"], 2),
                "R_over_DD": round(dm["R_over_DD"], 2) if dm["R_over_DD"] is not None else None,
                "be_bp": round(dm["breakeven_bp_per_side"], 2) if dm["breakeven_bp_per_side"] is not None else None,
            }
            for d, dm in delays_raw.items()
        }

        # Falsification 2: Inversion
        inv_raw = run_inversion_probe(bars, sig_df, funding_ledger=ledger, **sim_kw)
        inv_summary = {
            "trades": int(inv_raw["trades"]),
            "net_pct": round(inv_raw["net_pct"] * 100.0, 2),
            "net_R": round(inv_raw["net_R"], 2),
            "be_bp": round(inv_raw["breakeven_bp_per_side"], 2) if inv_raw["breakeven_bp_per_side"] is not None else None,
        }

        # Falsification 3: 2x adverse funding stress
        f2x_raw = simulate_l2_trades(
            bars, sig_df, funding_ledger=ledger, adverse_funding_mult=2.0, **sim_kw
        ).metrics
        f2x_summary = {
            "trades": int(f2x_raw["trades"]),
            "net_pct": round(f2x_raw["net_pct"] * 100.0, 2),
            "net_R": round(f2x_raw["net_R"], 2),
            "funding_pct": round(f2x_raw["funding_pct"] * 100.0, 2),
            "R_over_DD": round(f2x_raw["R_over_DD"], 2) if f2x_raw["R_over_DD"] is not None else None,
        }

        # Falsification 4: Circular-shift permutation p-value (only over 2022-2024 slice to preserve warmup)
        perm_summary = None
        if run_perm:
            sig_eval = sig_df.loc[sig_df["decision_ms"] >= DISCOVERY_EVAL_START_MS].reset_index(drop=True)
            perm_r = run_permutation_pvalue(
                bars, sig_eval, n_perm=n_perm, block_size=HOLD_BARS_4H, mode="circular",
                seed=42, funding_ledger=ledger, metric_key="net_R", **sim_kw
            )
            perm_p = run_permutation_pvalue(
                bars, sig_eval, n_perm=n_perm, block_size=HOLD_BARS_4H, mode="circular",
                seed=42, funding_ledger=ledger, metric_key="net_pct", **sim_kw
            )
            perm_summary = {
                "n_perm": n_perm,
                "net_R_obs": round(perm_r["observed"], 2),
                "net_R_p_value": round(perm_r["p_value"], 4),
                "net_R_z_score": round(perm_r["z_score"], 2),
                "net_R_null_p95": round(perm_r["null_p95"], 2),
                "net_pct_obs": round(perm_p["observed"] * 100.0, 2),
                "net_pct_p_value": round(perm_p["p_value"], 4),
                "net_pct_z_score": round(perm_p["z_score"], 2),
            }

        # Zero-fee split audit for BTC (2022-07-08 .. 2023-03-22)
        zf_audit = None
        if sym == "BTCUSDT" and not base.trades.empty:
            zf_s = int(pd.Timestamp("2022-07-08T00:00:00Z").value // 10**6)
            zf_e = int(pd.Timestamp("2023-03-22T00:00:00Z").value // 10**6)
            in_zf = (base.trades["entry_ms"] >= zf_s) & (base.trades["entry_ms"] <= zf_e)
            zf_audit = {
                "in_zero_fee_trades": int(in_zf.sum()),
                "in_zero_fee_net_pct": round(float(base.trades.loc[in_zf, "net_pct"].sum() * 100.0), 2),
                "in_zero_fee_net_R": round(float(base.trades.loc[in_zf, "net_R"].sum()), 2),
                "outside_zero_fee_trades": int((~in_zf).sum()),
                "outside_zero_fee_net_pct": round(float(base.trades.loc[~in_zf, "net_pct"].sum() * 100.0), 2),
                "outside_zero_fee_net_R": round(float(base.trades.loc[~in_zf, "net_R"].sum()), 2),
            }

        per_symbol[sym] = {
            "metrics": _compact_metrics(m_base),
            "falsification": {
                "delay_sweep": delay_summary,
                "inversion": inv_summary,
                "adverse_funding_2x": f2x_summary,
                "circular_permutation": perm_summary,
            },
            "zero_fee_audit": zf_audit,
        }

    port_all = _combine_portfolio_trades(trades_by_sym, SYMBOLS, eval_span_ms)
    port_btc_eth = _combine_portfolio_trades(trades_by_sym, ("BTCUSDT", "ETHUSDT"), eval_span_ms)

    # Portfolio-level falsification (2x funding, inversion, delay) aggregated equal-weight across all 3
    port_falsif = {}
    for label, kw_extra in [
        ("delay_+1bar(4h)", {"delay_bars": 1}),
        ("delay_+3bar(12h)", {"delay_bars": 3}),
        ("delay_+12bar(48h)", {"delay_bars": 12}),
        ("inversion", {"invert_signals": True}),
        ("adverse_funding_2x", {"adverse_funding_mult": 2.0}),
    ]:
        tmap = {
            sym: simulate_l2_trades(
                panels[sym], signals_by_sym[sym], funding_ledger=ledgers[sym], **sim_kw, **kw_extra
            ).trades
            for sym in SYMBOLS
        }
        pm = _combine_portfolio_trades(tmap, SYMBOLS, eval_span_ms)
        port_falsif[label] = {
            "trades": int(pm["trades"]),
            "net_pct": round(pm["net_pct"] * 100.0, 2),
            "net_R": round(pm["net_R"], 2),
            "R_over_DD": round(pm["R_over_DD"], 2) if pm["R_over_DD"] is not None else None,
            "be_bp": round(pm["breakeven_bp_per_side"], 2) if pm["breakeven_bp_per_side"] is not None else None,
        }

    return {
        "trial_id": trial_id,
        "description": description,
        "per_symbol": per_symbol,
        "portfolio_3majors_eqw": _compact_metrics(port_all),
        "portfolio_btc_eth_eqw": _compact_metrics(port_btc_eth),
        "portfolio_3majors_falsification": port_falsif,
    }


def run_l2_experiments() -> dict[str, Any]:
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    ledgers_info = _build_eval_funding_ledgers()
    ledgers = {s: v[0] for s, v in ledgers_info.items()}
    funding_audit = {s: v[1] for s, v in ledgers_info.items()}

    panels: dict[str, pd.DataFrame] = {}
    feats: dict[str, pd.DataFrame] = {}
    for sym in SYMBOLS:
        panel, _, _ = load_symbol_bundle(sym, bar_hours=BAR_HOURS, cache_dir=CACHE_DIR)
        panels[sym] = panel
        feats[sym] = build_flow_features(panel, bar_hours=BAR_HOURS)

    # T05: Spot Passive Absorption + Spot-Dominated Regime Gate
    sig_t05: dict[str, pd.DataFrame] = {}
    # T06: Pure-Flow Whale-Weighted Perp-vs-Spot Taker Divergence (zero price return)
    sig_t06: dict[str, pd.DataFrame] = {}
    # Placebo P0 (NOT an L2 trial; diagnostic attribution baseline for T05):
    # Plain 72h return momentum with identical perp_share_z < 0 gate & 72h hold
    sig_placebo_mom: dict[str, pd.DataFrame] = {}

    for sym in SYMBOLS:
        f = feats[sym]
        # T05
        abs_spot = f["H2_abs_spot_72h"].to_numpy(dtype=float)
        ps_z = f["H3_perp_share_z_72h"].to_numpy(dtype=float)
        gate_spot = np.isfinite(ps_z) & (ps_z < 0.0)
        s5 = np.where(gate_spot & (abs_spot >= 1.5), 1, np.where(gate_spot & (abs_spot <= -1.5), -1, 0))
        sig_t05[sym] = _make_signals_df(f, s5)

        # T06
        wpms = (-f["H4_whale_div_sp_72h"]).to_numpy(dtype=float)
        s6 = np.where(wpms >= 1.5, 1, np.where(wpms <= -1.5, -1, 0))
        sig_t06[sym] = _make_signals_df(f, s6)

        # Mechanism-attribution placebo: plain z_30d(ret_72h) with identical spot-dom gate
        ret72 = np.log(f["close"] / f["close"].shift(18))
        z_ret72 = _zscore(ret72, 180).to_numpy(dtype=float)
        sp = np.where(gate_spot & (z_ret72 >= 1.5), 1, np.where(gate_spot & (z_ret72 <= -1.5), -1, 0))
        sig_placebo_mom[sym] = _make_signals_df(f, sp)

    res_t05 = _eval_trial(
        "T05",
        "SPOT_ABSORB_REGIME_72H: z_30d(ret_72h) - z_30d(ncvd_spot_72h), |z|>=1.5, gated by perp_share_z_72h<0, 4h bars, 72h hold/flip",
        panels, ledgers, sig_t05, run_perm=True, n_perm=200,
    )
    res_t06 = _eval_trial(
        "T06",
        "WHALE_PERP_SPOT_DIV_72H: whale_flow_perp_72h - whale_flow_spot_72h (zero price-return input), |z|>=1.5, 4h bars, 72h hold/flip",
        panels, ledgers, sig_t06, run_perm=True, n_perm=200,
    )
    res_placebo = _eval_trial(
        "PLACEBO_MOM_72H",
        "Diagnostic Attribution Baseline (NOT an L2 trial): z_30d(ret_72h), |z|>=1.5, identical perp_share_z_72h<0 gate & 72h hold",
        panels, ledgers, sig_placebo_mom, run_perm=False,
    )

    out = {
        "lane": "FAM-03 / W1-L3-MAJORS-PERP-SPOT-FLOW",
        "tier": "discovery",
        "eval_window": "2022-01-01..2024-12-31 (2021-12 warmup)",
        "trials_used": ["T05", "T06"],
        "funding_audit": funding_audit,
        "T05": res_t05,
        "T06": res_t06,
        "diagnostic_placebo_momentum": res_placebo,
    }
    out_path = EVIDENCE_DIR / "l2_results.json"
    out_path.write_text(json.dumps(out, indent=2), encoding="utf-8")
    return out


def _print_summary(out: dict[str, Any]) -> None:
    for key in ("T05", "T06", "diagnostic_placebo_momentum"):
        r = out[key]
        print(f"\n==================== {r['trial_id']} ====================")
        print(r["description"])
        header = f"{'Target':14s} {'Tr':>4s} {'Net%':>7s} {'NetR':>7s} {'R/DD':>5s} {'MDD%':>6s} {'WR%':>5s} {'Pay':>5s} {'BEbp':>6s} {'LBTO%':>7s} {'LBWO%':>7s} {'22/23/24 Net%':>20s} {'L/S Net%':>15s} {'MedH':>5s}"
        print(header)
        for label, m in [
            ("BTCUSDT", r["per_symbol"]["BTCUSDT"]["metrics"]),
            ("ETHUSDT", r["per_symbol"]["ETHUSDT"]["metrics"]),
            ("SOLUSDT", r["per_symbol"]["SOLUSDT"]["metrics"]),
            ("PORT_3MAJ", r["portfolio_3majors_eqw"]),
            ("PORT_BTC_ETH", r["portfolio_btc_eth_eqw"]),
        ]:
            by = m["by_year"]
            ys = f"{by['2022']['net_pct']:+.1f}/{by['2023']['net_pct']:+.1f}/{by['2024']['net_pct']:+.1f}"
            ls = m["long_vs_short"]
            lss = f"{ls['long']['net_pct']:+.1f}/{ls['short']['net_pct']:+.1f}"
            rdd = f"{m['R_over_DD']:.2f}" if m["R_over_DD"] is not None else "n/a"
            pay = f"{m['payoff_ratio']:.2f}" if m["payoff_ratio"] is not None else "n/a"
            be = f"{m['breakeven_bp_per_side']:.1f}" if m["breakeven_bp_per_side"] is not None else "n/a"
            print(
                f"{label:14s} {m['trades']:4d} {m['net_pct']:+7.2f} {m['net_R']:+7.2f} {rdd:>5s} "
                f"{m['max_dd_pct']:6.2f} {m['win_rate_pct']:5.1f} {pay:>5s} {be:>6s} "
                f"{m['LBTO']['net_pct']:+7.2f} {m['LBWO']['net_pct']:+7.2f} {ys:>20s} {lss:>15s} {m['median_hold_h']:5.1f}"
            )
        if key != "diagnostic_placebo_momentum":
            print("  -- Portfolio Falsification --")
            for fk, fv in r["portfolio_3majors_falsification"].items():
                print(f"    {fk:20s}: {fv}")
            print("  -- Per-Symbol Permutation & Zero-Fee Audit --")
            for sym in SYMBOLS:
                cp = r["per_symbol"][sym]["falsification"]["circular_permutation"]
                zf = r["per_symbol"][sym]["zero_fee_audit"]
                print(f"    {sym} perm: {cp}")
                if zf:
                    print(f"    {sym} zero_fee: {zf}")


if __name__ == "__main__":
    out = run_l2_experiments()
    _print_summary(out)
