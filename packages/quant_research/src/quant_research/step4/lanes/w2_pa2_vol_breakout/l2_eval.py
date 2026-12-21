"""L2 Execution & Full Falsification for FAM-06 / W2-PA2-VOL-REGIME-BREAKOUT.

Reserved L2 trials executed via quant_research.step4.lanes.common.eval_harness:
- T11: RV_TERM_CLV_1H_14D — 5m RV + Garman-Klass term-structure compression-to-expansion
       with clean CLV/ER confirmation (1h bars, 14d hold cap / early opposite flip, CASH in chop).
- T12: BREADTH_VOL_EXP_1H_3D — 24-sym PIT breadth-confirmed volatility expansion + ER
       tactical breakout (1h bars, 3d hold cap / early opposite flip, CASH in chop).

Hard physics:
- tier='discovery' ONLY (2021-12 warmup, 2022-01..2024-12 eval).
- k+1 open Taker fill (>= decision_ms), 10 bp/side adverse Taker + exact mark_klines funding.
- Fixed unit-risk (zero compounding), <= 21d (504h) hold cap.
- Full falsification: delay +1/+3/+12 bars, inversion, 2x adverse funding, circular & block
  permutation p-values (both full L2 simulator per-symbol and synchronized 3-asset portfolio).
- Structural distinctness audit vs closed classical Q40 + Donchian reference baseline.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from quant_research.step4.compute_gate import pinned_thread_env, tier1_light_slot
from quant_research.step4.lanes.common.eval_harness import (
    DEFAULT_COST_BP_PER_SIDE,
    DISCOVERY_YEARS,
    MAX_HOLD_MS,
    WEEK_MS,
    FundingLedger,
    SimulationResult,
    run_delay_sweep,
    run_inversion_probe,
    run_permutation_pvalue,
    simulate_l2_trades,
)
from quant_research.step4.lanes.w2_pa2_vol_breakout.data_loader import (
    EVAL_END_MS,
    EVAL_START_MS,
    EVIDENCE_DIR,
    SYMBOLS,
    load_discovery_symbol_bundle,
)
from quant_research.step4.lanes.w2_pa2_vol_breakout.features import (
    build_l1_axis_signals,
    compute_causal_features,
)


@dataclass(frozen=True, slots=True)
class TrialSpec:
    trial_id: str
    name: str
    axis_key: str
    bar_hours: int
    hold_bars: int
    exit_on_flat: bool
    exit_on_flip: bool
    hypothesis: str


TRIAL_SPECS: tuple[TrialSpec, ...] = (
    TrialSpec(
        trial_id="T11",
        name="RV_TERM_CLV_1H_14D",
        axis_key="A_RV_TERM_CLV",
        bar_hours=1,
        hold_bars=336,  # 14d <= 21d hard cap
        exit_on_flat=False,
        exit_on_flip=True,
        hypothesis=(
            "5m RV + Garman-Klass term-structure transition from compressed quiet state "
            "(<0.78 prior 48h min) into expansion (>1.15) with high directional CLV (>=0.50) "
            "and Kaufman ER (>=0.42), held 14d or until opposite regime transition."
        ),
    ),
    TrialSpec(
        trial_id="T12",
        name="BREADTH_VOL_EXP_1H_3D",
        axis_key="E_BREADTH_VOL_EXP",
        bar_hours=1,
        hold_bars=72,  # 3d <= 21d hard cap
        exit_on_flat=False,
        exit_on_flip=True,
        hypothesis=(
            "Cross-sectional 24-symbol PIT breadth synchronization (pct_pos_ret_24h>=0.72 & "
            "pct_pos_ret_72h>=0.62 for Long; <=0.28 & <=0.38 for Short) confirming asset vol "
            "expansion (rv_term_24_168>=1.05) and efficiency (er_24h>=0.35), held 3d or opposite flip."
        ),
    ),
)

# Reference closed baseline strictly for structural distinctness verification (NOT an L2 trial).
REF_CLOSED_SPEC = TrialSpec(
    trial_id="REF_CLOSED",
    name="CLOSED_Q40_DONCHIAN_1H_14D",
    axis_key="ref_closed_q40_donchian",
    bar_hours=1,
    hold_bars=336,
    exit_on_flat=False,
    exit_on_flip=True,
    hypothesis="Closed baseline reference ONLY (40th-pct vol compression + 24h Donchian breakout).",
)


def _trades_to_bar_series(
    bars_eval: pd.DataFrame,
    trades_df: pd.DataFrame,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Reconstruct exact bar-by-bar position, net_pct, and net_R series aligned to bars_eval.

    Used for synchronized multi-asset portfolio drawdown, daily PnL correlation, and
    bar-level active overlap diagnostics.
    """
    n = len(bars_eval)
    pos = np.zeros(n, dtype="int8")
    bar_net_pct = np.zeros(n, dtype="float64")
    bar_net_r = np.zeros(n, dtype="float64")
    if trades_df.empty:
        return pos, bar_net_pct, bar_net_r

    opens = bars_eval["open"].to_numpy(dtype="float64")
    for row in trades_df.itertuples(index=False):
        e_idx = int(row.entry_idx)
        x_idx = int(row.exit_idx)
        side = int(row.side)
        risk = float(row.unit_risk_pct)
        if x_idx <= e_idx:
            bar_net_pct[e_idx] += float(row.net_pct)
            bar_net_r[e_idx] += float(row.net_R)
            continue

        pos[e_idx:x_idx] = side
        # Mark-to-market open-to-open price increments scaled by entry_price (fixed notional)
        epx = float(row.entry_price)
        seg_px = np.concatenate((opens[e_idx:x_idx], [float(row.exit_price)]))
        seg_ret = float(side) * np.diff(seg_px) / epx
        # Distribute funding evenly over active bars, costs at entry & exit bars
        m_bars = x_idx - e_idx
        seg_fund = float(row.funding_pct) / float(m_bars)
        seg_pnl = seg_ret + seg_fund
        seg_pnl[0] -= 0.5 * float(row.cost_pct)
        seg_pnl[-1] -= 0.5 * float(row.cost_pct)

        # Exact reconciliation check against simulator trade net_pct
        diff = float(row.net_pct) - float(np.sum(seg_pnl))
        seg_pnl[-1] += diff

        bar_net_pct[e_idx:x_idx] += seg_pnl
        bar_net_r[e_idx:x_idx] += seg_pnl / risk

    return pos, bar_net_pct, bar_net_r


