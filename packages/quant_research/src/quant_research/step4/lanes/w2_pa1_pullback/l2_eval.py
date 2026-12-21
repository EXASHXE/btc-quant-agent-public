"""L2 causal execution & full falsification suite for FAM-05 / W2-PA1-TREND-PULLBACK.

Consumes reserved trials T09 and T10 strictly on discovery tier (2022-01..2024-12 eval,
2021-12 warmup) via shared quant_research.step4.lanes.common.eval_harness:
- T09: PA1_PURE_SER_RSI_RECLAIM (Pure Price-Action: 10d SER>=1.75 + EMA(5d/14d) trend
       with dynamic CASH abstention + 14h RSI pullback exhaustion & reclaim + 72h hold)
- T10: PA1_COND_LSR_SER_RSI_RECLAIM (Same pure PA pullback/reclaim causally conditioned
       on contrarian retail count_long_short_ratio 14d z-score)

Falsification battery:
- Signal delay sweep: +0, +1, +3, +12 bars (1h)
- Signal inversion probe
- 2x adverse funding stress (exact mark_klines + SOL 2/4/8h cadence)
- Circular-shift permutation p-value (per-asset & synchronized 3-asset portfolio, n=200)
- Block permutation p-value (block_size=168h=1wk, per-asset & synchronized 3-asset, n=200)
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import numpy as np
import pandas as pd
from quant_research.step4.compute_gate import pinned_thread_env, tier1_light_slot
from quant_research.step4.lanes.common.eval_harness import (
    DEFAULT_COST_BP_PER_SIDE,
    MAX_HOLD_MS,
    FundingLedger,
    compute_trade_metrics,
    run_delay_sweep,
    run_inversion_probe,
    run_permutation_pvalue,
    simulate_l2_trades,
)
from quant_research.step4.lanes.w2_pa1_pullback import EVAL_START_MS, SYMBOLS
from quant_research.step4.lanes.w2_pa1_pullback.data_panel import (
    EVIDENCE_DIR,
    load_symbol_panel,
)
from quant_research.step4.lanes.w2_pa1_pullback.l1_deep_probe import (
    _add_scale_invariant_features,
)

HOLD_BARS_1H: int = 72
PERM_N: int = 200
PERM_BLOCK_SIZE_1H: int = 168  # 1-week blocks preserve trend & vol autocorrelation


def signal_t09_pure_pa(df: pd.DataFrame) -> np.ndarray:
    """T09: Pure Price-Action Structural Trend Pullback & Reclaim (1h)."""
    up = (df["ser_10d"] >= 1.75) & (df["ema_5d"] > df["ema_14d"])
    dn = (df["ser_10d"] <= -1.75) & (df["ema_5d"] < df["ema_14d"])
    l_pb = (
        (df["rsi_14_min_12h"] <= 42.0)
        & (df["rsi_14"] > df["rsi_14"].shift(1))
        & (df["close"] > df["open"])
    )
    s_pb = (
        (df["rsi_14_max_12h"] >= 58.0)
        & (df["rsi_14"] < df["rsi_14"].shift(1))
        & (df["close"] < df["open"])
    )
    sig = np.zeros(len(df), dtype="int8")
    sig[(up & l_pb).fillna(False).to_numpy()] = 1
    sig[(dn & s_pb).fillna(False).to_numpy()] = -1
    return sig


def signal_t10_lsr_cond_pa(df: pd.DataFrame) -> np.ndarray:
    """T10: Causally LSR-Conditioned Structural Trend Pullback & Reclaim (1h)."""
    base = signal_t09_pure_pa(df)
    c_l = (df["lsr_z_14d"] <= 0.0).fillna(False).to_numpy()
    c_s = (df["lsr_z_14d"] >= 0.0).fillna(False).to_numpy()
    sig = np.zeros(len(df), dtype="int8")
    sig[(base == 1) & c_l] = 1
    sig[(base == -1) & c_s] = -1
    return sig


def _build_eval_frames(
    panel: pd.DataFrame, sig_arr: np.ndarray
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Slice bar and signal DataFrames strictly to eval window (2022-01..2024-12).

    Note: Indicators and unit_risk_pct were computed causally with 2021-12 warmup before slicing.
    """
    eval_df = panel.loc[panel["open_ms"] >= EVAL_START_MS].reset_index(drop=True)
    eval_sig = sig_arr[panel["open_ms"].to_numpy(dtype="int64") >= EVAL_START_MS]

    bars_df = eval_df[["open_ms", "close_ms", "open", "close", "unit_risk_pct"]].copy()
    signals_df = pd.DataFrame(
        {
            "decision_ms": eval_df["decision_ms"].astype("int64"),
            "signal": eval_sig.astype("int64"),
        }
    )
    return bars_df, signals_df


