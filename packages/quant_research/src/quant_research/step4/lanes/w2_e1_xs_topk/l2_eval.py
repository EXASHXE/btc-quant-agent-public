"""L2 Sparse Top-K Execution Simulator & Full Falsification Suite for FAM-09 / W2-E1-XS-TOPK.

Frozen L2 Trials (pre-specified from L1 scan & phase-invariance audit; zero L2 parameter search):
- T17 (FAM09_T17_XS_CLSR_L2S2_72H):
    Cross-Sectional Retail Crowding Unwind: rank -log(count_long_short_ratio) across PIT-tradable
    DEV_24_SYMBOLS every 72h -> Top-2 Long (+0.25 each) + Bottom-2 Short (-0.25 each), 4 legs max,
    1.0x fixed gross notional, zero compounding, k+1 open Taker fills, 10bp/side exact turnover cost,
    exact mark_klines funding via eval_harness.FundingLedger, forced flat on PIT tradability loss.
- T18 (FAM09_T18_XS_VOLMOM14D_L2S2_72H):
    Cross-Sectional 14d Vol-Adjusted Momentum: rank log(close/close.shift(84)) / rvol_30d across
    PIT-tradable DEV_24_SYMBOLS every 72h -> identical sparse Top-2 Long / Bottom-2 Short execution.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from quant_research.step4.compute_gate import pinned_thread_env, tier1_light_slot
from quant_research.step4.lanes.common.eval_harness import (
    DAY_MS,
    HOUR_MS,
    WEEK_MS,
    FundingLedger,
    simulate_l2_trades,
)
from quant_research.step4.lanes.w1_l2_oi.data import (
    SYMBOLS as MAJORS_SYMBOLS,
)
from quant_research.step4.lanes.w1_l2_oi.data import (
    add_oi_features,
    attach_oi_asof,
    load_raw_symbol_discovery,
    resample_klines_5m,
)
from quant_research.step4.lanes.w1_l2_oi.l2_experiment import signal_t03_clsr_unwind
from quant_research.step4.lanes.w1_l3_flow.data_prep import load_symbol_bundle
from quant_research.step4.lanes.w1_l3_flow.l1_scan import (
    CACHE_DIR as W1_L3_CACHE_DIR,
)
from quant_research.step4.lanes.w1_l3_flow.l1_scan import (
    build_flow_features,
)
from quant_research.step4.lanes.w2_e1_xs_topk.l1_scan import (
    BAR_HOURS,
    COST_BP_PER_SIDE,
    EVAL_START_MS,
    build_all_xs_signals,
    load_panel_matrices,
)
from quant_research.step4.lanes.w2_e1_xs_topk.panel_builder import EVIDENCE_DIR

REBALANCE_HOURS: int = 72
REBALANCE_BARS: int = REBALANCE_HOURS // BAR_HOURS  # 18 bars on 4h grid
MAX_LEGS: int = 4
VOL_LOOKBACK_BARS: int = 168  # 28d causal vol on 4h bars
VOL_FLOOR_PCT: float = 0.002
L2_JSON_PATH: Path = EVIDENCE_DIR / "l2_results_T17_T18.json"


@dataclass
class SparseL2Result:
    cycles: pd.DataFrame
    bar_pnl: pd.DataFrame
    metrics: dict[str, Any]


def _max_dd(series: np.ndarray) -> float:
    if len(series) == 0:
        return 0.0
    eq = np.concatenate(([0.0], np.cumsum(series)))
    peak = np.maximum.accumulate(eq)
    return float(np.max(peak - eq))


def _causal_basket_daily_vol(
    log_ret_mat: np.ndarray,
    bar_idx: int,
    weights: np.ndarray,
    *,
    lookback: int = VOL_LOOKBACK_BARS,
    vol_floor: float = VOL_FLOOR_PCT,
) -> float:
    """Causal trailing daily vol of basket `weights` using strictly prior bars (< bar_idx).

    Handles newly listed coins (OP/APT/ARB/SUI) gracefully: uses all finite bars where at least
    half the active gross notional has observed returns (re-normalizing available weights) instead
    of collapsing to `vol_floor=0.002` on day 1 of a new listing.
    """
    active = np.flatnonzero(np.abs(weights) > 1e-12)
    if len(active) == 0 or bar_idx < 12:
        return float(vol_floor)
    lo = max(0, bar_idx - lookback)
    sub_r = log_ret_mat[lo:bar_idx, active]
    sub_w = weights[active]
    gross_w = float(np.sum(np.abs(sub_w)))
    # First try exact all-legs-finite window
    valid_all = np.all(np.isfinite(sub_r), axis=1)
    if int(np.sum(valid_all)) >= 12:
        port_r = np.sum(sub_r[valid_all] * sub_w[None, :], axis=1)
    else:
        # Newly-listed leg lacks 12 bars: compute causal vol using available legs scaled to gross_w
        fin = np.isfinite(sub_r)
        avail_w = np.sum(fin * np.abs(sub_w)[None, :], axis=1)
        ok = avail_w >= 0.5 * gross_w
        if int(np.sum(ok)) < 12:
            # Ultimate causal fallback: cross-sectional median trailing daily vol * 0.5
            all_sub = log_ret_mat[lo:bar_idx]
            col_sd = np.nanstd(all_sub, axis=0, ddof=1)
            med_sd = float(np.nanmedian(col_sd)) if np.any(np.isfinite(col_sd)) else vol_floor
            return float(max(med_sd * np.sqrt(24.0 / float(BAR_HOURS)) * 0.5, vol_floor))
        scaled_r = np.nansum(sub_r[ok] * sub_w[None, :], axis=1) * (gross_w / avail_w[ok])
        port_r = scaled_r
    sd = float(np.std(port_r, ddof=1))
    daily_v = sd * np.sqrt(24.0 / float(BAR_HOURS))
    return float(max(daily_v, vol_floor)) if np.isfinite(daily_v) else float(vol_floor)


def simulate_sparse_topk_l2(
    mats: dict[str, Any],
    score_mat: np.ndarray,
    *,
    rebalance_bars: int = REBALANCE_BARS,
    phase: int = 0,
    top_k: int = 2,
    cost_bp_per_side: float = COST_BP_PER_SIDE,
    adverse_funding_mult: float = 1.0,
    delay_bars: int = 0,
    invert_signals: bool = False,
    ex_majors: bool = False,
    min_valid_coins: int = 6,
    perm_mode: str | None = None,
    perm_seed: int = 42,
    perm_block_cycles: int = 7,
    compute_bar_mtm: bool = True,
) -> SparseL2Result:
    """Exact causal sparse Top-K L2 simulator (<=4 concurrent legs, 1.0x fixed gross, zero compounding).

    Hard physics enforced:
    - Signal at decision_ms[t] fills at bar (t + 1 + delay_bars) open (open_ms >= decision_ms).
    - PIT tradability enforced at selection (tradable) and every held 4h bar (forced flat on
      any symbol losing perp+spot tradability, e.g., MATICUSDT delisting 2024-09-04).
    - Exact 10 bp/side Taker cost charged on EVERY leg weight delta (sum |w_new - w_prev|),
      including initial entry and final close at Discovery end.
    - Exact mark_klines funding via eval_harness.FundingLedger.cashflow(...) on every leg.
    """
    assert 2 * top_k <= MAX_LEGS, f"2*top_k={2 * top_k} exceeds MAX_LEGS={MAX_LEGS}"
    assert delay_bars >= 0

    symbols: list[str] = mats["symbols"]
    decision_ms: np.ndarray = mats["decision_ms"]
    open_ms: np.ndarray = mats["open_ms"]
    open_px: np.ndarray = mats["open"]
    close_px: np.ndarray = mats["close"]
    trad_full: np.ndarray = mats["tradable"]
    trad_ps: np.ndarray = mats["tradable_ps"]
    ledgers: dict[str, FundingLedger] = mats["ledgers"]
    t_len, n_sym = open_px.shape

    # Precompute causal bar-to-bar log returns for unit-risk calculation
    clean_close = np.where(trad_ps & (close_px > 0.0), close_px, np.nan)
    log_ret_mat = np.full((t_len, n_sym), np.nan, dtype="float64")
    log_ret_mat[1:] = np.log(clean_close[1:] / clean_close[:-1])

    sc = score_mat.copy()
    if invert_signals:
        sc = -sc
    if ex_majors:
        for i, s in enumerate(symbols):
            if s in MAJORS_SYMBOLS:
                sc[:, i] = np.nan

    eval_idx = np.flatnonzero(decision_ms >= EVAL_START_MS)
    t_start = int(eval_idx[0])
    # Rebalance decision bar indices
    dec_indices = np.arange(t_start + int(phase), t_len - 1, int(rebalance_bars), dtype="int64")
    n_cycles = len(dec_indices)

    # Precompute target weight schedule at each decision index (strictly PIT-masked)
    target_w_seq = np.zeros((n_cycles, n_sym), dtype="float64")
    leg_w = 0.5 / float(top_k)  # 0.25 for top_k=2 -> 4 legs * 0.25 = 1.0x gross
    for c_i, d_idx in enumerate(dec_indices):
        row = sc[int(d_idx)]
        valid = np.flatnonzero(trad_full[int(d_idx)] & np.isfinite(row))
        if len(valid) < min_valid_coins:
            continue
        order = valid[np.argsort(row[valid], kind="mergesort")]
        w = np.zeros(n_sym, dtype="float64")
        w[order[-top_k:]] = leg_w
        w[order[:top_k]] = -leg_w
        target_w_seq[c_i] = w

    # Optional falsification permutation of the target weight schedule
    if perm_mode is not None:
        rng = np.random.default_rng(perm_seed)
        if perm_mode == "circular":
            lo_s = max(2, n_cycles // 10)
            hi_s = max(lo_s + 1, n_cycles - lo_s)
            sh = int(rng.integers(lo_s, hi_s))
            target_w_seq = np.roll(target_w_seq, sh, axis=0)
        elif perm_mode == "block":
            blk = max(1, min(int(perm_block_cycles), n_cycles // 2))
            blocks = [target_w_seq[j : j + blk] for j in range(0, n_cycles, blk)]
            order = rng.permutation(len(blocks))
            target_w_seq = np.vstack([blocks[j] for j in order])
        elif perm_mode == "xs_coin":
            pcols = rng.permutation(n_sym)
            target_w_seq = target_w_seq[:, pcols]
        else:
            raise ValueError(f"Unknown perm_mode: {perm_mode}")

    cost_rate = float(cost_bp_per_side) / 10_000.0
    prev_w = np.zeros(n_sym, dtype="float64")
    # Track continuous leg hold start time (for hold-duration audit)
    leg_open_ms = np.full(n_sym, -1, dtype="int64")
    leg_holds_h: list[float] = []
    n_leg_roundtrips = 0
    n_forced_pit_exits = 0

    cycle_records: list[dict[str, Any]] = []
    # Bar-level mark-to-market net PnL array across all 4h bars in eval window
    bar_net = np.zeros(t_len, dtype="float64")
    bar_gross = np.zeros(t_len, dtype="float64")
    bar_active_legs = np.zeros(t_len, dtype="int32")

    for c_i in range(n_cycles):
        d_idx = int(dec_indices[c_i])
        dec_t = int(decision_ms[d_idx])
        entry_idx = d_idx + 1 + int(delay_bars)
        if entry_idx >= t_len - 1:
            break
        # Causal assertion: k+1 open >= decision_ms
        entry_t = int(open_ms[entry_idx])
        assert entry_t >= dec_t, f"Causal violation: entry_t={entry_t} < dec_t={dec_t}"

        if c_i + 1 < n_cycles:
            next_entry_idx = int(dec_indices[c_i + 1]) + 1 + int(delay_bars)
            exit_idx = min(next_entry_idx, t_len - 1)
            use_end_close = next_entry_idx >= t_len
        else:
            exit_idx = t_len - 1
            use_end_close = True

        if exit_idx <= entry_idx and not use_end_close:
            continue

        # Target weights filtered to coins tradable at actual execution bar entry_idx
        w_raw = target_w_seq[c_i].copy()
        w_eff = np.zeros(n_sym, dtype="float64")
        for j in range(n_sym):
            if (
                abs(w_raw[j]) > 1e-12
                and trad_ps[entry_idx, j]
                and np.isfinite(open_px[entry_idx, j])
                and open_px[entry_idx, j] > 0.0
            ):
                w_eff[j] = w_raw[j]

        # Enforce hard invariants: <= 4 legs, <= 1.0x gross notional
        n_legs = int(np.sum(np.abs(w_eff) > 1e-12))
        gross_notional = float(np.sum(np.abs(w_eff)))
        assert n_legs <= MAX_LEGS, f"Concurrent legs {n_legs} > {MAX_LEGS}"
        assert gross_notional <= 1.0 + 1e-9, f"Gross notional {gross_notional} > 1.0"

        # Turnover & exact Taker cost on rebalancing at entry_idx open
        delta_w = np.abs(w_eff - prev_w)
        # Split cost attribution cleanly by side of trade (long leg vs short leg)
        turn_total = float(np.sum(delta_w))
        cost_entry_total = turn_total * cost_rate

        # Attribute entry/exit rebalancing cost between long-leg and short-leg books
        cost_long = 0.0
        cost_short = 0.0
        for j in range(n_sym):
            wp, wn = prev_w[j], w_eff[j]
            if wp == wn:
                continue
            # Closing previous position
            if wp > 0.0 and wn <= 0.0:
                cost_long += abs(wp) * cost_rate
            elif wp < 0.0 and wn >= 0.0:
                cost_short += abs(wp) * cost_rate
            elif wp > 0.0 and wn > 0.0:
                cost_long += abs(wn - wp) * cost_rate
            elif wp < 0.0 and wn < 0.0:
                cost_short += abs(wn - wp) * cost_rate
            # Opening new position
            if wn > 0.0 and wp <= 0.0:
                cost_long += abs(wn) * cost_rate
            elif wn < 0.0 and wp >= 0.0:
                cost_short += abs(wn) * cost_rate

        # Track leg open/close durations
        for j in range(n_sym):
            was_open = abs(prev_w[j]) > 1e-12
            now_open = abs(w_eff[j]) > 1e-12
            flipped = was_open and now_open and (np.sign(prev_w[j]) != np.sign(w_eff[j]))
            if (was_open and not now_open) or flipped:
                if leg_open_ms[j] >= 0:
                    leg_holds_h.append((entry_t - int(leg_open_ms[j])) / float(HOUR_MS))
                    n_leg_roundtrips += 1
                leg_open_ms[j] = entry_t if now_open else -1
            elif not was_open and now_open:
                leg_open_ms[j] = entry_t

        # Compute causal portfolio unit risk at entry_idx (strictly prior bars)
        unit_risk = _causal_basket_daily_vol(log_ret_mat, entry_idx, w_eff)

        # Simulate each active leg from entry_idx to exit_idx, checking PIT tradability every bar!
        long_price_pnl = 0.0
        short_price_pnl = 0.0
        long_fund_pnl = 0.0
        short_fund_pnl = 0.0
        forced_exit_cost = 0.0
        w_after_cycle = w_eff.copy()

        # Charge rebalance entry cost on entry_idx bar
        bar_net[entry_idx] -= cost_entry_total

        for j in np.flatnonzero(np.abs(w_eff) > 1e-12):
            wj = float(w_eff[j])
            side = 1 if wj > 0.0 else -1
            abs_w = abs(wj)
            e_px = float(open_px[entry_idx, j])

            # Check if symbol loses PIT tradability before exit_idx (e.g. MATIC delisting)
            leg_exit_idx = exit_idx
            leg_use_close = use_end_close
            forced_flat = False
            for b in range(entry_idx + 1, exit_idx + 1):
                if not trad_ps[b, j] or not np.isfinite(open_px[b, j]) or open_px[b, j] <= 0.0:
                    # Force exit at last active bar's close (b - 1)
                    leg_exit_idx = b - 1
                    leg_use_close = True
                    forced_flat = True
                    break

            if leg_use_close:
                x_px = float(close_px[leg_exit_idx, j])
                x_t = int(open_ms[leg_exit_idx] + BAR_HOURS * HOUR_MS)
            else:
                x_px = float(open_px[leg_exit_idx, j])
                x_t = int(open_ms[leg_exit_idx])

            p_ret = float(side) * (x_px - e_px) / e_px
            f_cf, _, _ = ledgers[symbols[j]].cashflow(
                side=side,
                entry_ms=entry_t,
                exit_ms=x_t,
                entry_price=e_px,
                adverse_funding_mult=adverse_funding_mult,
            )

            if side > 0:
                long_price_pnl += abs_w * p_ret
                long_fund_pnl += abs_w * f_cf
            else:
                short_price_pnl += abs_w * p_ret
                short_fund_pnl += abs_w * f_cf

            # Mark-to-market 4h bar PnL for correlation & MTM drawdown tracking
            if compute_bar_mtm:
                last_bar_inc = leg_exit_idx if leg_use_close else leg_exit_idx - 1
                for b in range(entry_idx, last_bar_inc + 1):
                    b_o = float(open_px[b, j])
                    b_c = float(close_px[b, j])
                    if np.isfinite(b_o) and np.isfinite(b_c) and b_o > 0.0:
                        b_start_px = e_px if b == entry_idx else float(open_px[b, j])
                        b_end_px = float(close_px[b, j]) if (b == last_bar_inc and leg_use_close) else (
                            float(open_px[b + 1, j]) if (b + 1 < t_len and np.isfinite(open_px[b + 1, j])) else b_c
                        )
                        dp = abs_w * float(side) * (b_end_px - b_start_px) / e_px
                        bf, _, _ = ledgers[symbols[j]].cashflow(
                            side=side,
                            entry_ms=int(open_ms[b]),
                            exit_ms=int(open_ms[b] + BAR_HOURS * HOUR_MS),
                            entry_price=e_px,
                            adverse_funding_mult=adverse_funding_mult,
                        )
                        bar_gross[b] += dp + abs_w * bf
                        bar_net[b] += dp + abs_w * bf
                        bar_active_legs[b] += 1

            if forced_flat:
                n_forced_pit_exits += 1
                f_cost = abs_w * cost_rate
                forced_exit_cost += f_cost
                if side > 0:
                    cost_long += f_cost
                else:
                    cost_short += f_cost
                bar_net[leg_exit_idx] -= f_cost
                w_after_cycle[j] = 0.0
                if leg_open_ms[j] >= 0:
                    leg_holds_h.append((x_t - int(leg_open_ms[j])) / float(HOUR_MS))
                    n_leg_roundtrips += 1
                    leg_open_ms[j] = -1

        # If final cycle at Discovery end, close all remaining positions and charge exact exit cost
        final_close_cost = 0.0
        final_close_turn = 0.0
        if c_i == n_cycles - 1 or use_end_close:
            for j in np.flatnonzero(np.abs(w_after_cycle) > 1e-12):
                abs_w = abs(float(w_after_cycle[j]))
                fc = abs_w * cost_rate
                final_close_cost += fc
                final_close_turn += abs_w
                if w_after_cycle[j] > 0.0:
                    cost_long += fc
                else:
                    cost_short += fc
                bar_net[exit_idx] -= fc
                if leg_open_ms[j] >= 0:
                    end_t = int(open_ms[exit_idx] + BAR_HOURS * HOUR_MS)
                    leg_holds_h.append((end_t - int(leg_open_ms[j])) / float(HOUR_MS))
                    n_leg_roundtrips += 1
                    leg_open_ms[j] = -1
            w_after_cycle[:] = 0.0

        cycle_exit_ms = (
            int(open_ms[exit_idx] + BAR_HOURS * HOUR_MS) if use_end_close else int(open_ms[exit_idx])
        )
        cycle_price = long_price_pnl + short_price_pnl
        cycle_fund = long_fund_pnl + short_fund_pnl
        cycle_gross = cycle_price + cycle_fund
        cycle_cost = cost_entry_total + forced_exit_cost + final_close_cost
        cycle_turn = turn_total + (forced_exit_cost / cost_rate if cost_rate > 0 else 0.0) + final_close_turn
        cycle_net = cycle_gross - cycle_cost

        cycle_records.append(
            {
                "decision_ms": dec_t,
                "entry_ms": entry_t,
                "exit_ms": cycle_exit_ms,
                "hold_h": float((cycle_exit_ms - entry_t) / float(HOUR_MS)),
                "n_legs": n_legs,
                "gross_notional": gross_notional,
                "turnover": cycle_turn,
                "unit_risk_pct": unit_risk,
                "long_price_pct": long_price_pnl,
                "long_fund_pct": long_fund_pnl,
                "long_cost_pct": cost_long,
                "long_net_pct": long_price_pnl + long_fund_pnl - cost_long,
                "short_price_pct": short_price_pnl,
                "short_fund_pct": short_fund_pnl,
                "short_cost_pct": cost_short,
                "short_net_pct": short_price_pnl + short_fund_pnl - cost_short,
                "gross_price_pct": cycle_price,
                "funding_pct": cycle_fund,
                "gross_pct": cycle_gross,
                "cost_pct": cycle_cost,
                "net_pct": cycle_net,
                "gross_R": cycle_gross / unit_risk,
                "net_R": cycle_net / unit_risk,
            }
        )
        prev_w = w_after_cycle

    cycles_df = pd.DataFrame(cycle_records)
    bar_df = pd.DataFrame(
        {
            "open_ms": open_ms[t_start:],
            "decision_ms": decision_ms[t_start:],
            "bar_gross_pct": bar_gross[t_start:],
            "bar_net_pct": bar_net[t_start:],
            "active_legs": bar_active_legs[t_start:],
        }
    )

    # Compute comprehensive metrics
    if cycles_df.empty:
        metrics: dict[str, Any] = {"rebalances": 0, "net_pct": 0.0, "net_R": 0.0}
        return SparseL2Result(cycles=cycles_df, bar_pnl=bar_df, metrics=metrics)

    net_arr = cycles_df["net_pct"].to_numpy(dtype="float64")
    gross_arr = cycles_df["gross_pct"].to_numpy(dtype="float64")
    price_arr = cycles_df["gross_price_pct"].to_numpy(dtype="float64")
    fund_arr = cycles_df["funding_pct"].to_numpy(dtype="float64")
    cost_arr = cycles_df["cost_pct"].to_numpy(dtype="float64")
    turn_arr = cycles_df["turnover"].to_numpy(dtype="float64")
    net_r_arr = cycles_df["net_R"].to_numpy(dtype="float64")

    tot_net_pct = float(np.sum(net_arr))
    tot_gross_pct = float(np.sum(gross_arr))
    tot_net_r = float(np.sum(net_r_arr))
    tot_turn = float(np.sum(turn_arr))

    max_dd_pct_cyc = _max_dd(net_arr)
    max_dd_pct_mtm = _max_dd(bar_df["bar_net_pct"].to_numpy(dtype="float64"))
    max_dd_r = _max_dd(net_r_arr)
    r_over_dd = float(tot_net_r / max_dd_r) if max_dd_r > 0.0 else None

    wins = net_arr > 0.0
    wr = float(np.mean(wins))
    win_r = net_r_arr[net_r_arr > 0.0]
    loss_r = net_r_arr[net_r_arr < 0.0]
    payoff = float(np.mean(win_r) / abs(np.mean(loss_r))) if len(win_r) and len(loss_r) else None

    be_bp = float((tot_gross_pct / tot_turn) * 10_000.0) if tot_turn > 0.0 else None

    lbto_pct = float(tot_net_pct - np.max(net_arr))
    lbto_r = float(tot_net_r - np.max(net_r_arr))

    wk_key = (cycles_df["exit_ms"].to_numpy(dtype="int64") // WEEK_MS).astype("int64")
    wk_df = pd.DataFrame({"wk": wk_key, "net_pct": net_arr, "net_R": net_r_arr}).groupby("wk", sort=False).sum()
    lbwo_pct = float(tot_net_pct - wk_df["net_pct"].max())
    lbwo_r = float(tot_net_r - wk_df["net_R"].max())

    exit_yr = pd.to_datetime(cycles_df["exit_ms"].to_numpy(dtype="int64"), unit="ms", utc=True).year.to_numpy()
    by_year: dict[str, Any] = {}
    for yr in (2022, 2023, 2024):
        m = exit_yr == yr
        cnt = int(m.sum())
        by_year[str(yr)] = {
            "rebalances": cnt,
            "net_pct": round(float(np.sum(net_arr[m]) * 100.0), 2) if cnt else 0.0,
            "net_R": round(float(np.sum(net_r_arr[m])), 2) if cnt else 0.0,
            "win_rate_pct": round(float(np.mean(net_arr[m] > 0.0) * 100.0), 1) if cnt else 0.0,
        }

    # Annualized Sharpe on daily aggregated MTM returns
    bar_df["day"] = (bar_df["open_ms"] // DAY_MS).astype("int64")
    daily_net = bar_df.groupby("day")["bar_net_pct"].sum().to_numpy(dtype="float64")
    sharpe_daily = (
        float(np.mean(daily_net) / np.std(daily_net, ddof=1) * np.sqrt(365.0))
        if len(daily_net) > 2 and np.std(daily_net, ddof=1) > 0
        else 0.0
    )

    metrics = {
        "rebalances": len(cycles_df),
        "leg_roundtrips": int(n_leg_roundtrips),
        "forced_pit_exits": int(n_forced_pit_exits),
        "avg_concurrent_legs": round(float(cycles_df["n_legs"].mean()), 2),
        "max_concurrent_legs": int(cycles_df["n_legs"].max()),
        "avg_gross_notional": round(float(cycles_df["gross_notional"].mean()), 3),
        "avg_turnover_per_reb": round(float(np.mean(turn_arr)), 3),
        "net_pct": round(tot_net_pct * 100.0, 2),
        "gross_pct": round(tot_gross_pct * 100.0, 2),
        "gross_price_pct": round(float(np.sum(price_arr) * 100.0), 2),
        "funding_pct": round(float(np.sum(fund_arr) * 100.0), 2),
        "cost_pct": round(float(np.sum(cost_arr) * 100.0), 2),
        "net_R": round(tot_net_r, 2),
        "mean_R": round(float(np.mean(net_r_arr)), 4),
        "R_over_DD": round(r_over_dd, 2) if r_over_dd is not None else None,
        "max_dd_pct_cycle": round(max_dd_pct_cyc * 100.0, 2),
        "max_dd_pct_mtm": round(max_dd_pct_mtm * 100.0, 2),
        "max_dd_R": round(max_dd_r, 2),
        "sharpe_daily": round(sharpe_daily, 2),
        "win_rate_pct": round(wr * 100.0, 2),
        "payoff_ratio": round(payoff, 3) if payoff is not None else None,
        "BE_bp_per_side": round(be_bp, 2) if be_bp is not None else None,
        "LBTO": {"net_pct": round(lbto_pct * 100.0, 2), "net_R": round(lbto_r, 2)},
        "LBWO": {"net_pct": round(lbwo_pct * 100.0, 2), "net_R": round(lbwo_r, 2)},
        "by_year": by_year,
        "long_vs_short_legs": {
            "long_leg": {
                "price_pct": round(float(cycles_df["long_price_pct"].sum() * 100.0), 2),
                "funding_pct": round(float(cycles_df["long_fund_pct"].sum() * 100.0), 2),
                "cost_pct": round(float(cycles_df["long_cost_pct"].sum() * 100.0), 2),
                "net_pct": round(float(cycles_df["long_net_pct"].sum() * 100.0), 2),
            },
            "short_leg": {
                "price_pct": round(float(cycles_df["short_price_pct"].sum() * 100.0), 2),
                "funding_pct": round(float(cycles_df["short_fund_pct"].sum() * 100.0), 2),
                "cost_pct": round(float(cycles_df["short_cost_pct"].sum() * 100.0), 2),
                "net_pct": round(float(cycles_df["short_net_pct"].sum() * 100.0), 2),
            },
        },
        "rebalance_hold_h": round(float(cycles_df["hold_h"].median()), 1),
        "median_leg_hold_h": round(float(np.median(leg_holds_h)), 1) if leg_holds_h else 0.0,
        "p90_leg_hold_h": round(float(np.quantile(leg_holds_h, 0.90)), 1) if leg_holds_h else 0.0,
        "max_leg_hold_h": round(float(np.max(leg_holds_h)), 1) if leg_holds_h else 0.0,
    }
    return SparseL2Result(cycles=cycles_df, bar_pnl=bar_df, metrics=metrics)


def _reconstruct_wave1_daily_pnl(mats: dict[str, Any]) -> dict[str, pd.Series]:
    """Reconstruct exact Wave 1 T05 & T03 daily PnL series (read-only) + BTC B&H for correlation audit."""
    out: dict[str, pd.Series] = {}
    eval_end_ms = int(pd.Timestamp("2025-01-01T00:00:00Z").value // 10**6)
    day_grid = np.arange(EVAL_START_MS // DAY_MS, eval_end_ms // DAY_MS, dtype="int64")

    # 1) BTC daily return benchmark from cached panel
    btc_idx = mats["symbols"].index("BTCUSDT")
    op_ms = mats["open_ms"]
    ev = mats["decision_ms"] >= EVAL_START_MS
    btc_c = mats["close"][ev, btc_idx]
    btc_days = (op_ms[ev] // DAY_MS).astype("int64")
    btc_df = pd.DataFrame({"day": btc_days, "close": btc_c}).groupby("day")["close"].last()
    out["BTC_BH"] = btc_df.pct_change().reindex(day_grid).fillna(0.0)

    # 2) Wave 1 T05 (Spot Passive Limit Absorption on BTC/ETH/SOL, 4h bars, 72h hold/flip)
    t05_daily = pd.Series(0.0, index=day_grid, dtype="float64")
    t05_tot_net = 0.0
    t05_tot_r = 0.0
    for sym in MAJORS_SYMBOLS:
        panel, _, _ = load_symbol_bundle(sym, bar_hours=4, cache_dir=W1_L3_CACHE_DIR)
        f = build_flow_features(panel, bar_hours=4)
        abs_spot = f["H2_abs_spot_72h"].to_numpy(dtype=float)
        ps_z = f["H3_perp_share_z_72h"].to_numpy(dtype=float)
        gate_spot = np.isfinite(ps_z) & (ps_z < 0.0)
        s5 = np.where(gate_spot & (abs_spot >= 1.5), 1, np.where(gate_spot & (abs_spot <= -1.5), -1, 0))
        valid_spot = f["spot_available_ms"].notna().to_numpy()
        active = (f["open_ms"].to_numpy(dtype="int64") >= EVAL_START_MS) & valid_spot
        sig_df = pd.DataFrame({"decision_ms": f["decision_ms"].to_numpy(dtype="int64"), "signal": np.where(active, s5, 0)})
        res = simulate_l2_trades(
            panel, sig_df, funding_ledger=mats["ledgers"][sym],
            cost_bp_per_side=10.0, vol_lookback_bars=168, exit_on_flat=False, exit_on_flip=True, hold_bars=18
        )
        t05_tot_net += float(res.metrics["net_pct"]) / 3.0
        t05_tot_r += float(res.metrics["net_R"]) / 3.0
        if not res.trades.empty:
            # Spread each trade's net_pct evenly across its held days (or assign to exit day;
            # better: distribute evenly over active days so daily correlation reflects true overlap!)
            for _, tr in res.trades.iterrows():
                d0 = int(tr["entry_ms"]) // DAY_MS
                d1 = int(tr["exit_ms"]) // DAY_MS
                days = np.arange(d0, max(d0 + 1, d1 + 1), dtype="int64")
                days = days[(days >= day_grid[0]) & (days <= day_grid[-1])]
                if len(days):
                    t05_daily.loc[days] += (float(tr["net_pct"]) / 3.0) / float(len(days))
    out["W1_T05"] = t05_daily
    out["W1_T05_check"] = pd.Series({"net_pct": round(t05_tot_net * 100.0, 2), "net_R": round(t05_tot_r, 2)})

    # 3) Wave 1 T03 (Retail Short-Crowding Unwind on BTC/ETH/SOL, 1h bars, 72h hold)
    t03_daily = pd.Series(0.0, index=day_grid, dtype="float64")
    t03_tot_net = 0.0
    t03_tot_r = 0.0
    for sym in MAJORS_SYMBOLS:
        raw = load_raw_symbol_discovery(sym)
        bars_1h = resample_klines_5m(raw["kl5"], freq="1h")
        df_oi = add_oi_features(attach_oi_asof(bars_1h, raw["oi5"], extra_oi_latency_ms=0), freq="1h")
        sigs = signal_t03_clsr_unwind(df_oi)
        sim_bars = bars_1h[["bar_open_ms", "decision_ms", "open", "close"]].rename(
            columns={"bar_open_ms": "open_ms", "decision_ms": "close_ms"}
        )
        res = simulate_l2_trades(
            sim_bars, sigs, funding_ledger=mats["ledgers"][sym],
            cost_bp_per_side=10.0, vol_lookback_bars=168, vol_floor_pct=0.002,
            exit_on_flat=False, exit_on_flip=True, hold_bars=72,
        )
        t03_tot_net += float(res.metrics["net_pct"]) / 3.0
        t03_tot_r += float(res.metrics["net_R"]) / 3.0
        if not res.trades.empty:
            for _, tr in res.trades.iterrows():
                d0 = int(tr["entry_ms"]) // DAY_MS
                d1 = int(tr["exit_ms"]) // DAY_MS
                days = np.arange(d0, max(d0 + 1, d1 + 1), dtype="int64")
                days = days[(days >= day_grid[0]) & (days <= day_grid[-1])]
                if len(days):
                    t03_daily.loc[days] += (float(tr["net_pct"]) / 3.0) / float(len(days))
    out["W1_T03"] = t03_daily
    out["W1_T03_check"] = pd.Series({"net_pct": round(t03_tot_net * 100.0, 2), "net_R": round(t03_tot_r, 2)})
    return out


def _run_trial_full(
    trial_id: str,
    name: str,
    desc: str,
    mats: dict[str, Any],
    score_mat: np.ndarray,
    *,
    score_mat_oi_lag60m: np.ndarray | None = None,
    n_perm: int = 300,
) -> tuple[dict[str, Any], pd.Series]:
    """Run baseline L2 + full falsification suite for one frozen sparse Top-K trial."""
    base = simulate_sparse_topk_l2(mats, score_mat, rebalance_bars=REBALANCE_BARS, phase=0)

    # 1) Delay sweep (+0/+1/+3/+12 bars on 4h = +0h/+4h/+12h/+48h)
    delay_sweep: dict[str, Any] = {}
    for d in (0, 1, 3, 12):
        r = base if d == 0 else simulate_sparse_topk_l2(mats, score_mat, delay_bars=d)
        m = r.metrics
        delay_sweep[f"+{d}bar({d * BAR_HOURS}h)"] = {
            "net_pct": m["net_pct"],
            "net_R": m["net_R"],
            "R_over_DD": m["R_over_DD"],
            "BE_bp": m["BE_bp_per_side"],
            "sharpe": m["sharpe_daily"],
        }

    # 2) Inversion probe
    inv = simulate_sparse_topk_l2(mats, score_mat, invert_signals=True).metrics
    inversion_summary = {
        "net_pct": inv["net_pct"],
        "net_R": inv["net_R"],
        "R_over_DD": inv["R_over_DD"],
        "BE_bp": inv["BE_bp_per_side"],
    }

    # 3) 2x adverse-only funding stress
    f2x = simulate_sparse_topk_l2(mats, score_mat, adverse_funding_mult=2.0).metrics
    f2x_summary = {
        "net_pct": f2x["net_pct"],
        "net_R": f2x["net_R"],
        "R_over_DD": f2x["R_over_DD"],
        "funding_pct": f2x["funding_pct"],
        "BE_bp": f2x["BE_bp_per_side"],
    }

    # 4) OI +60m extra latency probe (if OI/CLSR-based)
    oi_lag_summary = None
    if score_mat_oi_lag60m is not None:
        ol = simulate_sparse_topk_l2(mats, score_mat_oi_lag60m).metrics
        oi_lag_summary = {
            "net_pct": ol["net_pct"],
            "net_R": ol["net_R"],
            "R_over_DD": ol["R_over_DD"],
            "BE_bp": ol["BE_bp_per_side"],
            "by_year": ol["by_year"],
        }

    # 5) Ex-Majors (21 altcoins only, removing BTC/ETH/SOL)
    exm = simulate_sparse_topk_l2(mats, score_mat, ex_majors=True).metrics
    ex_majors_summary = {
        "net_pct": exm["net_pct"],
        "net_R": exm["net_R"],
        "R_over_DD": exm["R_over_DD"],
        "BE_bp": exm["BE_bp_per_side"],
        "sharpe": exm["sharpe_daily"],
        "by_year": exm["by_year"],
        "long_vs_short_legs": exm["long_vs_short_legs"],
    }

    # 6) 18-phase clock invariance across all 4h start offsets
    ph_nets, ph_rs, ph_rdds, ph_bes = [], [], [], []
    for ph in range(REBALANCE_BARS):
        pm = base.metrics if ph == 0 else simulate_sparse_topk_l2(mats, score_mat, phase=ph).metrics
        ph_nets.append(pm["net_pct"])
        ph_rs.append(pm["net_R"])
        if pm["R_over_DD"] is not None:
            ph_rdds.append(pm["R_over_DD"])
        if pm["BE_bp_per_side"] is not None:
            ph_bes.append(pm["BE_bp_per_side"])
    phase_invariance = {
        "n_phases": REBALANCE_BARS,
        "phases_positive": int(sum(x > 0 for x in ph_nets)),
        "net_pct_mean": round(float(np.mean(ph_nets)), 2),
        "net_pct_min": round(float(np.min(ph_nets)), 2),
        "net_pct_p50": round(float(np.median(ph_nets)), 2),
        "net_pct_max": round(float(np.max(ph_nets)), 2),
        "net_R_mean": round(float(np.mean(ph_rs)), 2),
        "net_R_min": round(float(np.min(ph_rs)), 2),
        "R_over_DD_mean": round(float(np.mean(ph_rdds)), 2) if ph_rdds else None,
        "BE_bp_mean": round(float(np.mean(ph_bes)), 2) if ph_bes else None,
    }

    # 7) Full L2 Circular, Block (21d blocks), and Cross-Sectional Coin-Label Permutation P-values
    obs_net = float(base.metrics["net_pct"])
    obs_r = float(base.metrics["net_R"])
    perm_results: dict[str, Any] = {}
    for mode in ("circular", "block", "xs_coin"):
        null_pct = np.empty(n_perm, dtype="float64")
        null_r = np.empty(n_perm, dtype="float64")
        for i in range(n_perm):
            rm = simulate_sparse_topk_l2(
                mats, score_mat, perm_mode=mode, perm_seed=1000 + i, compute_bar_mtm=False
            ).metrics
            null_pct[i] = float(rm["net_pct"])
            null_r[i] = float(rm["net_R"])
        sd_p = float(np.std(null_pct, ddof=1))
        sd_r = float(np.std(null_r, ddof=1))
        perm_results[mode] = {
            "n_perm": n_perm,
            "obs_net_pct": round(obs_net, 2),
            "null_net_pct_mean": round(float(np.mean(null_pct)), 2),
            "null_net_pct_p95": round(float(np.quantile(null_pct, 0.95)), 2),
            "p_value_net_pct": round(float((1 + int(np.sum(null_pct >= obs_net))) / (1 + n_perm)), 4),
            "z_net_pct": round(float((obs_net - np.mean(null_pct)) / sd_p), 2) if sd_p > 0 else 0.0,
            "obs_net_R": round(obs_r, 2),
            "null_net_R_mean": round(float(np.mean(null_r)), 2),
            "null_net_R_p95": round(float(np.quantile(null_r, 0.95)), 2),
            "p_value_net_R": round(float((1 + int(np.sum(null_r >= obs_r))) / (1 + n_perm)), 4),
            "z_net_R": round(float((obs_r - np.mean(null_r)) / sd_r), 2) if sd_r > 0 else 0.0,
        }

    # Build daily PnL series for correlation & portfolio combination audit
    eval_end_ms = int(pd.Timestamp("2025-01-01T00:00:00Z").value // 10**6)
    day_grid = np.arange(EVAL_START_MS // DAY_MS, eval_end_ms // DAY_MS, dtype="int64")
    b_df = base.bar_pnl.copy()
    b_df["day"] = (b_df["open_ms"] // DAY_MS).astype("int64")
    daily_series = b_df.groupby("day")["bar_net_pct"].sum().reindex(day_grid).fillna(0.0)

    # Save cycle-level trade ledger CSV for auditability
    base.cycles.to_csv(EVIDENCE_DIR / f"{trial_id}_cycles.csv", index=False)

    return {
        "trial_id": trial_id,
        "name": name,
        "description": desc,
        "baseline": base.metrics,
        "falsification": {
            "delay_sweep": delay_sweep,
            "inversion": inversion_summary,
            "adverse_funding_2x": f2x_summary,
            "oi_extra_lag_60m": oi_lag_summary,
            "ex_majors_21alt": ex_majors_summary,
            "phase_invariance_18": phase_invariance,
            "permutations": perm_results,
        },
    }, daily_series


def run_l2_suite() -> dict[str, Any]:
    t0 = time.monotonic()
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)

    with tier1_light_slot(requested_workers=2, timeout_s=360.0), pinned_thread_env(1):
        mats = load_panel_matrices()
        sigs_base = build_all_xs_signals(mats, use_oi_lag60m=False)
        sigs_lag60 = build_all_xs_signals(mats, use_oi_lag60m=True)

        t17_res, t17_daily = _run_trial_full(
            "T17",
            "FAM09_T17_XS_CLSR_L2S2_72H",
            "Cross-Sectional Retail Crowding Unwind: rank -log(count_long_short_ratio) across PIT-tradable 24 coins, Top-2 Long (+0.25x) + Bottom-2 Short (-0.25x), 72h rebalance, 10bp/side Taker + mark funding",
            mats,
            sigs_base["B3_clsr_level_neg"]["score"],
            score_mat_oi_lag60m=sigs_lag60["B3_clsr_level_neg"]["score"],
            n_perm=200,
        )

        t18_res, t18_daily = _run_trial_full(
            "T18",
            "FAM09_T18_XS_VOLMOM14D_L2S2_72H",
            "Cross-Sectional 14d Vol-Adjusted Momentum: rank log(close/close.shift(84))/rvol_30d across PIT-tradable 24 coins (OI-free/flow-free), Top-2 Long (+0.25x) + Bottom-2 Short (-0.25x), 72h rebalance, 10bp/side Taker + mark funding",
            mats,
            sigs_base["D3_vol_adj_mom_336h"]["score"],
            score_mat_oi_lag60m=None,
            n_perm=200,
        )

    # Correlation & incremental portfolio value vs Wave 1 T05 & T03
    # (run outside tier1_light_slot because Wave 1 loaders acquire their own tier1_light_slot!)
    w1 = _reconstruct_wave1_daily_pnl(mats)

    df_corr = pd.DataFrame(
        {
            "T17": t17_daily,
            "T18": t18_daily,
            "W1_T05": w1["W1_T05"],
            "W1_T03": w1["W1_T03"],
            "BTC_BH": w1["BTC_BH"],
        }
    )
    pearson = df_corr.corr(method="pearson").round(4).to_dict()
    spearman = df_corr.corr(method="spearman").round(4).to_dict()

    # Portfolio combination audit (daily Sharpe & MaxDD of Wave 1 Core vs Wave 1 + T17/T18)
    def _port_stats(s: pd.Series) -> dict[str, Any]:
        arr = s.to_numpy(dtype="float64")
        sd = float(np.std(arr, ddof=1))
        sh = float(np.mean(arr) / sd * np.sqrt(365.0)) if sd > 0 else 0.0
        mdd = _max_dd(arr)
        tot = float(np.sum(arr))
        return {
            "net_pct": round(tot * 100.0, 2),
            "max_dd_pct": round(mdd * 100.0, 2),
            "ret_over_dd": round(tot / mdd, 2) if mdd > 0 else None,
            "sharpe_daily": round(sh, 2),
        }

    port_combos = {
        "W1_T05_only": _port_stats(df_corr["W1_T05"]),
        "W1_T03_only": _port_stats(df_corr["W1_T03"]),
        "W1_50_T05_50_T03": _port_stats(0.5 * df_corr["W1_T05"] + 0.5 * df_corr["W1_T03"]),
        "T17_only": _port_stats(df_corr["T17"]),
        "T18_only": _port_stats(df_corr["T18"]),
        "T17_50_T18_50": _port_stats(0.5 * df_corr["T17"] + 0.5 * df_corr["T18"]),
        "W1_plus_T17_eqw3": _port_stats((df_corr["W1_T05"] + df_corr["W1_T03"] + df_corr["T17"]) / 3.0),
        "W1_plus_T17_T18_eqw4": _port_stats(
            (df_corr["W1_T05"] + df_corr["W1_T03"] + df_corr["T17"] + df_corr["T18"]) / 4.0
        ),
    }

    payload = {
        "lane": "FAM-09 / W2-E1-XS-TOPK-24SYM",
        "tier": "discovery",
        "eval_window": "2022-01-01..2024-12-31 (2021-12 warmup)",
        "trials_used": ["T17", "T18"],
        "trials_refunded": [],
        "elapsed_s": round(time.monotonic() - t0, 2),
        "wave1_ref_verification": {
            "W1_T05": w1["W1_T05_check"].to_dict(),
            "W1_T03": w1["W1_T03_check"].to_dict(),
        },
        "trials": {"T17": t17_res, "T18": t18_res},
        "correlations_daily_pnl": {"pearson": pearson, "spearman": spearman},
        "portfolio_diversification": port_combos,
    }
    L2_JSON_PATH.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return payload


def main() -> None:
    res = run_l2_suite()
    print(f"\nL2 Suite done in {res['elapsed_s']}s | W1 ref check: {res['wave1_ref_verification']}")
    for tid in ("T17", "T18"):
        tr = res["trials"][tid]
        b = tr["baseline"]
        f = tr["falsification"]
        by = b["by_year"]
        ls = b["long_vs_short_legs"]
        print(f"\n==================== {tid}: {tr['name']} ====================")
        print(
            f"Rebs={b['rebalances']} LegRT={b['leg_roundtrips']} AvgLegs={b['avg_concurrent_legs']}(max {b['max_concurrent_legs']}) "
            f"Net={b['net_pct']:+.2f}% ({b['net_R']:+.2f}R) R/DD={b['R_over_DD']} "
            f"MDD_cyc={b['max_dd_pct_cycle']:.2f}% MDD_mtm={b['max_dd_pct_mtm']:.2f}%/{b['max_dd_R']:.2f}R "
            f"Sh={b['sharpe_daily']:.2f} WR={b['win_rate_pct']:.1f}% Pay={b['payoff_ratio']} BE={b['BE_bp_per_side']}bp/s"
        )
        print(
            f"  Price={b['gross_price_pct']:+.2f}% Fund={b['funding_pct']:+.2f}% Cost={b['cost_pct']:.2f}% "
            f"LBTO={b['LBTO']['net_pct']:+.1f}%/{b['LBTO']['net_R']:+.1f}R "
            f"LBWO={b['LBWO']['net_pct']:+.1f}%/{b['LBWO']['net_R']:+.1f}R "
            f"PIT_exits={b['forced_pit_exits']} MedLegHold={b['median_leg_hold_h']:.0f}h(p90={b['p90_leg_hold_h']:.0f}h)"
        )
        print(
            f"  22/23/24: 2022={by['2022']['net_pct']:+.1f}%({by['2022']['net_R']:+.1f}R) | "
            f"2023={by['2023']['net_pct']:+.1f}%({by['2023']['net_R']:+.1f}R) | "
            f"2024={by['2024']['net_pct']:+.1f}%({by['2024']['net_R']:+.1f}R)"
        )
        print(
            f"  Legs: LONG net={ls['long_leg']['net_pct']:+.1f}% (px={ls['long_leg']['price_pct']:+.1f}%, fund={ls['long_leg']['funding_pct']:+.1f}%, cost={ls['long_leg']['cost_pct']:.1f}%) | "
            f"SHORT net={ls['short_leg']['net_pct']:+.1f}% (px={ls['short_leg']['price_pct']:+.1f}%, fund={ls['short_leg']['funding_pct']:+.1f}%, cost={ls['short_leg']['cost_pct']:.1f}%)"
        )
        print("  Delay:", f["delay_sweep"])
        print("  Inv:  ", f["inversion"], "| 2xFund:", f["adverse_funding_2x"])
        if f["oi_extra_lag_60m"] is not None:
            print("  OI+60m:", f["oi_extra_lag_60m"])
        print("  ExMaj:", {k: v for k, v in f["ex_majors_21alt"].items() if k != "long_vs_short_legs"})
        print("  Phase18:", f["phase_invariance_18"])
        for pm, pv in f["permutations"].items():
            print(f"  Perm({pm:8s}): obs={pv['obs_net_pct']:+.1f}%/{pv['obs_net_R']:+.1f}R null={pv['null_net_pct_mean']:+.1f}%/{pv['null_net_R_mean']:+.1f}R p_pct={pv['p_value_net_pct']:.4f} p_R={pv['p_value_net_R']:.4f} z_R={pv['z_net_R']:+.2f}")

    print("\n=== DAILY PnL CORRELATIONS (Pearson) ===")
    for k, v in res["correlations_daily_pnl"]["pearson"].items():
        print(f"  {k:8s}: {v}")
    print("\n=== PORTFOLIO DIVERSIFICATION ===")
    for k, v in res["portfolio_diversification"].items():
        print(f"  {k:24s}: {v}")


if __name__ == "__main__":
    main()