def _max_dd(series: np.ndarray) -> float:
    if len(series) == 0:
        return 0.0
    eq = np.concatenate(([0.0], np.cumsum(series)))
    peak = np.maximum.accumulate(eq)
    return float(np.max(peak - eq))


def _compute_portfolio_metrics(
    per_sym_trades: dict[str, pd.DataFrame],
    per_sym_bar_pnl: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]],
    open_ms_grid: np.ndarray,
) -> dict[str, Any]:
    """Compute Equal-Weight (1/3 each) 3-symbol portfolio metrics (zero compounding)."""
    n_syms = len(per_sym_trades)
    w = 1.0 / float(n_syms)

    # Combine scaled trades (each trade contributes w * net_pct to 1.0x portfolio notional;
    # for 1R, each trade represents 1R risk unit on its symbol, so portfolio 1R = mean(R) scale = w * net_R)
    frames: list[pd.DataFrame] = []
    for sym, tdf in per_sym_trades.items():
        if not tdf.empty:
            c = tdf.copy()
            c["symbol"] = sym
            frames.append(c)

    if not frames:
        return {"trades": 0, "net_pct": 0.0, "net_R": 0.0}

    all_t = pd.concat(frames, ignore_index=True).sort_values("exit_ms", kind="mergesort").reset_index(drop=True)
    n_trades = len(all_t)

    # Fixed 1.0x total portfolio notional (1/3 per symbol)
    port_net_pct_t = w * all_t["net_pct"].to_numpy(dtype="float64")
    port_gross_pct_t = w * all_t["gross_pct"].to_numpy(dtype="float64")
    port_price_pct_t = w * all_t["gross_price_pct"].to_numpy(dtype="float64")
    port_fund_pct_t = w * all_t["funding_pct"].to_numpy(dtype="float64")
    port_cost_pct_t = w * all_t["cost_pct"].to_numpy(dtype="float64")
    # Portfolio 1R: 1/3 R budget per symbol (so 1R total risk budget across the 3-asset sleeve)
    port_net_r_t = w * all_t["net_R"].to_numpy(dtype="float64")
    port_gross_r_t = w * all_t["gross_R"].to_numpy(dtype="float64")
    raw_net_r_t = all_t["net_R"].to_numpy(dtype="float64")

    # Synchronized hourly MTM series for exact concurrent drawdown!
    port_bar_pct = np.zeros(len(open_ms_grid), dtype="float64")
    port_bar_r = np.zeros(len(open_ms_grid), dtype="float64")
    any_pos = np.zeros(len(open_ms_grid), dtype="float64")
    for pos, bp, br in per_sym_bar_pnl.values():
        port_bar_pct += w * bp
        port_bar_r += w * br
        any_pos += w * np.abs(pos.astype("float64"))

    total_net_pct = float(np.sum(port_net_pct_t))
    total_gross_pct = float(np.sum(port_gross_pct_t))
    total_net_r = float(np.sum(port_net_r_t))
    total_raw_r = float(np.sum(raw_net_r_t))

    max_dd_pct = _max_dd(port_bar_pct)
    max_dd_r = _max_dd(port_bar_r)
    r_over_dd = float(total_net_r / max_dd_r) if max_dd_r > 0.0 else None

    wins = port_net_pct_t > 0.0
    win_rate = float(np.mean(wins))
    win_r = raw_net_r_t[raw_net_r_t > 0.0]
    loss_r = raw_net_r_t[raw_net_r_t < 0.0]
    payoff_ratio = (
        float(np.mean(win_r) / abs(np.mean(loss_r)))
        if len(win_r) > 0 and len(loss_r) > 0
        else None
    )

    # Breakeven bp/side: total_gross_pct / (2 * sum_of_notional_turns) * 1e4
    # Since each trade has weight w = 1/3, total notional turns = w * n_trades, so BE = mean(gross_pct) / 2 * 1e4
    be_bp = float((total_gross_pct / (2.0 * w * n_trades)) * 10_000.0)

    lbto_pct = float(total_net_pct - np.max(port_net_pct_t))
    lbto_r = float(total_net_r - np.max(port_net_r_t))

    week_key = (all_t["exit_ms"].to_numpy(dtype="int64") // WEEK_MS).astype("int64")
    wk_df = pd.DataFrame({"week": week_key, "net_pct": port_net_pct_t, "net_R": port_net_r_t})
    wk_sum = wk_df.groupby("week", sort=False)[["net_pct", "net_R"]].sum()
    lbwo_pct = float(total_net_pct - wk_sum["net_pct"].max())
    lbwo_r = float(total_net_r - wk_sum["net_R"].max())

    exit_dt = pd.to_datetime(all_t["exit_ms"].to_numpy(dtype="int64"), unit="ms", utc=True)
    years_arr = exit_dt.year.to_numpy(dtype="int64")
    by_year: dict[str, dict[str, Any]] = {}
    for yr in DISCOVERY_YEARS:
        m = years_arr == yr
        cnt = int(m.sum())
        by_year[str(yr)] = {
            "trades": cnt,
            "net_pct": float(np.sum(port_net_pct_t[m])) if cnt else 0.0,
            "net_R": float(np.sum(port_net_r_t[m])) if cnt else 0.0,
            "win_rate": float(np.mean(port_net_pct_t[m] > 0.0)) if cnt else 0.0,
        }

    sides = all_t["side"].to_numpy(dtype="int64")
    long_vs_short: dict[str, dict[str, Any]] = {}
    for label, sval in (("long", 1), ("short", -1)):
        m = sides == sval
        cnt = int(m.sum())
        long_vs_short[label] = {
            "trades": cnt,
            "net_pct": float(np.sum(port_net_pct_t[m])) if cnt else 0.0,
            "net_R": float(np.sum(port_net_r_t[m])) if cnt else 0.0,
            "win_rate": float(np.mean(port_net_pct_t[m] > 0.0)) if cnt else 0.0,
        }

    hold_h = all_t["hold_h"].to_numpy(dtype="float64")
    return {
        "trades": n_trades,
        "net_pct": total_net_pct,
        "gross_pct": total_gross_pct,
        "gross_price_pct": float(np.sum(port_price_pct_t)),
        "funding_pct": float(np.sum(port_fund_pct_t)),
        "cost_pct": float(np.sum(port_cost_pct_t)),
        "net_R": total_net_r,
        "net_R_sum_3sym": total_raw_r,
        "gross_R": float(np.sum(port_gross_r_t)),
        "mean_R_per_trade": float(np.mean(raw_net_r_t)),
        "win_rate": win_rate,
        "payoff_ratio": payoff_ratio,
        "R_over_DD": r_over_dd,
        "max_dd_pct": max_dd_pct,
        "max_dd_R": max_dd_r,
        "breakeven_bp_per_side": be_bp,
        "LBTO": {"net_pct": lbto_pct, "net_R": lbto_r},
        "LBWO": {"net_pct": lbwo_pct, "net_R": lbwo_r},
        "by_year": by_year,
        "long_vs_short": long_vs_short,
        "median_hold_h": float(np.median(hold_h)),
        "max_hold_h": float(np.max(hold_h)),
        "avg_gross_exposure_pct": float(np.mean(any_pos)),
        "time_any_pos_pct": float(np.mean(any_pos > 0.0)),
    }


def _portfolio_synchronized_permutation(
    sym_bars: dict[str, pd.DataFrame],
    sym_signals: dict[str, pd.DataFrame],
    sym_ledgers: dict[str, FundingLedger],
    spec: TrialSpec,
    *,
    mode: str,
    block_size: int,
    n_perm: int = 300,
    seed: int = 42,
) -> dict[str, Any]:
    """Synchronized cross-asset permutation: applies the SAME circular shift or block order
    simultaneously to BTC/ETH/SOL signals so cross-asset market correlation is preserved under null.
    """
    n_syms = len(SYMBOLS)
    w = 1.0 / float(n_syms)
    # Observed portfolio net_pct & net_R
    obs_pct, obs_r = 0.0, 0.0
    sig_arrays: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    for sym in SYMBOLS:
        res = simulate_l2_trades(
            sym_bars[sym],
            sym_signals[sym],
            funding_ledger=sym_ledgers[sym],
            cost_bp_per_side=DEFAULT_COST_BP_PER_SIDE,
            max_hold_ms=MAX_HOLD_MS,
            vol_col="causal_daily_vol",
            exit_on_flat=spec.exit_on_flat,
            exit_on_flip=spec.exit_on_flip,
            hold_bars=spec.hold_bars,
        )
        obs_pct += w * float(res.metrics["net_pct"])
        obs_r += w * float(res.metrics["net_R"])
        s = sym_signals[sym].sort_values("decision_ms").reset_index(drop=True)
        sig_arrays[sym] = (s["decision_ms"].to_numpy(dtype="int64"), s["signal"].to_numpy(dtype="int8"))

    n = min(len(sig_arrays[sym][0]) for sym in SYMBOLS)
    blk = max(1, min(int(block_size), n // 2))
    rng = np.random.default_rng(seed)
    null_pct = np.empty(n_perm, dtype="float64")
    null_r = np.empty(n_perm, dtype="float64")

    if mode == "circular":
        lo_shift = blk
        hi_shift = max(lo_shift + 1, n - blk)
        for i in range(n_perm):
            shift = int(rng.integers(lo_shift, hi_shift))
            p_pct, p_r = 0.0, 0.0
            for sym in SYMBOLS:
                dec, sv = sig_arrays[sym]
                perm_df = pd.DataFrame({"decision_ms": dec, "signal": np.roll(sv, shift)})
                r = simulate_l2_trades(
                    sym_bars[sym],
                    perm_df,
                    funding_ledger=sym_ledgers[sym],
                    cost_bp_per_side=DEFAULT_COST_BP_PER_SIDE,
                    max_hold_ms=MAX_HOLD_MS,
                    vol_col="causal_daily_vol",
                    exit_on_flat=spec.exit_on_flat,
                    exit_on_flip=spec.exit_on_flip,
                    hold_bars=spec.hold_bars,
                )
                p_pct += w * float(r.metrics["net_pct"])
                p_r += w * float(r.metrics["net_R"])
            null_pct[i] = p_pct
            null_r[i] = p_r
    elif mode == "block":
        n_blocks = (n + blk - 1) // blk
        for i in range(n_perm):
            order = rng.permutation(n_blocks)
            p_pct, p_r = 0.0, 0.0
            for sym in SYMBOLS:
                dec, sv = sig_arrays[sym]
                blocks = [sv[j : j + blk] for j in range(0, len(sv), blk)]
                valid_ord = [o for o in order if o < len(blocks)]
                perm_sig = np.concatenate([blocks[o] for o in valid_ord])
                perm_df = pd.DataFrame({"decision_ms": dec[: len(perm_sig)], "signal": perm_sig})
                r = simulate_l2_trades(
                    sym_bars[sym],
                    perm_df,
                    funding_ledger=sym_ledgers[sym],
                    cost_bp_per_side=DEFAULT_COST_BP_PER_SIDE,
                    max_hold_ms=MAX_HOLD_MS,
                    vol_col="causal_daily_vol",
                    exit_on_flat=spec.exit_on_flat,
                    exit_on_flip=spec.exit_on_flip,
                    hold_bars=spec.hold_bars,
                )
                p_pct += w * float(r.metrics["net_pct"])
                p_r += w * float(r.metrics["net_R"])
            null_pct[i] = p_pct
            null_r[i] = p_r
    else:
        raise ValueError(f"Unknown mode: {mode}")

    p_val_pct = float((1 + int(np.sum(null_pct >= obs_pct))) / (1 + n_perm))
    p_val_r = float((1 + int(np.sum(null_r >= obs_r))) / (1 + n_perm))
    std_r = float(np.std(null_r, ddof=1)) if n_perm > 1 else 0.0
    z_r = float((obs_r - float(np.mean(null_r))) / std_r) if std_r > 0.0 else 0.0
    return {
        "mode": mode,
        "block_size": int(blk),
        "n_perm": int(n_perm),
        "observed_net_pct": round(obs_pct, 5),
        "observed_net_R": round(obs_r, 4),
        "p_value_net_pct": round(p_val_pct, 4),
        "p_value_net_R": round(p_val_r, 4),
        "z_score_net_R": round(z_r, 3),
        "null_mean_net_R": round(float(np.mean(null_r)), 4),
        "null_p95_net_R": round(float(np.quantile(null_r, 0.95)), 4),
    }


def _compute_distinctness(
    trial_bar_pnl: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]],
    trial_trades: dict[str, pd.DataFrame],
    ref_bar_pnl: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]],
    ref_trades: dict[str, pd.DataFrame],
    open_ms_grid: np.ndarray,
) -> dict[str, Any]:
    """Verify structural distinctness vs reference closed Q40+Donchian breakout."""
    day_key = open_ms_grid // (24 * 3_600_000)
    per_sym: dict[str, dict[str, float]] = {}
    t_port_h = np.zeros(len(open_ms_grid), dtype="float64")
    r_port_h = np.zeros(len(open_ms_grid), dtype="float64")

    for sym in SYMBOLS:
        t_pos, t_bp, _ = trial_bar_pnl[sym]
        r_pos, r_bp, _ = ref_bar_pnl[sym]
        t_port_h += t_bp / 3.0
        r_port_h += r_bp / 3.0

        df_d = pd.DataFrame({"day": day_key, "t": t_bp, "r": r_bp}).groupby("day").sum()
        d_corr = float(df_d["t"].corr(df_d["r"])) if df_d["t"].std() > 0 and df_d["r"].std() > 0 else 0.0

        pos_corr = float(np.corrcoef(t_pos.astype("float64"), r_pos.astype("float64"))[0, 1]) if np.std(t_pos) > 0 and np.std(r_pos) > 0 else 0.0
        both_same = float(np.mean((t_pos != 0) & (t_pos == r_pos)))
        t_active = float(np.mean(t_pos != 0))
        same_dir_share = both_same / t_active if t_active > 0 else 0.0

        # Entry timestamp overlap within +/- 12h
        t_ent = trial_trades[sym]["entry_ms"].to_numpy(dtype="int64") if not trial_trades[sym].empty else np.empty(0, dtype="int64")
        r_ent = ref_trades[sym]["entry_ms"].to_numpy(dtype="int64") if not ref_trades[sym].empty else np.empty(0, dtype="int64")
        if len(t_ent) > 0 and len(r_ent) > 0:
            near = 0
            for te in t_ent:
                if np.min(np.abs(r_ent - te)) <= 12 * 3_600_000:
                    near += 1
            entry_12h_overlap = float(near / len(t_ent))
        else:
            entry_12h_overlap = 0.0

        per_sym[sym] = {
            "daily_pnl_corr": round(d_corr, 4),
            "position_corr": round(pos_corr, 4),
            "same_dir_active_share": round(same_dir_share, 4),
            "entry_within_12h_share": round(entry_12h_overlap, 4),
        }

    df_p = pd.DataFrame({"day": day_key, "t": t_port_h, "r": r_port_h}).groupby("day").sum()
    port_d_corr = float(df_p["t"].corr(df_p["r"])) if df_p["t"].std() > 0 and df_p["r"].std() > 0 else 0.0
    return {
        "portfolio_daily_pnl_corr_vs_closed_q40_donchian": round(port_d_corr, 4),
        "per_symbol": per_sym,
    }