def _portfolio_metrics_from_trades(
    trades_by_sym: dict[str, pd.DataFrame],
    total_span_ms: int,
) -> dict[str, Any]:
    """Aggregate trades across BTC/ETH/SOL into combined & equal-weight (1/3) portfolio metrics."""
    non_empty = []
    for sym, tdf in trades_by_sym.items():
        if not tdf.empty:
            non_empty.append(tdf.assign(symbol=sym))
    if not non_empty:
        return compute_trade_metrics(pd.DataFrame(), total_span_ms=total_span_ms)

    comb = pd.concat(non_empty, ignore_index=True)
    # 1) Combined 1x-per-sleeve (sum of 3 single-asset sleeves)
    raw_metrics = compute_trade_metrics(comb, total_span_ms=total_span_ms, leg_weight_total=1.0)
    # 2) Equal-weight 1/3 notional portfolio (total gross notional <= 1.0x across 3 assets)
    ew = comb.copy()
    for col in ("net_pct", "gross_pct", "gross_price_pct", "funding_pct", "cost_pct"):
        ew[col] = ew[col] / float(len(SYMBOLS))
    # Note: unit-risk 1R per trade stays invariant (each trade risks 1/3 R if scaled, so R/DD is identical!)
    ew_metrics = compute_trade_metrics(ew, total_span_ms=total_span_ms, leg_weight_total=1.0)
    ew_metrics["breakeven_bp_per_side"] = raw_metrics["breakeven_bp_per_side"]
    ew_metrics["time_in_mkt_pct"] = float(
        np.mean(
            [
                compute_trade_metrics(tdf, total_span_ms=total_span_ms)["time_in_mkt_pct"]
                for tdf in trades_by_sym.values()
            ]
        )
    )
    raw_metrics["time_in_mkt_pct"] = ew_metrics["time_in_mkt_pct"]
    return {
        "combined_1x_per_sleeve": raw_metrics,
        "equal_weight_1x_portfolio": ew_metrics,
    }


