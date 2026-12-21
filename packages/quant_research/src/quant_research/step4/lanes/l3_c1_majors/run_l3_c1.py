"""L3 / MEGA COOK Payoff Engineering & Evaluation Suite for Finalist C1 (FAM-10).

Runs 4 pre-registered L3 trials strictly on tier='discovery' (2022-01..2024-12, 2021-12 warmup):
- T19: C1_T19_NET3_FLOW_BASIS_OI  (T15 + T16 + T03 netted, inverse-vol, fixed holds)
- T20: C1_T20_NET4_FULL_ORTHO     (T15 + T12 + T16 + T03 netted, inverse-vol, fixed holds)
- T21: C1_T21_NET3_OIFREE         (T15 + T12 + T16 netted, zero OI dependency, fixed holds)
- T22: C1_T22_PAYOFF_ENG          (Best of T19..T21 + causal 3.5x-vol SL, 3.0x-vol trail, +72h right-tail ext <=336h)

All simulation & stress via quant_research.step4.lanes.common.l3_simulator.
Compute wrapped in tier1_light_slot(requested_workers=2, timeout_s=360.0) + pinned_thread_env(1).
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pandas as pd
from quant_research.step4.compute_gate import pinned_thread_env, tier1_light_slot
from quant_research.step4.dev_loader import load_dev_dataset, load_funding, load_open_interest
from quant_research.step4.lanes.common.eval_harness import (
    HOUR_MS,
    FundingLedger,
    build_funding_ledger,
)
from quant_research.step4.lanes.common.l3_simulator import (
    L3SimulationResult,
    block_bootstrap_tail_ci,
    compute_deflated_sharpe_ratio,
    compute_mtm_diagnostics,
    estimate_effective_trials_meff,
    run_collision_invariance_2x2,
    run_cost_and_funding_stress_suite,
    simulate_l3_portfolio,
)
from quant_research.step4.lanes.l3_c1_majors.policy import (
    MAJORS,
    C1PolicyConfig,
    build_netted_intents_for_symbol,
)

EVIDENCE_DIR = Path("/root/workspace/quant/evidence/PKG-STEP4-L3-C1-MAJORS")
BREADTH_PATH = Path("/root/workspace/quant/evidence/PKG-STEP4-COMMON/breadth_24sym_discovery_1h.parquet")
EVAL_START_MS = int(pd.Timestamp("2022-01-01T00:00:00Z").value // 10**6)
EVAL_END_MS = int(pd.Timestamp("2025-01-01T00:00:00Z").value // 10**6)
ZERO_FEE_START_MS = int(pd.Timestamp("2022-07-08T00:00:00Z").value // 10**6)
ZERO_FEE_END_MS = int(pd.Timestamp("2023-03-22T00:00:00Z").value // 10**6)
ACCOUNT_EQUITY_USDT = 500.0
CONSERVATIVE_GLOBAL_TRIALS = 28


def _load_discovery_inputs() -> tuple[dict[str, dict[str, pd.DataFrame]], dict[str, FundingLedger], pd.DataFrame]:
    """Load strictly tier='discovery' raw 5m streams, funding ledgers, and 24-sym PIT breadth."""
    raw: dict[str, dict[str, pd.DataFrame]] = {}
    ledgers: dict[str, FundingLedger] = {}
    perp_cols = [
        "open_ms", "close_ms", "available_ms", "open", "high", "low", "close",
        "volume", "quote_volume", "taker_buy_quote_volume", "taker_sell_quote_volume",
    ]
    spot_cols = [
        "open_ms", "close_ms", "available_ms", "open", "high", "low", "close",
        "quote_volume", "taker_buy_quote_volume", "taker_sell_quote_volume",
    ]
    with tier1_light_slot(requested_workers=2, timeout_s=360.0), pinned_thread_env(1):
        breadth_1h = pd.read_parquet(BREADTH_PATH)
        for sym in MAJORS:
            p5 = load_dev_dataset(sym, "klines", market_type="perp", frame="5m", tier="discovery", columns=perp_cols)
            s5 = load_dev_dataset(sym, "klines", market_type="spot", frame="5m", tier="discovery", columns=spot_cols)
            pr5 = load_dev_dataset(sym, "premium_klines", market_type="perp", frame="5m", tier="discovery", columns=["open_ms", "close_ms", "available_ms", "close"])
            mk5 = load_dev_dataset(sym, "mark_klines", market_type="perp", frame="5m", tier="discovery", columns=["open_ms", "close"])
            oi5 = load_open_interest(sym, tier="discovery", columns=["create_time_ms", "available_ms", "sum_open_interest", "count_long_short_ratio"])
            fd = load_funding(sym, tier="discovery")
            ledgers[sym] = FundingLedger(build_funding_ledger(fd, mk5, max_mark_stale_ms=600_000))
            raw[sym] = {"perp_5m": p5, "spot_5m": s5, "prem_5m": pr5, "oi_5m": oi5}
    return raw, ledgers, breadth_1h


def _build_portfolio_inputs(
    cfg: C1PolicyConfig,
    raw: dict[str, dict[str, pd.DataFrame]],
    breadth_1h: pd.DataFrame,
    *,
    extra_oi_latency_ms: int = 0,
) -> tuple[dict[str, pd.DataFrame], pd.DataFrame, dict[str, Any]]:
    bars_by_sym: dict[str, pd.DataFrame] = {}
    intents_list: list[pd.DataFrame] = []
    netting_stats: dict[str, Any] = {"cancelled_hours_by_sym": {}, "total_cancelled_hours": 0}
    for sym in MAJORS:
        b1h, st_df, ints = build_netted_intents_for_symbol(
            sym,
            raw[sym]["perp_5m"],
            raw[sym]["spot_5m"],
            raw[sym]["prem_5m"],
            oi_5m=raw[sym]["oi_5m"] if "T03" in cfg.sleeves else None,
            breadth_1h=breadth_1h if "T12" in cfg.sleeves else None,
            cfg=cfg,
            eval_start_ms=EVAL_START_MS,
            extra_oi_latency_ms=extra_oi_latency_ms,
        )
        bars_by_sym[sym] = b1h
        intents_list.append(ints)
        ch = int(st_df.attrs.get("n_cancelled_hours", 0))
        netting_stats["cancelled_hours_by_sym"][sym] = ch
        netting_stats["total_cancelled_hours"] += ch

    all_intents = pd.concat(intents_list, ignore_index=True) if intents_list else pd.DataFrame()
    return bars_by_sym, all_intents, netting_stats


def _slice_eval_mtm(res: L3SimulationResult) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, Any]]:
    """Restrict hourly MTM to 2022-01-01..2024-12-31 so 2021-12 warmup does not dilute Sharpe/DD."""
    hm = res.hourly_mtm
    if hm.empty:
        return hm, res.sleeve_mtm, res.metrics
    mask = (hm["open_ms"] >= EVAL_START_MS) & (hm["open_ms"] < EVAL_END_MS)
    hm_eval = hm.loc[mask].reset_index(drop=True)
    sm_eval = res.sleeve_mtm.loc[mask].reset_index(drop=True)
    # Rebase equity_usdt on eval window for clean inspection
    hm_eval["equity_usdt"] = ACCOUNT_EQUITY_USDT + hm_eval["bar_pnl_usdt"].cumsum()
    diag = compute_mtm_diagnostics(hm_eval, sm_eval, account_equity_usdt=ACCOUNT_EQUITY_USDT)
    diag["trades"] = len(res.trades)
    return hm_eval, sm_eval, diag


def _trade_attribution(trades_df: pd.DataFrame) -> dict[str, Any]:
    if trades_df.empty:
        return {"trades": 0}
    n = len(trades_df)
    wr = float((trades_df["net_pnl_usdt"] > 0.0).mean())
    gross_on_notional = trades_df["gross_pnl_usdt"] / trades_df["notional_usdt"]
    be_bp = float((gross_on_notional.sum() / (2.0 * n)) * 10_000.0)
    win_r = trades_df.loc[trades_df["net_R"] > 0.0, "net_R"]
    loss_r = trades_df.loc[trades_df["net_R"] < 0.0, "net_R"]
    payoff = float(win_r.mean() / abs(loss_r.mean())) if len(win_r) > 0 and len(loss_r) > 0 else None

    ls = {}
    for lbl, s in (("long", 1), ("short", -1)):
        sub = trades_df.loc[trades_df["side"] == s]
        ls[lbl] = {
            "trades": len(sub),
            "net_pct": round(float(sub["net_pct_on_equity"].sum() * 100.0), 2),
            "net_R": round(float(sub["net_R"].sum()), 2),
            "win_rate_pct": round(float((sub["net_pnl_usdt"] > 0.0).mean() * 100.0), 1) if len(sub) else 0.0,
        }

    by_sym = {}
    for sym in MAJORS:
        sub = trades_df.loc[trades_df["symbol"] == sym]
        by_sym[sym] = {
            "trades": len(sub),
            "net_pct": round(float(sub["net_pct_on_equity"].sum() * 100.0), 2),
            "net_R": round(float(sub["net_R"].sum()), 2),
            "win_rate_pct": round(float((sub["net_pnl_usdt"] > 0.0).mean() * 100.0), 1) if len(sub) else 0.0,
        }

    # BTC zero-fee promo split (2022-07-08..2023-03-22)
    btc_t = trades_df.loc[trades_df["symbol"] == "BTCUSDT"]
    in_zf = (btc_t["entry_ms"] >= ZERO_FEE_START_MS) & (btc_t["entry_ms"] <= ZERO_FEE_END_MS)
    btc_zf = {
        "btc_in_zf_trades": int(in_zf.sum()),
        "btc_in_zf_net_pct": round(float(btc_t.loc[in_zf, "net_pct_on_equity"].sum() * 100.0), 2),
        "btc_in_zf_net_R": round(float(btc_t.loc[in_zf, "net_R"].sum()), 2),
        "btc_ex_zf_trades": int((~in_zf).sum()),
        "btc_ex_zf_net_pct": round(float(btc_t.loc[~in_zf, "net_pct_on_equity"].sum() * 100.0), 2),
        "btc_ex_zf_net_R": round(float(btc_t.loc[~in_zf, "net_R"].sum()), 2),
        "port_ex_btc_zf_net_pct": round(float((trades_df["net_pct_on_equity"].sum() - btc_t.loc[in_zf, "net_pct_on_equity"].sum()) * 100.0), 2),
        "port_ex_btc_zf_net_R": round(float(trades_df["net_R"].sum() - btc_t.loc[in_zf, "net_R"].sum()), 2),
    }

    exits = {str(k): int(v) for k, v in trades_df["exit_reason"].value_counts().to_dict().items()}
    return {
        "trades": n,
        "win_rate_pct": round(wr * 100.0, 2),
        "payoff_ratio": round(payoff, 3) if payoff is not None else None,
        "breakeven_bp_per_side": round(be_bp, 2),
        "median_hold_h": round(float(trades_df["hold_h"].median()), 1),
        "max_hold_h": round(float(trades_df["hold_h"].max()), 1),
        "funding_pct_on_equity": round(float(trades_df["funding_usdt"].sum() / ACCOUNT_EQUITY_USDT * 100.0), 2),
        "cost_pct_on_equity": round(float(trades_df["cost_usdt"].sum() / ACCOUNT_EQUITY_USDT * 100.0), 2),
        "long_vs_short": ls,
        "by_symbol": by_sym,
        "exit_reasons": exits,
        "btc_zero_fee_audit": btc_zf,
    }


def _evaluate_l3_trial(
    trial_id: str,
    cfg: C1PolicyConfig,
    raw: dict[str, dict[str, pd.DataFrame]],
    ledgers: dict[str, FundingLedger],
    breadth_1h: pd.DataFrame,
) -> tuple[dict[str, Any], pd.Series]:
    bars_by_sym, intents_df, net_stats = _build_portfolio_inputs(cfg, raw, breadth_1h, extra_oi_latency_ms=0)

    sim_kw_500 = {
        "funding_by_symbol": ledgers,
        "account_equity_usdt": ACCOUNT_EQUITY_USDT,
        "base_notional_usdt": ACCOUNT_EQUITY_USDT,
        "cost_bp_per_side": 10.0,
        "adverse_funding_mult": 1.0,
        "max_hold_ms": 504 * HOUR_MS,
        "max_concurrent_legs": 3,
        "tie_break_mode": "priority_desc",
        "intrabar_order": "adverse_first",
        "sizing_mode": "vol_target",
        "target_daily_vol_pct": cfg.target_daily_vol_pct,
        "vol_lookback_bars": 168,
        "vol_floor_pct": 0.002,
        "max_leg_leverage": cfg.max_leg_leverage,
        "max_gross_leverage": cfg.max_gross_leverage,
        "max_margin_leverage": 5.0,
        "feasible_500_mode": True,
    }

    res_500 = simulate_l3_portfolio(bars_by_sym, intents_df, **sim_kw_500)
    hm_eval, _sm_eval, diag = _slice_eval_mtm(res_500)

    # Also run continuous (unrounded) mode to measure exact 500 USDT rounding friction
    sim_kw_cont = {**sim_kw_500, "feasible_500_mode": False}
    res_cont = simulate_l3_portfolio(bars_by_sym, intents_df, **sim_kw_cont)
    _, _, diag_cont = _slice_eval_mtm(res_cont)

    # Persist hourly MTM parquet & CSV + trades CSV
    hm_eval.to_parquet(EVIDENCE_DIR / f"{trial_id}_hourly_mtm.parquet", index=False)
    hm_eval.to_csv(EVIDENCE_DIR / f"{trial_id}_hourly_mtm.csv", index=False)
    if not res_500.trades.empty:
        res_500.trades.to_csv(EVIDENCE_DIR / f"{trial_id}_trades.csv", index=False)

    # Daily returns series for DSR & M_eff
    ts_utc = pd.to_datetime(hm_eval["close_ms"].to_numpy(dtype="int64"), unit="ms", utc=True)
    daily_pct = pd.Series(hm_eval["bar_pct"].to_numpy(dtype="float64"), index=ts_utc).resample("1D").sum()
    daily_r = pd.Series(hm_eval["bar_R"].to_numpy(dtype="float64"), index=ts_utc).resample("1D").sum()
    d_skew = float(daily_pct.skew())
    d_ex_kurt = float(daily_pct.kurt())  # pandas .kurt() is excess kurtosis

    # Stress suite (10/15/20 bp/s x 1x/2x adverse funding) under 500 USDT feasible mode
    stress_kw = {k: v for k, v in sim_kw_500.items() if k not in ("cost_bp_per_side", "adverse_funding_mult")}
    stress_grid = run_cost_and_funding_stress_suite(
        bars_by_sym, intents_df, cost_bps=(10.0, 15.0, 20.0), funding_mults=(1.0, 2.0), **stress_kw
    )

    # +60m extra OI latency stress (if T03 enabled)
    oi_lat_60m = None
    if "T03" in cfg.sleeves:
        b_lat, i_lat, _ = _build_portfolio_inputs(cfg, raw, breadth_1h, extra_oi_latency_ms=3_600_000)
        r_lat = simulate_l3_portfolio(b_lat, i_lat, **sim_kw_500)
        _, _, d_lat = _slice_eval_mtm(r_lat)
        oi_lat_60m = {
            "trades": len(r_lat.trades),
            "net_pct": round(d_lat["net_pct"] * 100.0, 2),
            "net_R": round(d_lat["net_R"], 2),
            "R_over_DD": round(d_lat["R_over_DD"], 2) if d_lat["R_over_DD"] is not None else None,
            "max_dd_pct": round(d_lat["max_dd_pct"] * 100.0, 2),
            "sharpe_daily_ann": round(d_lat["sharpe_daily_ann"], 2),
        }

    # 2x2 Collision invariance (tie-break x intrabar order)
    coll_kw = {k: v for k, v in sim_kw_500.items() if k not in ("tie_break_mode", "intrabar_order")}
    collision_2x2 = run_collision_invariance_2x2(
        bars_by_sym, intents_df, tie_break_pair=("symbol_asc", "symbol_desc"), **coll_kw
    )

    # Moving-block bootstrap lower-tail 5th / 10th pct CI (168h blocks, 1000 resamples) on eval hourly returns
    boot_pct = block_bootstrap_tail_ci(hm_eval["bar_pct"].to_numpy(dtype="float64"), block_size=168, n_boot=1000, seed=42)
    boot_r = block_bootstrap_tail_ci(hm_eval["bar_R"].to_numpy(dtype="float64"), block_size=168, n_boot=1000, seed=42)

    # Deflated Sharpe Ratio (Bailey & Lopez de Prado 2014) with conservative N_trials=28
    dsr_28 = compute_deflated_sharpe_ratio(
        diag["sharpe_daily_ann"],
        n_obs=len(daily_pct),
        n_trials=CONSERVATIVE_GLOBAL_TRIALS,
        skew=d_skew,
        excess_kurtosis=d_ex_kurt,
        annualization_factor=365.0,
    )

    avg_gross_lev = float(hm_eval["gross_notional_usdt"].mean() / ACCOUNT_EQUITY_USDT)
    max_gross_lev = float(hm_eval["gross_notional_usdt"].max() / ACCOUNT_EQUITY_USDT)
    avg_legs = float(hm_eval["concurrent_legs"].mean())

    summary = {
        "trial_id": trial_id,
        "config": {
            "name": cfg.name,
            "sleeves": list(cfg.sleeves),
            "target_daily_vol_pct": cfg.target_daily_vol_pct,
            "max_leg_leverage": cfg.max_leg_leverage,
            "max_gross_leverage": cfg.max_gross_leverage,
            "use_right_tail_ext": cfg.use_right_tail_ext,
            "stop_loss_vol_mult": cfg.stop_loss_vol_mult,
            "trailing_stop_vol_mult": cfg.trailing_stop_vol_mult,
            "ext_max_hold_h": cfg.ext_max_hold_h if cfg.use_right_tail_ext else None,
        },
        "netting_stats": net_stats,
        "mtm_metrics_500_feasible": {
            "hours": diag["hours"],
            "net_pct": round(diag["net_pct"] * 100.0, 2),
            "net_R": round(diag["net_R"], 2),
            "R_over_DD": round(diag["R_over_DD"], 2) if diag["R_over_DD"] is not None else None,
            "net_over_DD": round(diag["net_over_dd"], 2) if diag["net_over_dd"] is not None else None,
            "max_dd_pct": round(diag["max_dd_pct"] * 100.0, 2),
            "max_dd_R": round(diag["max_dd_R"], 2),
            "sharpe_daily_ann": round(diag["sharpe_daily_ann"], 2),
            "sortino_daily_ann": round(diag["sortino_daily_ann"], 2),
            "sharpe_hourly_ann": round(diag["sharpe_hourly_ann"], 2),
            "sortino_hourly_ann": round(diag["sortino_hourly_ann"], 2),
            "worst_30d_rolling_dd_pct": round(diag["worst_30d_rolling_dd_pct"] * 100.0, 2),
            "worst_90d_rolling_dd_pct": round(diag["worst_90d_rolling_dd_pct"] * 100.0, 2),
            "avg_gross_leverage": round(avg_gross_lev, 3),
            "max_gross_leverage": round(max_gross_lev, 3),
            "avg_concurrent_legs": round(avg_legs, 2),
            "by_year": {
                yr: {
                    "net_pct": round(v["net_pct"] * 100.0, 2),
                    "net_R": round(v["net_R"], 2),
                    "max_dd_pct": round(v["max_dd_pct"] * 100.0, 2),
                    "sharpe_daily_ann": round(v["sharpe_daily_ann"], 2),
                }
                for yr, v in diag["by_year"].items()
                if yr in ("2022", "2023", "2024")
            },
            "co_drawdown_matrix": {
                k: {k2: round(v2, 3) for k2, v2 in v.items()}
                for k, v in diag["co_drawdown_matrix"].items()
            },
        },
        "continuous_unrounded_ref": {
            "net_pct": round(diag_cont["net_pct"] * 100.0, 2),
            "net_R": round(diag_cont["net_R"], 2),
            "R_over_DD": round(diag_cont["R_over_DD"], 2) if diag_cont["R_over_DD"] is not None else None,
            "max_dd_pct": round(diag_cont["max_dd_pct"] * 100.0, 2),
            "sharpe_daily_ann": round(diag_cont["sharpe_daily_ann"], 2),
        },
        "trade_attribution": _trade_attribution(res_500.trades),
        "feasibility_500_usdt": {
            **res_500.feasibility,
            "skipped_rate_pct": round(
                100.0 * res_500.feasibility["n_orders_skipped"] / max(1, res_500.feasibility["n_orders_submitted"]), 2
            ),
            "clipped_rate_pct": round(
                100.0 * res_500.feasibility["n_orders_clipped"] / max(1, res_500.feasibility["n_orders_filled"]), 2
            ),
        },
        "stress_cost_funding": {
            k: {
                "trades": v["trades"],
                "net_pct": round(v["net_pct"] * 100.0, 2),
                "net_R": round(v["net_R"], 2),
                "R_over_DD": round(v["R_over_DD"], 2) if v["R_over_DD"] is not None else None,
                "max_dd_pct": round(v["max_dd_pct"] * 100.0, 2),
                "sharpe_daily_ann": round(v["sharpe_daily_ann"], 2),
                "liquidation_breached": v["liquidation_breached"],
            }
            for k, v in stress_grid.items()
        },
        "stress_oi_latency_60m": oi_lat_60m,
        "collision_invariance_2x2": {
            "delta_net_pct": round(collision_2x2["delta_net_pct"] * 100.0, 3),
            "delta_r_over_dd": round(collision_2x2["delta_r_over_dd"], 3),
            "relative_spread_pct": round(collision_2x2["relative_spread_pct"] * 100.0, 3),
            "all_cells_positive": collision_2x2["all_cells_positive"],
            "sign_invariant": collision_2x2["sign_invariant"],
            "cells": {
                k: {
                    "net_pct": round(v["net_pct"] * 100.0, 2),
                    "R_over_DD": round(v["R_over_DD"], 2) if v["R_over_DD"] is not None else None,
                    "max_dd_pct": round(v["max_dd_pct"] * 100.0, 2),
                }
                for k, v in collision_2x2["cells"].items()
            },
        },
        "block_bootstrap_168h": {
            "n_boot": boot_pct["n_boot"],
            "p5_net_pct": round(boot_pct["lower_tail_5_net_pct"] * 100.0, 2),
            "p10_net_pct": round(boot_pct["lower_tail_10_net_pct"] * 100.0, 2),
            "p50_net_pct": round(boot_pct["net_pct_quantiles"]["p50"] * 100.0, 2),
            "prob_net_positive": round(boot_pct["prob_net_pct_positive"], 4),
            "p5_R_over_DD": round(boot_r["lower_tail_5_r_over_dd"], 2),
            "p10_R_over_DD": round(boot_r["lower_tail_10_r_over_dd"], 2),
            "p50_R_over_DD": round(boot_r["r_over_dd_quantiles"]["p50"], 2),
        },
        "dsr_N28_daily": {
            "dsr": round(dsr_28["dsr"], 4),
            "z_stat": round(dsr_28["z_stat"], 2),
            "observed_sr_ann": round(dsr_28["observed_sr_annualized"], 2),
            "sr_star_ann": round(dsr_28["sr_star_annualized"], 2),
            "skew": round(d_skew, 3),
            "excess_kurtosis": round(d_ex_kurt, 3),
            "n_days": len(daily_pct),
            "n_trials": CONSERVATIVE_GLOBAL_TRIALS,
        },
    }
    return summary, daily_r


def run_all_l3_c1() -> dict[str, Any]:
    t0 = time.time()
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    raw, ledgers, breadth_1h = _load_discovery_inputs()

    configs_base: dict[str, C1PolicyConfig] = {
        "T19": C1PolicyConfig(name="C1_T19_NET3_FLOW_BASIS_OI", sleeves=("T15", "T16", "T03")),
        "T20": C1PolicyConfig(name="C1_T20_NET4_FULL_ORTHO", sleeves=("T15", "T12", "T16", "T03")),
        "T21": C1PolicyConfig(name="C1_T21_NET3_OIFREE", sleeves=("T15", "T12", "T16")),
    }

    results: dict[str, Any] = {}
    daily_r_map: dict[str, pd.Series] = {}

    for tid, cfg in configs_base.items():
        res, dr = _evaluate_l3_trial(tid, cfg, raw, ledgers, breadth_1h)
        results[tid] = res
        daily_r_map[tid] = dr

    # Select best base architecture among T19..T21 by hourly MTM R/DD for T22 Payoff Engineering!
    best_base_tid = max(
        ("T19", "T20", "T21"),
        key=lambda k: results[k]["mtm_metrics_500_feasible"]["R_over_DD"] or -999.0,
    )
    best_cfg = configs_base[best_base_tid]
    cfg_t22 = C1PolicyConfig(
        name=f"C1_T22_PAYOFF_ENG_ON_{best_base_tid}",
        sleeves=best_cfg.sleeves,
        target_daily_vol_pct=best_cfg.target_daily_vol_pct,
        max_leg_leverage=best_cfg.max_leg_leverage,
        max_gross_leverage=best_cfg.max_gross_leverage,
        use_right_tail_ext=True,
        ext_profit_vol_mult=1.0,
        ext_step_h=72,
        ext_max_hold_h=336,
        stop_loss_vol_mult=3.5,
        trailing_stop_vol_mult=3.0,
    )
    res_t22, dr_t22 = _evaluate_l3_trial("T22", cfg_t22, raw, ledgers, breadth_1h)
    res_t22["base_trial_upgraded"] = best_base_tid
    results["T22"] = res_t22
    daily_r_map["T22"] = dr_t22

    # Compute M_eff across the 4 L3 C1 trial return streams
    df_dr = pd.DataFrame(daily_r_map)
    meff = estimate_effective_trials_meff(df_dr)

    # Decide T22 verdict objectively: keep T22 ONLY if it improves MTM R/DD, p5 bootstrap R/DD, AND passes 2x2 collision!
    b_m = results[best_base_tid]["mtm_metrics_500_feasible"]
    b_boot = results[best_base_tid]["block_bootstrap_168h"]
    t22_m = res_t22["mtm_metrics_500_feasible"]
    t22_boot = res_t22["block_bootstrap_168h"]
    t22_coll = res_t22["collision_invariance_2x2"]
    t22_beats_base = bool(
        (t22_m["R_over_DD"] or 0.0) > (b_m["R_over_DD"] or 0.0)
        and t22_boot["p5_R_over_DD"] >= b_boot["p5_R_over_DD"]
        and t22_coll["all_cells_positive"]
        and t22_coll["relative_spread_pct"] < 15.0
    )

    payload = {
        "lane": "FAM-10 / L3-C1-MAJORS-MULTI",
        "tier": "discovery",
        "eval_window": "2022-01-01..2024-12-31 (2021-12 warmup)",
        "trials_used": ["T19", "T20", "T21", "T22"],
        "best_base_trial": best_base_tid,
        "t22_beats_base_gate": t22_beats_base,
        "m_eff_l3_c1": {k: round(v, 3) if isinstance(v, float) else v for k, v in meff.items()},
        "elapsed_s": round(time.time() - t0, 1),
        "trials": results,
    }
    (EVIDENCE_DIR / "l3_c1_results.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def _print_summary(payload: dict[str, Any]) -> None:
    print(f"\n=== FAM-10 / L3-C1-MAJORS-MULTI COMPLETE ({payload['elapsed_s']}s) ===")
    print(f"Best base: {payload['best_base_trial']} | T22 beats base: {payload['t22_beats_base_gate']} | M_eff(4 L3 trials): {payload['m_eff_l3_c1']}")
    hdr = f"{'Trial':5s} {'Name':28s} {'Tr':>4s} {'Net%':>7s} {'NetR':>6s} {'R/DD':>5s} {'MDD%':>5s} {'W90d%':>5s} {'ShD':>4s} {'SoD':>4s} {'BEbp':>5s} {'DSR28':>6s} {'p5%':>6s} {'p5RDD':>5s} {'Skip%':>5s} {'MaxLv':>5s} {'22/23/24 Net%':>19s}"
    print(hdr)
    for tid in ("T19", "T20", "T21", "T22"):
        r = payload["trials"][tid]
        m = r["mtm_metrics_500_feasible"]
        ta = r["trade_attribution"]
        f = r["feasibility_500_usdt"]
        b = r["block_bootstrap_168h"]
        d = r["dsr_N28_daily"]
        by = m["by_year"]
        ys = f"{by['2022']['net_pct']:+.0f}/{by['2023']['net_pct']:+.0f}/{by['2024']['net_pct']:+.0f}"
        print(
            f"{tid:5s} {r['config']['name']:28s} {ta['trades']:4d} {m['net_pct']:+7.1f} {m['net_R']:+6.1f} "
            f"{m['R_over_DD']:5.2f} {m['max_dd_pct']:5.1f} {m['worst_90d_rolling_dd_pct']:5.1f} "
            f"{m['sharpe_daily_ann']:4.2f} {m['sortino_daily_ann']:4.2f} {ta['breakeven_bp_per_side']:5.1f} "
            f"{d['dsr']:6.4f} {b['p5_net_pct']:+6.1f} {b['p5_R_over_DD']:5.2f} {f['skipped_rate_pct']:5.1f} "
            f"{f['peak_gross_leverage']:5.2f} {ys:>19s}"
        )
        print(f"  500-Feas: filled={f['n_orders_filled']}/{f['n_orders_submitted']} skip={f['skip_reasons']} liq={f['liquidation_breached']} minEq=${f['min_equity_usdt']:.1f} peakMargin={f['peak_margin_usage_pct']*100:.1f}%")
        print(f"  Stress: 15bp/1x={r['stress_cost_funding']['cost_15bp_fund_1x']['net_pct']:+.1f}%(R/DD={r['stress_cost_funding']['cost_15bp_fund_1x']['R_over_DD']}) | 20bp/1x={r['stress_cost_funding']['cost_20bp_fund_1x']['net_pct']:+.1f}%(R/DD={r['stress_cost_funding']['cost_20bp_fund_1x']['R_over_DD']}) | 10bp/2xF={r['stress_cost_funding']['cost_10bp_fund_2x']['net_pct']:+.1f}%(R/DD={r['stress_cost_funding']['cost_10bp_fund_2x']['R_over_DD']}) | OI+60m={r['stress_oi_latency_60m']}")
        print(f"  2x2 Coll: dNet={r['collision_invariance_2x2']['delta_net_pct']:.2f}% relSpr={r['collision_invariance_2x2']['relative_spread_pct']:.2f}% | BTC_exZF={ta['btc_zero_fee_audit']} | L/S={ta['long_vs_short']}")


if __name__ == "__main__":
    out = run_all_l3_c1()
    _print_summary(out)
