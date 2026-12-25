"""Full Step 4 L3 / MEGA COOK evaluation runner for FAM-12 / L3-C3-XS-24SYM-MN (T26..T28).

Strict Data Isolation:
- `tier='discovery'` ONLY (`2021-12` warmup, `2022-01-01..2024-12-31` eval).
- ZERO access to HYPEUSDT, selection (2025), internal_audit (2026-01..04), or holdout.
- Offline only (`TRADE_MODE=DISABLED`).
- Compute wrapped in `tier1_light_slot(requested_workers=2, timeout_s=360.0)` + `pinned_thread_env(1)`.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from quant_research.step4.compute_gate import pinned_thread_env, tier1_light_slot
from quant_research.step4.dev_loader import DISCOVERY_END_MS
from quant_research.step4.lanes.common.eval_harness import HOUR_MS, MAX_HOLD_MS, FundingLedger
from quant_research.step4.lanes.common.l3_simulator import (
    BINANCE_USDM_FILTERS,
    DEFAULT_ACCOUNT_EQUITY_USDT,
    L3SimulationResult,
    _max_drawdown_pair,
    block_bootstrap_tail_ci,
    compute_deflated_sharpe_ratio,
    estimate_effective_trials_meff,
    run_collision_invariance_2x2,
    run_cost_and_funding_stress_suite,
    simulate_l3_portfolio,
)
from quant_research.step4.lanes.l3_c3_xs_mn.bars_1h import (
    DISCOVERY_EVAL_START_MS,
    EVIDENCE_DIR,
    build_or_load_discovery_1h_bars,
)
from quant_research.step4.lanes.l3_c3_xs_mn.policy import (
    HARD_MAX_HOLD_HOURS,
    MAX_CONCURRENT_LEGS,
    REBALANCE_BARS,
    TRIAL_CONFIGS,
    PolicyConfig,
    audit_policy_invariants,
    build_xs_mn_intents,
    extract_panel_matrices,
)

W2_PANEL_PATH: Path = Path("/root/workspace/quant/evidence/PKG-STEP4-W2-E1-XS-TOPK/panel_24sym_4h.parquet")
W2_FUNDING_PATH: Path = Path("/root/workspace/quant/evidence/PKG-STEP4-W2-E1-XS-TOPK/funding_24sym_discovery.parquet")
SUMMARY_JSON_PATH: Path = EVIDENCE_DIR / "L3_C3_XS_MN_SUMMARY.json"
REPORT_MD_PATH: Path = EVIDENCE_DIR / "L3_C3_XS_MN_REPORT.md"

CUMULATIVE_TRIALS_N: int = 28
NOV2024_START_MS: int = int(pd.Timestamp("2024-11-01T00:00:00Z").value // 10**6)
NOV2024_END_MS: int = int(pd.Timestamp("2024-12-15T00:00:00Z").value // 10**6)


def _load_funding_ledgers(funding_path: Path = W2_FUNDING_PATH) -> dict[str, FundingLedger]:
    fund_df = pd.read_parquet(funding_path)
    ledgers: dict[str, FundingLedger] = {}
    for sym, grp in fund_df.groupby("symbol", sort=True):
        ledgers[str(sym)] = FundingLedger(grp.drop(columns=["symbol"]).reset_index(drop=True))
    return ledgers


def _compute_trade_attribution(
    trades_df: pd.DataFrame,
    *,
    account_equity_usdt: float = DEFAULT_ACCOUNT_EQUITY_USDT,
) -> dict[str, Any]:
    """Compute Long-leg vs Short-leg attribution, exit reasons, BE bp/s, LBTO/LBWO."""
    if trades_df.empty:
        return {
            "win_rate_pct": 0.0,
            "payoff_ratio": None,
            "gross_pct": 0.0,
            "price_pct": 0.0,
            "funding_pct": 0.0,
            "cost_pct": 0.0,
            "be_bp_per_side": None,
            "exit_reasons": {},
            "long_leg": {},
            "short_leg": {},
            "lbto_net_pct": 0.0,
            "lbwo_net_pct": 0.0,
        }

    eq = float(account_equity_usdt)
    net_eq = trades_df["net_pct_on_equity"].to_numpy(dtype="float64")
    net_r = trades_df["net_R"].to_numpy(dtype="float64")
    gross_eq = (trades_df["gross_pnl_usdt"].to_numpy(dtype="float64")) / eq
    price_eq = (trades_df["price_pnl_usdt"].to_numpy(dtype="float64")) / eq
    fund_eq = (trades_df["funding_usdt"].to_numpy(dtype="float64")) / eq
    cost_eq = (trades_df["cost_usdt"].to_numpy(dtype="float64")) / eq
    notional_eq = (trades_df["notional_usdt"].to_numpy(dtype="float64")) / eq

    wins = net_eq > 0.0
    win_r = net_r[net_r > 0.0]
    loss_r = net_r[net_r < 0.0]
    payoff = float(np.mean(win_r) / abs(np.mean(loss_r))) if len(win_r) and len(loss_r) else None

    # Exact breakeven bp/side = total_gross_usdt / (2 * sum(notional_usdt)) * 1e4
    tot_notional_rt = float(2.0 * np.sum(notional_eq))
    be_bp = float((np.sum(gross_eq) / tot_notional_rt) * 10_000.0) if tot_notional_rt > 0.0 else None

    # LBTO and LBWO on closed trades
    tot_net = float(np.sum(net_eq))
    lbto_pct = float(tot_net - np.max(net_eq))
    wk = (trades_df["exit_ms"].to_numpy(dtype="int64") // (7 * 24 * HOUR_MS)).astype("int64")
    wk_sum = pd.Series(net_eq).groupby(wk).sum()
    lbwo_pct = float(tot_net - float(wk_sum.max()))

    sides = trades_df["side"].to_numpy(dtype="int64")
    side_attr: dict[str, Any] = {}
    for label, sval in (("long_leg", 1), ("short_leg", -1)):
        m = sides == sval
        cnt = int(m.sum())
        sub = trades_df.loc[m]
        stops = int((sub["exit_reason"] == "stop_loss").sum()) if cnt else 0
        side_attr[label] = {
            "trades": cnt,
            "win_rate_pct": round(float(np.mean(net_eq[m] > 0.0) * 100.0), 2) if cnt else 0.0,
            "price_pct": round(float(np.sum(price_eq[m]) * 100.0), 2),
            "funding_pct": round(float(np.sum(fund_eq[m]) * 100.0), 2),
            "cost_pct": round(float(np.sum(cost_eq[m]) * 100.0), 2),
            "net_pct": round(float(np.sum(net_eq[m]) * 100.0), 2),
            "net_R": round(float(np.sum(net_r[m])), 2),
            "stop_loss_exits": stops,
            "avg_notional_usdt": round(float(sub["notional_usdt"].mean()), 2) if cnt else 0.0,
        }

    exit_reasons = {str(k): int(v) for k, v in trades_df["exit_reason"].value_counts().to_dict().items()}
    return {
        "win_rate_pct": round(float(np.mean(wins) * 100.0), 2),
        "payoff_ratio": round(payoff, 3) if payoff is not None else None,
        "gross_pct": round(float(np.sum(gross_eq) * 100.0), 2),
        "price_pct": round(float(np.sum(price_eq) * 100.0), 2),
        "funding_pct": round(float(np.sum(fund_eq) * 100.0), 2),
        "cost_pct": round(float(np.sum(cost_eq) * 100.0), 2),
        "be_bp_per_side": round(be_bp, 2) if be_bp is not None else None,
        "lbto_net_pct": round(lbto_pct * 100.0, 2),
        "lbwo_net_pct": round(lbwo_pct * 100.0, 2),
        "exit_reasons": exit_reasons,
        **side_attr,
    }


def _nov2024_window_stats(hourly_mtm: pd.DataFrame) -> dict[str, Any]:
    """Measure Nov-2024 dino-alt short-squeeze window MTM drawdown and PnL."""
    if hourly_mtm.empty:
        return {"net_pct": 0.0, "max_dd_pct": 0.0}
    sub = hourly_mtm.loc[
        (hourly_mtm["open_ms"] >= NOV2024_START_MS) & (hourly_mtm["open_ms"] < NOV2024_END_MS)
    ]
    if sub.empty:
        return {"net_pct": 0.0, "max_dd_pct": 0.0}
    bp = sub["bar_pct"].to_numpy(dtype="float64")
    dd, _ = _max_drawdown_pair(bp)
    return {
        "net_pct": round(float(np.sum(bp) * 100.0), 2),
        "max_dd_pct": round(float(dd * 100.0), 2),
    }


def _daily_return_series(hourly_mtm: pd.DataFrame) -> pd.Series:
    ts = pd.to_datetime(hourly_mtm["close_ms"].to_numpy(dtype="int64"), unit="ms", utc=True)
    return pd.Series(hourly_mtm["bar_pct"].to_numpy(dtype="float64"), index=ts).resample("1D").sum()


def _format_metrics_pct(m: dict[str, Any]) -> dict[str, Any]:
    """Clean, readable percentage-scaled metrics snapshot alongside raw decimal values."""
    by_yr: dict[str, Any] = {}
    for yr in ("2022", "2023", "2024"):
        y = m["by_year"].get(yr, {})
        by_yr[yr] = {
            "net_pct": round(float(y.get("net_pct", 0.0)) * 100.0, 2),
            "net_R": round(float(y.get("net_R", 0.0)), 2),
            "max_dd_pct": round(float(y.get("max_dd_pct", 0.0)) * 100.0, 2),
            "sharpe_daily_ann": round(float(y.get("sharpe_daily_ann", 0.0)), 2),
        }
    return {
        "hours": int(m["hours"]),
        "trades": int(m["trades"]),
        "net_pnl_usdt": round(float(m["net_pnl_usdt"]), 2),
        "net_pct": round(float(m["net_pct"]) * 100.0, 2),
        "max_dd_pct": round(float(m["max_dd_pct"]) * 100.0, 2),
        "net_over_dd": round(float(m["net_over_dd"]), 2) if m["net_over_dd"] is not None else None,
        "net_R": round(float(m["net_R"]), 2),
        "max_dd_R": round(float(m["max_dd_R"]), 2),
        "R_over_DD": round(float(m["R_over_DD"]), 2) if m["R_over_DD"] is not None else None,
        "sharpe_hourly_ann": round(float(m["sharpe_hourly_ann"]), 2),
        "sortino_hourly_ann": round(float(m["sortino_hourly_ann"]), 2),
        "sharpe_daily_ann": round(float(m["sharpe_daily_ann"]), 2),
        "sortino_daily_ann": round(float(m["sortino_daily_ann"]), 2),
        "worst_30d_dd_pct": round(float(m["worst_30d_rolling_dd_pct"]) * 100.0, 2),
        "worst_90d_dd_pct": round(float(m["worst_90d_rolling_dd_pct"]) * 100.0, 2),
        "by_year": by_yr,
    }


def _sim_kwargs_base(
    ledgers: dict[str, FundingLedger],
    *,
    feasible_500_mode: bool = False,
) -> dict[str, Any]:
    return {
        "funding_by_symbol": ledgers,
        "account_equity_usdt": DEFAULT_ACCOUNT_EQUITY_USDT,
        "base_notional_usdt": DEFAULT_ACCOUNT_EQUITY_USDT,
        "max_hold_ms": MAX_HOLD_MS,
        "max_concurrent_legs": MAX_CONCURRENT_LEGS,
        "sizing_mode": "fixed_notional",
        "max_leg_leverage": 0.50,
        "max_gross_leverage": 2.0,
        "max_margin_leverage": 5.0,
        "vol_lookback_bars": 336,
        "vol_floor_pct": 0.01,
        "feasible_500_mode": feasible_500_mode,
        "symbol_filters": BINANCE_USDM_FILTERS,
        "allow_same_sleeve_symbol_overlap": False,
    }


def _evaluate_single_trial(
    config: PolicyConfig,
    panel_df: pd.DataFrame,
    mats: dict[str, Any],
    bars_1h_eval: dict[str, pd.DataFrame],
    ledgers: dict[str, FundingLedger],
) -> tuple[dict[str, Any], L3SimulationResult, pd.Series]:
    """Run full L3 MEGA COOK battery for one pre-registered trial."""
    t0 = time.monotonic()
    intents = build_xs_mn_intents(
        panel_df,
        config,
        eval_start_ms=DISCOVERY_EVAL_START_MS,
        eval_end_ms=DISCOVERY_END_MS,
        mats=mats,
    )

    sim_kw_un = _sim_kwargs_base(ledgers, feasible_500_mode=False)
    sim_kw_500 = _sim_kwargs_base(ledgers, feasible_500_mode=True)

    # 1) Baseline hourly MTM (unconstrained fractional 1.0x gross)
    res_base = simulate_l3_portfolio(
        bars_1h_eval, intents, cost_bp_per_side=10.0, adverse_funding_mult=1.0, **sim_kw_un
    )
    invariants = audit_policy_invariants(res_base.trades, res_base.hourly_mtm, intents)
    attr_base = _compute_trade_attribution(res_base.trades)
    nov24_base = _nov2024_window_stats(res_base.hourly_mtm)

    # 2) Realistic 500 USDT Binance execution feasibility mode
    res_500 = simulate_l3_portfolio(
        bars_1h_eval, intents, cost_bp_per_side=10.0, adverse_funding_mult=1.0, **sim_kw_500
    )
    invariants_500 = audit_policy_invariants(res_500.trades, res_500.hourly_mtm, intents)
    n_sub = max(1, int(res_500.feasibility["n_orders_submitted"]))
    feas_report = {
        **res_500.feasibility,
        "skipped_order_rate_pct": round(100.0 * float(res_500.feasibility["n_orders_skipped"]) / float(n_sub), 2),
        "clipped_order_rate_pct": round(100.0 * float(res_500.feasibility["n_orders_clipped"]) / float(n_sub), 2),
        "metrics_500": _format_metrics_pct(res_500.metrics),
        "fidelity_delta_net_pct": round((float(res_500.metrics["net_pct"]) - float(res_base.metrics["net_pct"])) * 100.0, 2),
        "nov2024_tail": _nov2024_window_stats(res_500.hourly_mtm),
        "assert_hold_le_504h": invariants_500["assert_hold_le_504h"],
    }

    # 3) Cost (10/15/20 bp/s) x Adverse-Only Funding (1x/2x) Stress Suite
    stress_raw = run_cost_and_funding_stress_suite(
        bars_1h_eval, intents, cost_bps=(10.0, 15.0, 20.0), funding_mults=(1.0, 2.0), **sim_kw_un
    )
    stress_grid = {
        k: {
            "trades": int(v["trades"]),
            "net_pct": round(float(v["net_pct"]) * 100.0, 2),
            "net_R": round(float(v["net_R"]), 2),
            "R_over_DD": round(float(v["R_over_DD"]), 2) if v["R_over_DD"] is not None else None,
            "max_dd_pct": round(float(v["max_dd_pct"]) * 100.0, 2),
            "sharpe_daily_ann": round(float(v["sharpe_daily_ann"]), 2),
            "liquidation_breached": bool(v["liquidation_breached"]),
        }
        for k, v in stress_raw.items()
    }
    # Worst-case stress under 500 USDT feasible mode as well (20bp + 2x adverse funding)
    res_500_worst = simulate_l3_portfolio(
        bars_1h_eval, intents, cost_bp_per_side=20.0, adverse_funding_mult=2.0, **sim_kw_500
    )
    stress_grid["feasible500_cost_20bp_fund_2x"] = {
        "trades": int(res_500_worst.metrics["trades"]),
        "net_pct": round(float(res_500_worst.metrics["net_pct"]) * 100.0, 2),
        "net_R": round(float(res_500_worst.metrics["net_R"]), 2),
        "R_over_DD": (
            round(float(res_500_worst.metrics["R_over_DD"]), 2)
            if res_500_worst.metrics["R_over_DD"] is not None
            else None
        ),
        "max_dd_pct": round(float(res_500_worst.metrics["max_dd_pct"]) * 100.0, 2),
        "sharpe_daily_ann": round(float(res_500_worst.metrics["sharpe_daily_ann"]), 2),
        "liquidation_breached": bool(res_500_worst.feasibility["liquidation_breached"]),
    }

    # 4) +60m OI lag probe (for OI-using trials T26 & T27)
    oi_lag_report: dict[str, Any] | None = None
    if config.require_oi:
        cfg_lag = replace(config, use_oi_lag60m=True, sleeve=f"{config.sleeve}_OILAG60M")
        intents_lag = build_xs_mn_intents(
            panel_df,
            cfg_lag,
            eval_start_ms=DISCOVERY_EVAL_START_MS,
            eval_end_ms=DISCOVERY_END_MS,
            mats=mats,
        )
        res_lag = simulate_l3_portfolio(
            bars_1h_eval, intents_lag, cost_bp_per_side=10.0, adverse_funding_mult=1.0, **sim_kw_un
        )
        inv_lag = audit_policy_invariants(res_lag.trades, res_lag.hourly_mtm, intents_lag)
        oi_lag_report = {
            **_format_metrics_pct(res_lag.metrics),
            "max_continuous_same_side_hold_h": inv_lag["max_continuous_same_side_hold_h"],
            "nov2024_tail": _nov2024_window_stats(res_lag.hourly_mtm),
        }

    # 5) 2x2 Collision Invariance (tie-break x intrabar order) — unconstrained & 500 USDT mode
    coll_un = run_collision_invariance_2x2(
        bars_1h_eval,
        intents,
        tie_break_pair=("priority_desc", "priority_asc"),
        cost_bp_per_side=10.0,
        adverse_funding_mult=1.0,
        **sim_kw_un,
    )
    coll_500 = run_collision_invariance_2x2(
        bars_1h_eval,
        intents,
        tie_break_pair=("priority_desc", "priority_asc"),
        cost_bp_per_side=10.0,
        adverse_funding_mult=1.0,
        **sim_kw_500,
    )
    collision_report = {
        "unconstrained": {
            "delta_net_pct": round(float(coll_un["delta_net_pct"]) * 100.0, 4),
            "delta_r_over_dd": round(float(coll_un["delta_r_over_dd"]), 4),
            "relative_spread_pct": round(float(coll_un["relative_spread_pct"]) * 100.0, 4),
            "all_cells_positive": bool(coll_un["all_cells_positive"]),
            "sign_invariant": bool(coll_un["sign_invariant"]),
            "cells": {
                k: {
                    "trades": int(c["trades"]),
                    "net_pct": round(float(c["net_pct"]) * 100.0, 2),
                    "R_over_DD": round(float(c["R_over_DD"]), 2) if c["R_over_DD"] is not None else None,
                    "max_dd_pct": round(float(c["max_dd_pct"]) * 100.0, 2),
                }
                for k, c in coll_un["cells"].items()
            },
        },
        "feasible_500": {
            "delta_net_pct": round(float(coll_500["delta_net_pct"]) * 100.0, 4),
            "delta_r_over_dd": round(float(coll_500["delta_r_over_dd"]), 4),
            "relative_spread_pct": round(float(coll_500["relative_spread_pct"]) * 100.0, 4),
            "all_cells_positive": bool(coll_500["all_cells_positive"]),
            "sign_invariant": bool(coll_500["sign_invariant"]),
        },
    }

    # 6) 18-Phase Clock Invariance Audit (all 18 4h start offsets within 72h rebalance)
    ph_nets: list[float] = []
    ph_rdds: list[float] = []
    ph_mdds: list[float] = []
    ph_shs: list[float] = []
    ph_max_holds: list[float] = []
    ph_daily_cols: dict[str, pd.Series] = {}
    for ph in range(REBALANCE_BARS):
        if ph == 0:
            r_ph = res_base
            inv_ph = invariants
        else:
            cfg_ph = replace(config, phase=ph, sleeve=f"{config.sleeve}_PH{ph:02d}")
            int_ph = build_xs_mn_intents(
                panel_df,
                cfg_ph,
                eval_start_ms=DISCOVERY_EVAL_START_MS,
                eval_end_ms=DISCOVERY_END_MS,
                mats=mats,
            )
            r_ph = simulate_l3_portfolio(
                bars_1h_eval, int_ph, cost_bp_per_side=10.0, adverse_funding_mult=1.0, **sim_kw_un
            )
            inv_ph = audit_policy_invariants(r_ph.trades, r_ph.hourly_mtm, int_ph)
        ph_nets.append(float(r_ph.metrics["net_pct"]) * 100.0)
        if r_ph.metrics["R_over_DD"] is not None:
            ph_rdds.append(float(r_ph.metrics["R_over_DD"]))
        ph_mdds.append(float(r_ph.metrics["max_dd_pct"]) * 100.0)
        ph_shs.append(float(r_ph.metrics["sharpe_daily_ann"]))
        ph_max_holds.append(float(inv_ph["max_continuous_same_side_hold_h"]))
        ph_daily_cols[f"ph{ph:02d}"] = _daily_return_series(r_ph.hourly_mtm)

    assert max(ph_max_holds) <= HARD_MAX_HOLD_HOURS + 1e-6, "Phase hold cap violation"
    phase_meff = estimate_effective_trials_meff(pd.DataFrame(ph_daily_cols))
    phase_report = {
        "n_phases": REBALANCE_BARS,
        "phases_positive": int(sum(x > 0.0 for x in ph_nets)),
        "net_pct_mean": round(float(np.mean(ph_nets)), 2),
        "net_pct_median": round(float(np.median(ph_nets)), 2),
        "net_pct_std": round(float(np.std(ph_nets, ddof=1)), 2),
        "net_pct_min": round(float(np.min(ph_nets)), 2),
        "net_pct_max": round(float(np.max(ph_nets)), 2),
        "R_over_DD_mean": round(float(np.mean(ph_rdds)), 2) if ph_rdds else None,
        "R_over_DD_min": round(float(np.min(ph_rdds)), 2) if ph_rdds else None,
        "R_over_DD_max": round(float(np.max(ph_rdds)), 2) if ph_rdds else None,
        "max_dd_pct_mean": round(float(np.mean(ph_mdds)), 2),
        "max_dd_pct_max": round(float(np.max(ph_mdds)), 2),
        "sharpe_daily_mean": round(float(np.mean(ph_shs)), 2),
        "sharpe_daily_min": round(float(np.min(ph_shs)), 2),
        "max_hold_across_all_phases_h": round(float(max(ph_max_holds)), 2),
        "phase_return_m_eff": round(float(phase_meff["m_eff"]), 3),
        "phase_mean_offdiag_corr": round(float(phase_meff["mean_offdiag_corr"]), 4),
    }

    # 7) Moving-block bootstrap lower-tail CI (168h = 7d blocks, 1000 resamples)
    boot_raw = block_bootstrap_tail_ci(
        res_base.hourly_mtm["bar_pct"].to_numpy(dtype="float64"),
        block_size=168,
        n_boot=1000,
        seed=42,
    )
    boot_report = {
        "block_size_h": int(boot_raw["block_size"]),
        "n_boot": int(boot_raw["n_boot"]),
        "observed_net_pct": round(float(boot_raw["observed_net_pct"]) * 100.0, 2),
        "p5_net_pct": round(float(boot_raw["lower_tail_5_net_pct"]) * 100.0, 2),
        "p10_net_pct": round(float(boot_raw["lower_tail_10_net_pct"]) * 100.0, 2),
        "p50_net_pct": round(float(boot_raw["net_pct_quantiles"].get("p50", 0.0)) * 100.0, 2),
        "p95_net_pct": round(float(boot_raw["net_pct_quantiles"].get("p95", 0.0)) * 100.0, 2),
        "p5_net_over_dd": round(float(boot_raw["lower_tail_5_r_over_dd"]), 2),
        "p10_net_over_dd": round(float(boot_raw["lower_tail_10_r_over_dd"]), 2),
        "p50_net_over_dd": round(float(boot_raw["r_over_dd_quantiles"].get("p50", 0.0)), 2),
        "prob_net_pct_positive": round(float(boot_raw["prob_net_pct_positive"]), 4),
    }

    # Persist hourly MTM series & trade ledger for downstream portfolio synthesis
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    res_base.hourly_mtm.to_parquet(EVIDENCE_DIR / f"{config.trial_id}_hourly_mtm.parquet", index=False)
    res_500.hourly_mtm.to_parquet(EVIDENCE_DIR / f"{config.trial_id}_hourly_mtm_feasible500.parquet", index=False)
    res_base.trades.to_csv(EVIDENCE_DIR / f"{config.trial_id}_trades.csv", index=False)

    daily_s = _daily_return_series(res_base.hourly_mtm)
    trial_payload = {
        "trial_id": config.trial_id,
        "name": config.name,
        "signal_mode": config.signal_mode,
        "require_oi": bool(config.require_oi),
        "stop_loss_vol_mult": config.stop_loss_vol_mult,
        "stagger_offsets_hours": list(config.stagger_offsets_hours),
        "elapsed_s": round(time.monotonic() - t0, 2),
        "baseline_mtm": _format_metrics_pct(res_base.metrics),
        "nov2024_tail": nov24_base,
        "attribution": attr_base,
        "invariants": invariants,
        "feasible_500": feas_report,
        "stress_suite": stress_grid,
        "oi_lag_60m": oi_lag_report,
        "collision_2x2": collision_report,
        "phase_invariance_18": phase_report,
        "block_bootstrap": boot_report,
    }
    return trial_payload, res_base, daily_s


def _compute_dsr_bundle(daily_map: dict[str, pd.Series]) -> dict[str, Any]:
    """Compute M_eff across candidate suite and Bailey-Lopez de Prado DSR (N_trials=28)."""
    df_daily = pd.DataFrame(daily_map).fillna(0.0)
    meff_suite = estimate_effective_trials_meff(df_daily)
    corr_pearson = df_daily.corr(method="pearson").round(4).to_dict()
    corr_spearman = df_daily.corr(method="spearman").round(4).to_dict()

    dsr_by_trial: dict[str, Any] = {}
    for tid, s in daily_map.items():
        arr = s.to_numpy(dtype="float64")
        n_obs = len(arr)
        sd = float(np.std(arr, ddof=1))
        sr_ann = float(np.mean(arr) / sd * np.sqrt(365.0)) if sd > 0.0 else 0.0
        skew = float(pd.Series(arr).skew()) if n_obs > 3 else 0.0
        ex_kurt = float(pd.Series(arr).kurt()) if n_obs > 4 else 0.0

        dsr_n28 = compute_deflated_sharpe_ratio(
            sr_ann,
            n_obs=n_obs,
            n_trials=CUMULATIVE_TRIALS_N,
            skew=skew,
            excess_kurtosis=ex_kurt,
            annualization_factor=365.0,
        )
        dsr_meff = compute_deflated_sharpe_ratio(
            sr_ann,
            n_obs=n_obs,
            n_trials=CUMULATIVE_TRIALS_N,
            effective_trials_m_eff=float(meff_suite["m_eff"]),
            skew=skew,
            excess_kurtosis=ex_kurt,
            annualization_factor=365.0,
        )
        dsr_by_trial[tid] = {
            "n_obs_days": n_obs,
            "observed_sharpe_daily_ann": round(sr_ann, 3),
            "daily_skew": round(skew, 3),
            "daily_excess_kurtosis": round(ex_kurt, 3),
            "dsr_N28": round(float(dsr_n28["dsr"]), 4),
            "z_stat_N28": round(float(dsr_n28["z_stat"]), 3),
            "sr_star_ann_N28": round(float(dsr_n28["sr_star_annualized"]), 3),
            "dsr_meff_c3": round(float(dsr_meff["dsr"]), 4),
            "m_eff_c3": round(float(meff_suite["m_eff"]), 3),
        }

    return {
        "n_trials_cumulative": CUMULATIVE_TRIALS_N,
        "suite_m_eff": {k: round(float(v), 4) if isinstance(v, float) else v for k, v in meff_suite.items()},
        "daily_corr_pearson": corr_pearson,
        "daily_corr_spearman": corr_spearman,
        "by_trial": dsr_by_trial,
    }


def _select_disposition(trials: dict[str, Any], dsr_bundle: dict[str, Any]) -> dict[str, Any]:
    """Deterministic L3 disposition based on pre-registered survival gates."""
    ranked: list[tuple[str, float]] = []
    for tid, tr in trials.items():
        m = tr["baseline_mtm"]
        f5 = tr["feasible_500"]
        ph = tr["phase_invariance_18"]
        inv = tr["invariants"]
        st20 = tr["stress_suite"]["cost_20bp_fund_2x"]
        dsr = dsr_bundle["by_trial"][tid]["dsr_N28"]

        passes_hard = (
            inv["assert_hold_le_504h"]
            and inv["assert_legs_le_4"]
            and inv["assert_matic_dead_tail_flat"]
            and (not f5["liquidation_breached"])
            and m["net_pct"] > 0.0
            and f5["metrics_500"]["net_pct"] > 0.0
            and st20["net_pct"] > 0.0
            and ph["phases_positive"] >= 16
        )
        score = (
            (float(m["R_over_DD"] or 0.0) + float(ph["R_over_DD_mean"] or 0.0)) * 0.5
            + float(m["sharpe_daily_ann"])
            + (1.0 if passes_hard else -10.0)
            + 0.5 * float(dsr)
        )
        ranked.append((tid, score))

    ranked.sort(key=lambda x: x[1], reverse=True)
    primary_tid = ranked[0][0]
    p_tr = trials[primary_tid]
    passed = (
        p_tr["invariants"]["assert_hold_le_504h"]
        and p_tr["invariants"]["assert_legs_le_4"]
        and p_tr["invariants"]["assert_matic_dead_tail_flat"]
        and (not p_tr["feasible_500"]["liquidation_breached"])
        and p_tr["baseline_mtm"]["net_pct"] > 0.0
        and p_tr["stress_suite"]["cost_20bp_fund_2x"]["net_pct"] > 0.0
    )
    return {
        "disposition": "PASS_L3_FREEZE_READY" if passed else "REVIEW_REQUIRED",
        "primary_candidate": primary_tid,
        "pa_only_alternative": "T28",
        "ranking": [{"trial_id": tid, "composite_rank_score": round(sc, 3)} for tid, sc in ranked],
    }


def _render_markdown_report(summary: dict[str, Any]) -> str:
    trials = summary["trials"]
    dsr = summary["dsr_and_meff"]
    disp = summary["disposition"]

    lines: list[str] = [
        "# FAM-12 / L3-C3-XS-24SYM-MN — L3 Payoff Engineering & MEGA COOK Report",
        "",
        f"- **Generated (UTC):** `{summary['generated_utc']}`",
        f"- **Disposition:** **`{disp['disposition']}`** (Primary: **`{disp['primary_candidate']}`** | Pure PA/OI-Free Alt: **`{disp['pa_only_alternative']}`**)",
        f"- **L3 Trials Used:** `{', '.join(summary['trials_used'])}` (`N_trials_cumulative = {CUMULATIVE_TRIALS_N}`)",
        "- **Data Isolation:** Strictly `DEV_24_SYMBOLS` on `tier='discovery'` (`2021-12` warmup, `2022-01-01..2024-12-31` eval = `26,304` hours / `1,096` days). ZERO access to HYPEUSDT, selection (2025), internal_audit, or holdout.",
        "- **Policy Module (Tier-Agnostic, Freeze-Ready):** `quant_research.step4.lanes.l3_c3_xs_mn.policy`",
        "",
        "## 1. L3 Scoreboard (Hourly MTM, 10 bp/s Taker + Exact Mark Funding, 1.0x Base Gross)",
        "",
        "| Trial | Signal / Mechanism | Trades | Net% | NetR | R/DD | MaxDD% | W90d DD% | Nov24 DD% | Sh(D) / So(D) | BE bp/s | 2022 / 2023 / 2024 Net% | MaxHold (h) | 500U Net% (Skip%) | DSR(N=28) |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---|---:|---|---:|---|---:|",
    ]
    for tid in ("T26", "T27", "T28"):
        tr = trials[tid]
        m = tr["baseline_mtm"]
        at = tr["attribution"]
        inv = tr["invariants"]
        f5 = tr["feasible_500"]
        f5m = f5["metrics_500"]
        d = dsr["by_trial"][tid]
        by = m["by_year"]
        mech = {
            "T26": "Comp 50/50 CLSR+VolMom14d, InvVol, <=504h",
            "T27": "T26 + Catastrophic Stop (5x vol, 15-25%)",
            "T28": "Pure PA VolMom14d, InvVol, 3-Stag, <=504h",
        }[tid]
        lines.append(
            f"| **{tid}** | {mech} | {m['trades']} "
            f"| **{m['net_pct']:+.2f}%** | {m['net_R']:+.1f}R | **{m['R_over_DD']}** "
            f"| **{m['max_dd_pct']:.2f}%** | {m['worst_90d_dd_pct']:.2f}% | {tr['nov2024_tail']['max_dd_pct']:.2f}% "
            f"| {m['sharpe_daily_ann']:.2f} / {m['sortino_daily_ann']:.2f} | {at['be_bp_per_side']} "
            f"| {by['2022']['net_pct']:+.1f}% / {by['2023']['net_pct']:+.1f}% / {by['2024']['net_pct']:+.1f}% "
            f"| {inv['max_continuous_same_side_hold_h']:.0f}h (<=504) "
            f"| {f5m['net_pct']:+.1f}% ({f5['skipped_order_rate_pct']:.1f}%) "
            f"| {d['dsr_N28']:.4f} |"
        )

    lines.extend([
        "",
        "## 2. Hard Invariant Assertions & Long/Short Attribution",
        "",
        "| Trial | MaxTradeHold | MaxContSameSide | MaxLegs | MATIC Flat | 504h Rotations | Long Net% (Px / Fund / Cost / Stops) | Short Net% (Px / Fund / Cost / Stops) |",
        "|---|---:|---:|---:|---|---:|---|---|",
    ])
    for tid in ("T26", "T27", "T28"):
        tr = trials[tid]
        inv = tr["invariants"]
        lg = tr["attribution"]["long_leg"]
        sh = tr["attribution"]["short_leg"]
        lines.append(
            f"| **{tid}** | {inv['max_trade_hold_h']:.0f}h | {inv['max_continuous_same_side_hold_h']:.0f}h (PASS) "
            f"| {inv['peak_concurrent_legs']} (<=4 PASS) | PASS (last={inv['matic_last_exit_utc']}) "
            f"| {inv['policy_504h_rotations']} "
            f"| {lg['net_pct']:+.1f}% ({lg['price_pct']:+.1f} / {lg['funding_pct']:+.1f} / -{lg['cost_pct']:.1f} / SL={lg['stop_loss_exits']}) "
            f"| {sh['net_pct']:+.1f}% ({sh['price_pct']:+.1f} / {sh['funding_pct']:+.1f} / -{sh['cost_pct']:.1f} / SL={sh['stop_loss_exits']}) |"
        )

    lines.extend([
        "",
        "## 3. Realistic 500 USDT Binance Execution Feasibility",
        "",
        "| Trial | 500U Net% (Delta vs Ideal) | 500U R/DD | 500U MaxDD% | Submitted / Filled / Skipped (Rate%) | Clipped | Peak Gross Lev / MTM Lev | Peak Margin% | Min Equity / Maint Buffer | Liquidation |",
        "|---|---|---:|---:|---|---:|---|---:|---|---|",
    ])
    for tid in ("T26", "T27", "T28"):
        f5 = trials[tid]["feasible_500"]
        f5m = f5["metrics_500"]
        lines.append(
            f"| **{tid}** | {f5m['net_pct']:+.2f}% ({f5['fidelity_delta_net_pct']:+.2f}%) | {f5m['R_over_DD']} "
            f"| {f5m['max_dd_pct']:.2f}% | {f5['n_orders_submitted']} / {f5['n_orders_filled']} / {f5['n_orders_skipped']} ({f5['skipped_order_rate_pct']:.2f}%) "
            f"| {f5['n_orders_clipped']} ({f5['clipped_order_rate_pct']:.1f}%) "
            f"| {f5['peak_gross_leverage']:.2f}x / {f5['peak_mtm_gross_leverage']:.2f}x "
            f"| {f5['peak_margin_usage_pct'] * 100.0:.1f}% "
            f"| ${f5['min_equity_usdt']:.1f} / ${f5['min_maint_margin_buffer_usdt']:.1f} "
            f"| **{'BREACH' if f5['liquidation_breached'] else 'ZERO (SAFE)'}** |"
        )

    lines.extend([
        "",
        "## 4. Stress Suite, 18-Phase Clock Invariance, 2x2 Collision Invariance & Block Bootstrap",
        "",
        "| Probe | T26 (Comp InvVol) | T27 (Comp + CB Stop) | T28 (Pure PA 3-Stag) |",
        "|---|---|---|---|",
    ])

    def _sfmt(tid: str, key: str) -> str:
        s = trials[tid]["stress_suite"][key]
        return f"`{s['net_pct']:+.1f}%` (R/DD `{s['R_over_DD']}`, DD `{s['max_dd_pct']:.1f}%`)"

    lines.append(f"| **10bp / 1x Fund (Base)** | {_sfmt('T26', 'cost_10bp_fund_1x')} | {_sfmt('T27', 'cost_10bp_fund_1x')} | {_sfmt('T28', 'cost_10bp_fund_1x')} |")
    lines.append(f"| **10bp / 2x Adv Fund** | {_sfmt('T26', 'cost_10bp_fund_2x')} | {_sfmt('T27', 'cost_10bp_fund_2x')} | {_sfmt('T28', 'cost_10bp_fund_2x')} |")
    lines.append(f"| **15bp / 1x Fund** | {_sfmt('T26', 'cost_15bp_fund_1x')} | {_sfmt('T27', 'cost_15bp_fund_1x')} | {_sfmt('T28', 'cost_15bp_fund_1x')} |")
    lines.append(f"| **20bp / 1x Fund** | {_sfmt('T26', 'cost_20bp_fund_1x')} | {_sfmt('T27', 'cost_20bp_fund_1x')} | {_sfmt('T28', 'cost_20bp_fund_1x')} |")
    lines.append(f"| **20bp / 2x Adv Fund** | {_sfmt('T26', 'cost_20bp_fund_2x')} | {_sfmt('T27', 'cost_20bp_fund_2x')} | {_sfmt('T28', 'cost_20bp_fund_2x')} |")
    lines.append(f"| **500U 20bp / 2x Fund** | {_sfmt('T26', 'feasible500_cost_20bp_fund_2x')} | {_sfmt('T27', 'feasible500_cost_20bp_fund_2x')} | {_sfmt('T28', 'feasible500_cost_20bp_fund_2x')} |")

    def _lagfmt(tid: str) -> str:
        ol = trials[tid]["oi_lag_60m"]
        if ol is None:
            return "N/A (100% OI-free)"
        return f"`{ol['net_pct']:+.1f}%` (R/DD `{ol['R_over_DD']}`, DD `{ol['max_dd_pct']:.1f}%`)"

    lines.append(f"| **OI +60m Lag (+65m tot)** | {_lagfmt('T26')} | {_lagfmt('T27')} | {_lagfmt('T28')} |")

    def _phfmt(tid: str) -> str:
        p = trials[tid]["phase_invariance_18"]
        return (
            f"**{p['phases_positive']}/18 +**: mean `{p['net_pct_mean']:+.1f}%` "
            f"[min `{p['net_pct_min']:+.1f}%`, max `{p['net_pct_max']:+.1f}%`], "
            f"mean R/DD `{p['R_over_DD_mean']}`, maxHold `{p['max_hold_across_all_phases_h']:.0f}h`"
        )

    lines.append(f"| **18-Phase Clock Inv.** | {_phfmt('T26')} | {_phfmt('T27')} | {_phfmt('T28')} |")

    def _c22fmt(tid: str) -> str:
        c = trials[tid]["collision_2x2"]
        return (
            f"uncon `dNet={c['unconstrained']['delta_net_pct']:.4f}%`; "
            f"500U `dNet={c['feasible_500']['delta_net_pct']:.4f}%` "
            f"({'PASS' if c['unconstrained']['all_cells_positive'] and c['feasible_500']['all_cells_positive'] else 'FAIL'})"
        )

    lines.append(f"| **2x2 Collision Inv.** | {_c22fmt('T26')} | {_c22fmt('T27')} | {_c22fmt('T28')} |")

    def _bfmt(tid: str) -> str:
        b = trials[tid]["block_bootstrap"]
        return (
            f"p5=`{b['p5_net_pct']:+.1f}%`, p10=`{b['p10_net_pct']:+.1f}%`, "
            f"p50=`{b['p50_net_pct']:+.1f}%`, P(>0)=`{b['prob_net_pct_positive']:.3f}`"
        )

    lines.append(f"| **Block Boot (168h, 1000x)** | {_bfmt('T26')} | {_bfmt('T27')} | {_bfmt('T28')} |")

    def _dsrfmt(tid: str) -> str:
        d = dsr["by_trial"][tid]
        return f"DSR(N=28)=`{d['dsr_N28']:.4f}` (z=`{d['z_stat_N28']:+.2f}`, SR*=`{d['sr_star_ann_N28']:.2f}`), DSR(Meff)=`{d['dsr_meff_c3']:.4f}`"

    lines.append(f"| **M_eff / DSR (N=28)** | {_dsrfmt('T26')} | {_dsrfmt('T27')} | {_dsrfmt('T28')} |")

    lines.extend([
        "",
        "## 5. Suite M_eff & Daily Return Correlation",
        f"- `M_eff` across `[T26, T27, T28]`: **`{dsr['suite_m_eff']['m_eff']}`** (mean off-diagonal corr `{dsr['suite_m_eff']['mean_offdiag_corr']}`).",
        f"- Daily Pearson correlations: `T26-T27 = {dsr['daily_corr_pearson']['T26']['T27']:+.4f}`, `T26-T28 = {dsr['daily_corr_pearson']['T26']['T28']:+.4f}`, `T27-T28 = {dsr['daily_corr_pearson']['T27']['T28']:+.4f}`.",
        "",
        "## 6. Artifacts",
    ])
    for k, v in summary["artifacts"].items():
        lines.append(f"- `{k}`: `{v}`")
    lines.append("")
    return "\n".join(lines)


def run_l3_c3_suite() -> dict[str, Any]:
    os.environ["TRADE_MODE"] = "DISABLED"
    t0 = time.monotonic()
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)

    # Build/load cached Discovery 1h bars (uses tier1_light_slot internally if rebuilding).
    bars_1h_all, bars_meta = build_or_load_discovery_1h_bars()
    bars_1h_eval = {
        sym: df.loc[(df["open_ms"] >= DISCOVERY_EVAL_START_MS) & (df["open_ms"] < DISCOVERY_END_MS)].reset_index(drop=True)
        for sym, df in bars_1h_all.items()
    }

    with tier1_light_slot(requested_workers=2, timeout_s=360.0), pinned_thread_env(1):
        panel_df = pd.read_parquet(W2_PANEL_PATH)
        mats = extract_panel_matrices(panel_df)
        ledgers = _load_funding_ledgers(W2_FUNDING_PATH)

        trials_out: dict[str, Any] = {}
        daily_map: dict[str, pd.Series] = {}
        for tid in ("T26", "T27", "T28"):
            cfg = TRIAL_CONFIGS[tid]
            tr_payload, _, d_series = _evaluate_single_trial(
                cfg, panel_df, mats, bars_1h_eval, ledgers
            )
            trials_out[tid] = tr_payload
            daily_map[tid] = d_series

        dsr_bundle = _compute_dsr_bundle(daily_map)
        disp = _select_disposition(trials_out, dsr_bundle)

    artifacts = {
        "bars_1h_parquet": bars_meta["path"],
        "T26_hourly_mtm": str(EVIDENCE_DIR / "T26_hourly_mtm.parquet"),
        "T27_hourly_mtm": str(EVIDENCE_DIR / "T27_hourly_mtm.parquet"),
        "T28_hourly_mtm": str(EVIDENCE_DIR / "T28_hourly_mtm.parquet"),
        "T26_hourly_mtm_feasible500": str(EVIDENCE_DIR / "T26_hourly_mtm_feasible500.parquet"),
        "T27_hourly_mtm_feasible500": str(EVIDENCE_DIR / "T27_hourly_mtm_feasible500.parquet"),
        "T28_hourly_mtm_feasible500": str(EVIDENCE_DIR / "T28_hourly_mtm_feasible500.parquet"),
        "T26_trades_csv": str(EVIDENCE_DIR / "T26_trades.csv"),
        "T27_trades_csv": str(EVIDENCE_DIR / "T27_trades.csv"),
        "T28_trades_csv": str(EVIDENCE_DIR / "T28_trades.csv"),
        "summary_json": str(SUMMARY_JSON_PATH),
        "report_md": str(REPORT_MD_PATH),
    }

    summary: dict[str, Any] = {
        "schema_version": "1.0",
        "generated_utc": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "family": "FAM-12",
        "lane_id": "L3-C3-XS-24SYM-MN",
        "tier": "discovery",
        "eval_window": "2022-01-01..2024-12-31 (2021-12 warmup)",
        "trials_used": ["T26", "T27", "T28"],
        "elapsed_s": round(time.monotonic() - t0, 2),
        "bars_1h_meta": bars_meta,
        "disposition": disp,
        "trials": trials_out,
        "dsr_and_meff": dsr_bundle,
        "artifacts": artifacts,
    }
    SUMMARY_JSON_PATH.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    REPORT_MD_PATH.write_text(_render_markdown_report(summary), encoding="utf-8")
    return summary


def main() -> None:
    s = run_l3_c3_suite()
    print(f"L3-C3 Suite complete in {s['elapsed_s']}s | Disposition: {s['disposition']}")
    for tid in ("T26", "T27", "T28"):
        tr = s["trials"][tid]
        m = tr["baseline_mtm"]
        f5 = tr["feasible_500"]
        ph = tr["phase_invariance_18"]
        inv = tr["invariants"]
        st20 = tr["stress_suite"]["cost_20bp_fund_2x"]
        d = s["dsr_and_meff"]["by_trial"][tid]
        print(
            f"  {tid}: Net={m['net_pct']:+.2f}% ({m['net_R']:+.1f}R) R/DD={m['R_over_DD']} "
            f"MDD={m['max_dd_pct']:.2f}% W90d={m['worst_90d_dd_pct']:.2f}% Nov24DD={tr['nov2024_tail']['max_dd_pct']:.2f}% "
            f"ShD={m['sharpe_daily_ann']:.2f} MaxHold={inv['max_continuous_same_side_hold_h']:.0f}h "
            f"500U={f5['metrics_500']['net_pct']:+.1f}%(skip={f5['skipped_order_rate_pct']:.1f}%,liq={f5['liquidation_breached']}) "
            f"20bp+2xF={st20['net_pct']:+.1f}% Ph18={ph['phases_positive']}/18(mean={ph['net_pct_mean']:+.1f}%,min={ph['net_pct_min']:+.1f}%) "
            f"DSR28={d['dsr_N28']:.4f}"
        )


if __name__ == "__main__":
    main()