def _synchronized_portfolio_permutation(
    bars_by_sym: dict[str, pd.DataFrame],
    sigs_by_sym: dict[str, pd.DataFrame],
    ledgers_by_sym: dict[str, FundingLedger],
    *,
    mode: str,
    n_perm: int,
    block_size: int,
    seed: int,
    sim_kwargs: dict[str, Any],
) -> dict[str, Any]:
    """Synchronized 3-asset permutation preserving cross-asset BTC/ETH/SOL correlation."""
    base_net_pct = 0.0
    base_net_r = 0.0
    for sym in SYMBOLS:
        res = simulate_l2_trades(
            bars_by_sym[sym],
            sigs_by_sym[sym],
            funding_ledger=ledgers_by_sym[sym],
            **sim_kwargs,
        )
        base_net_pct += float(res.metrics["net_pct"]) / len(SYMBOLS)
        base_net_r += float(res.metrics["net_R"])

    # All 3 symbols share identical 26,304-row 1h eval grid
    n = min(len(sigs_by_sym[s]) for s in SYMBOLS)
    blk = max(1, min(int(block_size), n // 2))
    rng = np.random.default_rng(seed)
    null_pct = np.empty(n_perm, dtype="float64")
    null_r = np.empty(n_perm, dtype="float64")

    dec_by_sym = {s: sigs_by_sym[s]["decision_ms"].to_numpy()[:n] for s in SYMBOLS}
    sig_by_sym = {s: sigs_by_sym[s]["signal"].to_numpy()[:n] for s in SYMBOLS}

    if mode == "circular":
        lo_shift = blk
        hi_shift = max(lo_shift + 1, n - blk)
        for i in range(n_perm):
            shift = int(rng.integers(lo_shift, hi_shift))
            p_pct = 0.0
            p_r = 0.0
            for sym in SYMBOLS:
                perm_df = pd.DataFrame(
                    {
                        "decision_ms": dec_by_sym[sym],
                        "signal": np.roll(sig_by_sym[sym], shift),
                    }
                )
                r = simulate_l2_trades(
                    bars_by_sym[sym],
                    perm_df,
                    funding_ledger=ledgers_by_sym[sym],
                    **sim_kwargs,
                )
                p_pct += float(r.metrics["net_pct"]) / len(SYMBOLS)
                p_r += float(r.metrics["net_R"])
            null_pct[i] = p_pct
            null_r[i] = p_r
    elif mode == "block":
        block_ranges = [(j, min(j + blk, n)) for j in range(0, n, blk)]
        m = len(block_ranges)
        for i in range(n_perm):
            order = rng.permutation(m)
            p_pct = 0.0
            p_r = 0.0
            for sym in SYMBOLS:
                sv = sig_by_sym[sym]
                perm_sig = np.concatenate([sv[block_ranges[j][0] : block_ranges[j][1]] for j in order])
                perm_df = pd.DataFrame({"decision_ms": dec_by_sym[sym], "signal": perm_sig})
                r = simulate_l2_trades(
                    bars_by_sym[sym],
                    perm_df,
                    funding_ledger=ledgers_by_sym[sym],
                    **sim_kwargs,
                )
                p_pct += float(r.metrics["net_pct"]) / len(SYMBOLS)
                p_r += float(r.metrics["net_R"])
            null_pct[i] = p_pct
            null_r[i] = p_r
    else:
        raise ValueError(f"Unknown mode: {mode}")

    def _summarize(obs: float, arr: np.ndarray) -> dict[str, float]:
        mu = float(np.mean(arr))
        sd = float(np.std(arr, ddof=1)) if n_perm > 1 else 0.0
        return {
            "observed": obs,
            "p_value": float((1 + int(np.sum(arr >= obs))) / (1 + n_perm)),
            "z_score": float((obs - mu) / sd) if sd > 0.0 else 0.0,
            "null_mean": mu,
            "null_std": sd,
            "null_p95": float(np.quantile(arr, 0.95)),
        }

    return {
        "mode": mode,
        "n_perm": int(n_perm),
        "block_size": int(blk),
        "equal_weight_net_pct": _summarize(base_net_pct, null_pct),
        "combined_net_R": _summarize(base_net_r, null_r),
    }


def run_trial(
    trial_id: str,
    trial_name: str,
    sig_fn: Callable[[pd.DataFrame], np.ndarray],
    panels_by_sym: dict[str, pd.DataFrame],
    ledgers_by_sym: dict[str, FundingLedger],
) -> dict[str, Any]:
    """Run one complete L2 trial + full falsification battery across BTC/ETH/SOL."""
    sim_kwargs: dict[str, Any] = {
        "cost_bp_per_side": DEFAULT_COST_BP_PER_SIDE,
        "max_hold_ms": MAX_HOLD_MS,
        "vol_col": "unit_risk_pct",
        "exit_on_flat": False,
        "exit_on_flip": True,
        "hold_bars": HOLD_BARS_1H,
    }

    bars_by_sym: dict[str, pd.DataFrame] = {}
    sigs_by_sym: dict[str, pd.DataFrame] = {}
    trades_by_sym: dict[str, pd.DataFrame] = {}
    per_asset_base: dict[str, Any] = {}
    per_asset_falsification: dict[str, Any] = {}

    total_span_ms = 0
    for sym in SYMBOLS:
        sig_arr = sig_fn(panels_by_sym[sym])
        bars_df, signals_df = _build_eval_frames(panels_by_sym[sym], sig_arr)
        bars_by_sym[sym] = bars_df
        sigs_by_sym[sym] = signals_df
        total_span_ms = max(
            total_span_ms,
            int(bars_df["close_ms"].iloc[-1] - bars_df["open_ms"].iloc[0]),
        )

        # Base L2 simulation
        base_res = simulate_l2_trades(
            bars_df, signals_df, funding_ledger=ledgers_by_sym[sym], **sim_kwargs
        )
        trades_by_sym[sym] = base_res.trades
        per_asset_base[sym] = base_res.metrics

        # Falsification per asset
        delay_res = run_delay_sweep(
            bars_df,
            signals_df,
            delays=(0, 1, 3, 12),
            funding_ledger=ledgers_by_sym[sym],
            **sim_kwargs,
        )
        inv_res = run_inversion_probe(
            bars_df, signals_df, funding_ledger=ledgers_by_sym[sym], **sim_kwargs
        )
        fund2x_res = simulate_l2_trades(
            bars_df,
            signals_df,
            funding_ledger=ledgers_by_sym[sym],
            adverse_funding_mult=2.0,
            **sim_kwargs,
        ).metrics
        perm_circ = run_permutation_pvalue(
            bars_df,
            signals_df,
            n_perm=PERM_N,
            block_size=PERM_BLOCK_SIZE_1H,
            mode="circular",
            seed=42,
            funding_ledger=ledgers_by_sym[sym],
            metric_key="net_R",
            **sim_kwargs,
        )
        perm_blk = run_permutation_pvalue(
            bars_df,
            signals_df,
            n_perm=PERM_N,
            block_size=PERM_BLOCK_SIZE_1H,
            mode="block",
            seed=1042,
            funding_ledger=ledgers_by_sym[sym],
            metric_key="net_R",
            **sim_kwargs,
        )

        per_asset_falsification[sym] = {
            "delay_sweep": {str(k): v for k, v in delay_res.items()},
            "inversion": inv_res,
            "adverse_funding_2x": fund2x_res,
            "perm_circular_net_R": perm_circ,
            "perm_block_net_R": perm_blk,
        }

    # Portfolio aggregates for base & falsification
    portfolio_base = _portfolio_metrics_from_trades(trades_by_sym, total_span_ms)

    portfolio_delays: dict[str, Any] = {}
    for d in (0, 1, 3, 12):
        d_trades = {
            sym: simulate_l2_trades(
                bars_by_sym[sym],
                sigs_by_sym[sym],
                funding_ledger=ledgers_by_sym[sym],
                delay_bars=d,
                **sim_kwargs,
            ).trades
            for sym in SYMBOLS
        }
        portfolio_delays[str(d)] = _portfolio_metrics_from_trades(d_trades, total_span_ms)

    inv_trades = {
        sym: simulate_l2_trades(
            bars_by_sym[sym],
            sigs_by_sym[sym],
            funding_ledger=ledgers_by_sym[sym],
            invert_signals=True,
            **sim_kwargs,
        ).trades
        for sym in SYMBOLS
    }
    portfolio_inv = _portfolio_metrics_from_trades(inv_trades, total_span_ms)

    f2x_trades = {
        sym: simulate_l2_trades(
            bars_by_sym[sym],
            sigs_by_sym[sym],
            funding_ledger=ledgers_by_sym[sym],
            adverse_funding_mult=2.0,
            **sim_kwargs,
        ).trades
        for sym in SYMBOLS
    }
    portfolio_fund2x = _portfolio_metrics_from_trades(f2x_trades, total_span_ms)

    port_perm_circ = _synchronized_portfolio_permutation(
        bars_by_sym,
        sigs_by_sym,
        ledgers_by_sym,
        mode="circular",
        n_perm=PERM_N,
        block_size=PERM_BLOCK_SIZE_1H,
        seed=777,
        sim_kwargs=sim_kwargs,
    )
    port_perm_blk = _synchronized_portfolio_permutation(
        bars_by_sym,
        sigs_by_sym,
        ledgers_by_sym,
        mode="block",
        n_perm=PERM_N,
        block_size=PERM_BLOCK_SIZE_1H,
        seed=1777,
        sim_kwargs=sim_kwargs,
    )

    # Save trade log parquet for auditability
    all_trades = pd.concat(
        [tdf.assign(symbol=sym) for sym, tdf in trades_by_sym.items() if not tdf.empty],
        ignore_index=True,
    )
    all_trades.to_parquet(EVIDENCE_DIR / f"{trial_id.lower()}_trades.parquet", index=False)

    return {
        "trial_id": trial_id,
        "trial_name": trial_name,
        "bar_hours": 1,
        "hold_bars": HOLD_BARS_1H,
        "cost_bp_per_side": DEFAULT_COST_BP_PER_SIDE,
        "portfolio_base": portfolio_base,
        "per_asset_base": per_asset_base,
        "portfolio_falsification": {
            "delay_sweep": portfolio_delays,
            "inversion": portfolio_inv,
            "adverse_funding_2x": portfolio_fund2x,
            "perm_circular_sync": port_perm_circ,
            "perm_block_sync": port_perm_blk,
        },
        "per_asset_falsification": per_asset_falsification,
    }


def run_all_l2_trials() -> dict[str, Any]:
    with tier1_light_slot(requested_workers=2, timeout_s=360.0), pinned_thread_env(1):
        panels_by_sym: dict[str, pd.DataFrame] = {}
        ledgers_by_sym: dict[str, FundingLedger] = {}
        for sym in SYMBOLS:
            raw_p, fund_df, _audit = load_symbol_panel(sym, 1, use_cache=True)
            panels_by_sym[sym] = _add_scale_invariant_features(raw_p, 1)
            ledgers_by_sym[sym] = FundingLedger(fund_df)

        t09 = run_trial(
            "T09",
            "PA1_PURE_SER_RSI_RECLAIM",
            signal_t09_pure_pa,
            panels_by_sym,
            ledgers_by_sym,
        )
        t10 = run_trial(
            "T10",
            "PA1_COND_LSR_SER_RSI_RECLAIM",
            signal_t10_lsr_cond_pa,
            panels_by_sym,
            ledgers_by_sym,
        )

    out = {"trials": {"T09": t09, "T10": t10}}
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    (EVIDENCE_DIR / "l2_results.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    return out


def _print_summary(out: dict[str, Any]) -> None:
    for tid, tr in out["trials"].items():
        ew = tr["portfolio_base"]["equal_weight_1x_portfolio"]
        cb = tr["portfolio_base"]["combined_1x_per_sleeve"]
        pf = tr["portfolio_falsification"]
        print(f"\n================ {tid}: {tr['trial_name']} ================")
        print(
            f"PORTFOLIO EW(1/3) | Trades={ew['trades']} | Net%={ew['net_pct']*100:+.2f}% "
            f"(Comb 1x={cb['net_pct']*100:+.2f}%) | NetR={cb['net_R']:+.2f}R | "
            f"R/DD={cb['R_over_DD']:.2f} | MaxDD%={ew['max_dd_pct']*100:.2f}% | "
            f"MaxDDR={cb['max_dd_R']:.2f}R | WR={ew['win_rate']*100:.1f}% | "
            f"Payoff={ew['payoff_ratio']:.2f} | BE={ew['breakeven_bp_per_side']:.1f}bp/s | "
            f"HoldMed={ew['median_hold_h']:.1f}h (Max={ew['max_hold_h']:.1f}h) | "
            f"TIM={ew['time_in_mkt_pct']*100:.1f}%"
        )
        print(
            f"  LBTO: {ew['LBTO']['net_pct']*100:+.2f}% / {cb['LBTO']['net_R']:+.2f}R | "
            f"LBWO: {ew['LBWO']['net_pct']*100:+.2f}% / {cb['LBWO']['net_R']:+.2f}R"
        )
        by = ew["by_year"]
        by_r = cb["by_year"]
        print(
            f"  Years (EW% / R): "
            f"2022={by['2022']['net_pct']*100:+.2f}% ({by_r['2022']['net_R']:+.2f}R, n={by['2022']['trades']}) | "
            f"2023={by['2023']['net_pct']*100:+.2f}% ({by_r['2023']['net_R']:+.2f}R, n={by['2023']['trades']}) | "
            f"2024={by['2024']['net_pct']*100:+.2f}% ({by_r['2024']['net_R']:+.2f}R, n={by['2024']['trades']})"
        )
        ls = ew["long_vs_short"]
        ls_r = cb["long_vs_short"]
        print(
            f"  L vs S (EW% / R): "
            f"Long={ls['long']['net_pct']*100:+.2f}% ({ls_r['long']['net_R']:+.2f}R, n={ls['long']['trades']}, WR={ls['long']['win_rate']*100:.1f}%) | "
            f"Short={ls['short']['net_pct']*100:+.2f}% ({ls_r['short']['net_R']:+.2f}R, n={ls['short']['trades']}, WR={ls['short']['win_rate']*100:.1f}%)"
        )
        for sym in SYMBOLS:
            m = tr["per_asset_base"][sym]
            pc = tr["per_asset_falsification"][sym]["perm_circular_net_R"]["p_value"]
            pb = tr["per_asset_falsification"][sym]["perm_block_net_R"]["p_value"]
            print(
                f"  Asset {sym:<7}: N={m['trades']:>3} | Net%={m['net_pct']*100:+6.2f}% | "
                f"NetR={m['net_R']:+6.2f}R | R/DD={m['R_over_DD'] or 0:.2f} | "
                f"BE={m['breakeven_bp_per_side'] or 0:5.1f}bp/s | WR={m['win_rate']*100:4.1f}% | "
                f"p_circ={pc:.3f} | p_blk={pb:.3f}"
            )
        ds = pf["delay_sweep"]
        print(
            "  Falsification (Portfolio): "
            f"Delay +0={ds['0']['combined_1x_per_sleeve']['net_R']:+.2f}R, "
            f"+1={ds['1']['combined_1x_per_sleeve']['net_R']:+.2f}R, "
            f"+3={ds['3']['combined_1x_per_sleeve']['net_R']:+.2f}R, "
            f"+12={ds['12']['combined_1x_per_sleeve']['net_R']:+.2f}R | "
            f"Inv={pf['inversion']['combined_1x_per_sleeve']['net_R']:+.2f}R | "
            f"2xFund={pf['adverse_funding_2x']['combined_1x_per_sleeve']['net_R']:+.2f}R | "
            f"p_circ_sync={pf['perm_circular_sync']['combined_net_R']['p_value']:.4f} "
            f"(z={pf['perm_circular_sync']['combined_net_R']['z_score']:+.2f}) | "
            f"p_blk_sync={pf['perm_block_sync']['combined_net_R']['p_value']:.4f} "
            f"(z={pf['perm_block_sync']['combined_net_R']['z_score']:+.2f})"
        )


if __name__ == "__main__":
    res = run_all_l2_trials()
    _print_summary(res)