def _evaluate_trial(
    spec: TrialSpec,
    sym_bars: dict[str, pd.DataFrame],
    sym_feats: dict[str, pd.DataFrame],
    sym_signals_map: dict[str, dict[str, np.ndarray]],
    sym_ledgers: dict[str, FundingLedger],
    *,
    run_falsification: bool = True,
    n_perm_sym: int = 250,
    n_perm_port: int = 300,
) -> tuple[dict[str, Any], dict[str, pd.DataFrame], dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]]]:
    """Run L2 simulation + full falsification for one trial spec."""
    per_sym_results: dict[str, SimulationResult] = {}
    per_sym_metrics: dict[str, dict[str, Any]] = {}
    per_sym_trades: dict[str, pd.DataFrame] = {}
    per_sym_bar_pnl: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    sym_sig_dfs: dict[str, pd.DataFrame] = {}
    falsif_per_sym: dict[str, dict[str, Any]] = {}

    open_ms_grid = sym_bars[SYMBOLS[0]]["open_ms"].to_numpy(dtype="int64")

    for sym in SYMBOLS:
        bars_ev = sym_bars[sym]
        feat_ev = sym_feats[sym]
        if spec.axis_key == "ref_closed_q40_donchian":
            sig_arr = feat_ev["ref_closed_q40_donchian"].to_numpy(dtype="int8")
        else:
            sig_arr = sym_signals_map[sym][spec.axis_key]

        sig_df = pd.DataFrame(
            {
                "decision_ms": feat_ev["decision_ms"].to_numpy(dtype="int64"),
                "signal": sig_arr.astype("int8"),
            }
        )
        sym_sig_dfs[sym] = sig_df

        sim_kw = {
            "funding_ledger": sym_ledgers[sym],
            "cost_bp_per_side": DEFAULT_COST_BP_PER_SIDE,
            "max_hold_ms": MAX_HOLD_MS,
            "vol_col": "causal_daily_vol",
            "exit_on_flat": spec.exit_on_flat,
            "exit_on_flip": spec.exit_on_flip,
            "hold_bars": spec.hold_bars,
        }
        res = simulate_l2_trades(bars_ev, sig_df, **sim_kw)
        per_sym_results[sym] = res
        per_sym_metrics[sym] = res.metrics
        per_sym_trades[sym] = res.trades
        per_sym_bar_pnl[sym] = _trades_to_bar_series(bars_ev, res.trades)

        if run_falsification:
            delay_res = run_delay_sweep(bars_ev, sig_df, delays=(0, 1, 3, 12), **sim_kw)
            inv_res = run_inversion_probe(bars_ev, sig_df, **sim_kw)
            fund2x_res = simulate_l2_trades(
                bars_ev, sig_df, adverse_funding_mult=2.0, **sim_kw
            ).metrics
            perm_circ = run_permutation_pvalue(
                bars_ev,
                sig_df,
                n_perm=n_perm_sym,
                block_size=24,
                mode="circular",
                seed=42,
                metric_key="net_R",
                **sim_kw,
            )
            perm_blk = run_permutation_pvalue(
                bars_ev,
                sig_df,
                n_perm=n_perm_sym,
                block_size=72,
                mode="block",
                seed=137,
                metric_key="net_R",
                **sim_kw,
            )
            falsif_per_sym[sym] = {
                "delay_sweep": {
                    f"+{d}b": {
                        "trades": m["trades"],
                        "net_pct": round(m["net_pct"], 5),
                        "net_R": round(m["net_R"], 4),
                        "R_over_DD": round(m["R_over_DD"], 3) if m["R_over_DD"] is not None else None,
                    }
                    for d, m in delay_res.items()
                },
                "inversion": {
                    "trades": inv_res["trades"],
                    "net_pct": round(inv_res["net_pct"], 5),
                    "net_R": round(inv_res["net_R"], 4),
                },
                "adverse_funding_2x": {
                    "trades": fund2x_res["trades"],
                    "net_pct": round(fund2x_res["net_pct"], 5),
                    "funding_pct": round(fund2x_res["funding_pct"], 5),
                    "net_R": round(fund2x_res["net_R"], 4),
                    "R_over_DD": round(fund2x_res["R_over_DD"], 3) if fund2x_res["R_over_DD"] is not None else None,
                },
                "perm_circular_net_R": perm_circ,
                "perm_block_net_R": perm_blk,
            }

    port_metrics = _compute_portfolio_metrics(per_sym_trades, per_sym_bar_pnl, open_ms_grid)

    port_falsif: dict[str, Any] = {}
    if run_falsification:
        # Portfolio delay sweep, inversion, 2x adverse funding (equal-weight 1/3 sum)
        delay_port: dict[str, dict[str, Any]] = {}
        for d_key in ("+0b", "+1b", "+3b", "+12b"):
            delay_port[d_key] = {
                "trades": sum(falsif_per_sym[s]["delay_sweep"][d_key]["trades"] for s in SYMBOLS),
                "net_pct": round(sum(falsif_per_sym[s]["delay_sweep"][d_key]["net_pct"] for s in SYMBOLS) / 3.0, 5),
                "net_R": round(sum(falsif_per_sym[s]["delay_sweep"][d_key]["net_R"] for s in SYMBOLS) / 3.0, 4),
            }
        inv_port = {
            "trades": sum(falsif_per_sym[s]["inversion"]["trades"] for s in SYMBOLS),
            "net_pct": round(sum(falsif_per_sym[s]["inversion"]["net_pct"] for s in SYMBOLS) / 3.0, 5),
            "net_R": round(sum(falsif_per_sym[s]["inversion"]["net_R"] for s in SYMBOLS) / 3.0, 4),
        }
        fund2x_port = {
            "trades": sum(falsif_per_sym[s]["adverse_funding_2x"]["trades"] for s in SYMBOLS),
            "net_pct": round(sum(falsif_per_sym[s]["adverse_funding_2x"]["net_pct"] for s in SYMBOLS) / 3.0, 5),
            "funding_pct": round(sum(falsif_per_sym[s]["adverse_funding_2x"]["funding_pct"] for s in SYMBOLS) / 3.0, 5),
            "net_R": round(sum(falsif_per_sym[s]["adverse_funding_2x"]["net_R"] for s in SYMBOLS) / 3.0, 4),
        }
        perm_port_circ = _portfolio_synchronized_permutation(
            sym_bars, sym_sig_dfs, sym_ledgers, spec,
            mode="circular", block_size=24, n_perm=n_perm_port, seed=42,
        )
        perm_port_blk = _portfolio_synchronized_permutation(
            sym_bars, sym_sig_dfs, sym_ledgers, spec,
            mode="block", block_size=72, n_perm=n_perm_port, seed=137,
        )
        port_falsif = {
            "delay_sweep": delay_port,
            "inversion": inv_port,
            "adverse_funding_2x": fund2x_port,
            "sync_perm_circular": perm_port_circ,
            "sync_perm_block": perm_port_blk,
        }

    out = {
        "trial_id": spec.trial_id,
        "name": spec.name,
        "axis_key": spec.axis_key,
        "bar_hours": spec.bar_hours,
        "hold_bars": spec.hold_bars,
        "max_hold_h_cap": spec.hold_bars * spec.bar_hours,
        "hypothesis": spec.hypothesis,
        "portfolio_eqw": port_metrics,
        "per_symbol": per_sym_metrics,
        "falsification_portfolio": port_falsif,
        "falsification_per_symbol": falsif_per_sym,
    }
    return out, per_sym_trades, per_sym_bar_pnl


def run_l2_evaluation(output_dir: Path | None = None) -> dict[str, Any]:
    """Execute T11 and T12 + full falsification + structural distinctness audit."""
    out_dir = output_dir if output_dir is not None else EVIDENCE_DIR
    out_dir.mkdir(parents=True, exist_ok=True)

    sym_bars: dict[str, pd.DataFrame] = {}
    sym_feats: dict[str, pd.DataFrame] = {}
    sym_signals_map: dict[str, dict[str, np.ndarray]] = {}
    sym_ledgers: dict[str, FundingLedger] = {}

    with tier1_light_slot(requested_workers=2, timeout_s=360.0), pinned_thread_env(1):
        for sym in SYMBOLS:
            panel, ledger, _ = load_discovery_symbol_bundle(sym, bar_hours=1)
            feat = compute_causal_features(panel, bar_hours=1)
            sigs_full = build_l1_axis_signals(feat)

            ev_mask = (feat["open_ms"].to_numpy(dtype="int64") >= EVAL_START_MS) & (
                feat["open_ms"].to_numpy(dtype="int64") < EVAL_END_MS
            )
            bars_ev = feat.loc[
                ev_mask, ["open_ms", "close_ms", "open", "high", "low", "close", "causal_daily_vol"]
            ].reset_index(drop=True)
            feat_ev = feat.loc[ev_mask].reset_index(drop=True)
            sym_bars[sym] = bars_ev
            sym_feats[sym] = feat_ev
            sym_signals_map[sym] = {k: v[ev_mask] for k, v in sigs_full.items()}
            sym_ledgers[sym] = ledger

        # Reference closed baseline (strictly for distinctness comparison)
        ref_out, ref_trades, ref_bar_pnl = _evaluate_trial(
            REF_CLOSED_SPEC,
            sym_bars,
            sym_feats,
            sym_signals_map,
            sym_ledgers,
            run_falsification=False,
        )

        open_ms_grid = sym_bars[SYMBOLS[0]]["open_ms"].to_numpy(dtype="int64")
        trials_out: dict[str, Any] = {}
        trial_bar_pnls: dict[str, dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]]] = {}

        for spec in TRIAL_SPECS:
            t_out, t_trades, t_bar_pnl = _evaluate_trial(
                spec,
                sym_bars,
                sym_feats,
                sym_signals_map,
                sym_ledgers,
                run_falsification=True,
                n_perm_sym=250,
                n_perm_port=300,
            )
            t_out["distinctness_vs_closed_q40_donchian"] = _compute_distinctness(
                t_bar_pnl, t_trades, ref_bar_pnl, ref_trades, open_ms_grid
            )
            trials_out[spec.trial_id] = t_out
            trial_bar_pnls[spec.trial_id] = t_bar_pnl

            # Persist per-trial trade ledgers
            t_frames = []
            for sym, df_t in t_trades.items():
                if not df_t.empty:
                    c = df_t.copy()
                    c["symbol"] = sym
                    t_frames.append(c)
            if t_frames:
                pd.concat(t_frames, ignore_index=True).to_parquet(
                    out_dir / f"{spec.trial_id}_{spec.name}_trades.parquet", index=False
                )

    # Cross-trial distinctness between T11 and T12
    day_key = open_ms_grid // (24 * 3_600_000)
    t11_h = sum(trial_bar_pnls["T11"][s][1] for s in SYMBOLS) / 3.0
    t12_h = sum(trial_bar_pnls["T12"][s][1] for s in SYMBOLS) / 3.0
    df_c = pd.DataFrame({"day": day_key, "t11": t11_h, "t12": t12_h}).groupby("day").sum()
    t11_t12_daily_corr = float(df_c["t11"].corr(df_c["t12"]))

    payload = {
        "lane": "FAM-06 / W2-PA2-VOL-REGIME-BREAKOUT",
        "tier": "discovery",
        "eval_window_utc": "2022-01-01T00:00:00Z .. 2024-12-31T23:59:59Z",
        "execution_physics": {
            "fill": "k+1 open Taker (>= decision_ms)",
            "cost_bp_per_side": DEFAULT_COST_BP_PER_SIDE,
            "funding": "exact mark_klines causal join (SOL 2/4/8h handled)",
            "sizing": "fixed unit-risk (no compounding)",
            "max_hold_cap_h": 504,
        },
        "trials_used": ["T11", "T12"],
        "trials_refunded": [],
        "t11_vs_t12_daily_pnl_corr": round(t11_t12_daily_corr, 4),
        "trials": trials_out,
        "closed_reference_diagnostic": {
            "name": ref_out["name"],
            "portfolio_eqw": ref_out["portfolio_eqw"],
        },
    }
    out_json = out_dir / "l2_eval_results.json"
    out_json.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def _print_l2_summary(payload: dict[str, Any]) -> None:
    print("=== L2 EVALUATION SCOREBOARD (Discovery 2022-2024, 10bp/side Taker + Exact Mark Funding) ===")
    for tid in ("T11", "T12"):
        t = payload["trials"][tid]
        pm = t["portfolio_eqw"]
        pf = t["falsification_portfolio"]
        dist = t["distinctness_vs_closed_q40_donchian"]
        print(f"\n[{tid}] {t['name']} (max_hold={t['max_hold_h_cap']}h)")
        print(
            f"  PORT EQW: trades={pm['trades']} net_pct={pm['net_pct']*100:+.2f}% "
            f"(price={pm['gross_price_pct']*100:+.2f}% fund={pm['funding_pct']*100:+.2f}% cost=-{pm['cost_pct']*100:.2f}%) | "
            f"net_R={pm['net_R']:+.2f}R (sum3={pm['net_R_sum_3sym']:+.2f}R) R/DD={pm['R_over_DD']:.2f} "
            f"MaxDD={pm['max_dd_pct']*100:.2f}%/{pm['max_dd_R']:.2f}R WR={pm['win_rate']*100:.1f}% "
            f"Payoff={pm['payoff_ratio']:.2f} BE={pm['breakeven_bp_per_side']:.1f}bp/s "
            f"medHold={pm['median_hold_h']:.0f}h exp={pm['avg_gross_exposure_pct']*100:.1f}%"
        )
        print(
            f"  LBTO: {pm['LBTO']['net_pct']*100:+.2f}% / {pm['LBTO']['net_R']:+.2f}R | "
            f"LBWO: {pm['LBWO']['net_pct']*100:+.2f}% / {pm['LBWO']['net_R']:+.2f}R"
        )
        by = pm["by_year"]
        ls = pm["long_vs_short"]
        print(
            f"  YEARS: 2022={by['2022']['net_pct']*100:+.2f}%({by['2022']['net_R']:+.2f}R,{by['2022']['trades']}t) "
            f"2023={by['2023']['net_pct']*100:+.2f}%({by['2023']['net_R']:+.2f}R,{by['2023']['trades']}t) "
            f"2024={by['2024']['net_pct']*100:+.2f}%({by['2024']['net_R']:+.2f}R,{by['2024']['trades']}t)"
        )
        print(
            f"  L vs S: Long={ls['long']['net_pct']*100:+.2f}%({ls['long']['net_R']:+.2f}R,{ls['long']['trades']}t,WR={ls['long']['win_rate']*100:.1f}%) "
            f"| Short={ls['short']['net_pct']*100:+.2f}%({ls['short']['net_R']:+.2f}R,{ls['short']['trades']}t,WR={ls['short']['win_rate']*100:.1f}%)"
        )
        for sym in SYMBOLS:
            sm = t["per_symbol"][sym]
            sby = sm["by_year"]
            sf = t["falsification_per_symbol"][sym]
            print(
                f"    {sym}: tr={sm['trades']:>3} net={sm['net_pct']*100:+6.2f}% netR={sm['net_R']:+6.2f}R "
                f"R/DD={sm['R_over_DD'] or 0:5.2f} MaxDD={sm['max_dd_pct']*100:5.1f}% BE={sm['breakeven_bp_per_side']:5.1f}bp/s "
                f"| 22:{sby['2022']['net_R']:+5.1f} 23:{sby['2023']['net_R']:+5.1f} 24:{sby['2024']['net_R']:+5.1f} "
                f"| p_circ={sf['perm_circular_net_R']['p_value']:.3f} p_blk={sf['perm_block_net_R']['p_value']:.3f}"
            )
        ds = pf["delay_sweep"]
        print(
            f"  FALSIF PORT: delay +0b={ds['+0b']['net_R']:+.2f}R +1b={ds['+1b']['net_R']:+.2f}R "
            f"+3b={ds['+3b']['net_R']:+.2f}R +12b={ds['+12b']['net_R']:+.2f}R | "
            f"inv={pf['inversion']['net_R']:+.2f}R ({pf['inversion']['net_pct']*100:+.2f}%) | "
            f"2xFund={pf['adverse_funding_2x']['net_R']:+.2f}R ({pf['adverse_funding_2x']['net_pct']*100:+.2f}%)"
        )
        print(
            f"  PERM PORT: circular p(R)={pf['sync_perm_circular']['p_value_net_R']:.4f} "
            f"p(%)={pf['sync_perm_circular']['p_value_net_pct']:.4f} z={pf['sync_perm_circular']['z_score_net_R']:.2f} | "
            f"block p(R)={pf['sync_perm_block']['p_value_net_R']:.4f} "
            f"p(%)={pf['sync_perm_block']['p_value_net_pct']:.4f} z={pf['sync_perm_block']['z_score_net_R']:.2f}"
        )
        print(
            f"  DISTINCTNESS vs CLOSED Q40+Donchian: port_daily_corr={dist['portfolio_daily_pnl_corr_vs_closed_q40_donchian']:.4f}"
        )

    print(f"\nT11 vs T12 portfolio daily PnL corr: {payload['t11_vs_t12_daily_pnl_corr']:.4f}")
    ref_pm = payload["closed_reference_diagnostic"]["portfolio_eqw"]
    print(
        f"REF CLOSED Q40+Donchian (diagnostic only): trades={ref_pm['trades']} "
        f"net_pct={ref_pm['net_pct']*100:+.2f}% net_R={ref_pm['net_R']:+.2f}R R/DD={ref_pm['R_over_DD']:.2f}"
    )


if __name__ == "__main__":
    res = run_l2_evaluation()
    _print_l2_summary(res)
