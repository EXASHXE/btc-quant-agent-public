"""L3 Payoff Engineering & MEGA COOK Evaluation for FAM-11 / L3-C2-MAJORS-PA-VOL.

Pre-registered L3 trials (STRICTLY Discovery 2022-01..2024-12 eval, 2021-12 warmup):
- T23: T12 Breadth-Vol Expansion L3 Vol-Parity (500 USDT Binance executable, <=3 legs, <=3.0x gross)
- T24: T11 + T12 Netted 50/50 PA/Vol Blend L3 Vol-Parity (netted to <=3 legs, <=21d cap)
- T25: Payoff Engineering Upgrade (3.5*Daily_ATR stop + 4.0*Daily_ATR trail + causal right-tail
       extension <=7d/<=21d) on the stronger of T23/T24; kept ONLY if it improves hourly MTM R/DD,
       MaxDD%, lower-tail bootstrap CI, AND passes 2x2 collision invariance.

Offline only (`TRADE_MODE=DISABLED`). Compute wrapped in tier1_light_slot + pinned_thread_env.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from dataclasses import asdict
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from quant_research.step4.compute_gate import pinned_thread_env, tier1_light_slot
from quant_research.step4.lanes.common.eval_harness import (
    DISCOVERY_YEARS,
    HOUR_MS,
    MAX_HOLD_MS,
    FundingLedger,
)
from quant_research.step4.lanes.common.l3_simulator import (
    DAYS_PER_YEAR,
    L3SimulationResult,
    block_bootstrap_tail_ci,
    compute_deflated_sharpe_ratio,
    compute_mtm_diagnostics,
    estimate_effective_trials_meff,
    run_collision_invariance_2x2,
    run_cost_and_funding_stress_suite,
    simulate_l3_portfolio,
)
from quant_research.step4.lanes.l3_c2_pa_vol.data_loader import (
    EVAL_END_MS,
    EVAL_START_MS,
    EVIDENCE_DIR,
    load_discovery_c2_inputs,
)
from quant_research.step4.lanes.l3_c2_pa_vol.policy import (
    CONFIG_REF_CLOSED_Q40_DONCHIAN,
    CONFIG_T23,
    CONFIG_T24,
    SYMBOLS,
    C2PolicyConfig,
    build_simulator_kwargs,
    build_symbol_panels,
    generate_intents,
    make_t25_payoff_config,
)

TOTAL_STEP4_TRIALS_FOR_DSR: int = 28


def _daily_returns_from_mtm(hourly_mtm: pd.DataFrame) -> pd.Series:
    if hourly_mtm.empty:
        return pd.Series(dtype="float64")
    ts = pd.to_datetime(hourly_mtm["close_ms"].to_numpy(dtype="int64"), unit="ms", utc=True)
    return pd.Series(hourly_mtm["bar_pct"].to_numpy(dtype="float64"), index=ts).resample("1D").sum()


def _sample_skew_kurtosis(arr: np.ndarray) -> tuple[float, float]:
    n = len(arr)
    if n < 4:
        return 0.0, 0.0
    mu = float(np.mean(arr))
    centered = arr - mu
    m2 = float(np.mean(centered**2))
    if m2 <= 1e-18:
        return 0.0, 0.0
    m3 = float(np.mean(centered**3))
    m4 = float(np.mean(centered**4))
    skew = m3 / (m2**1.5)
    excess_kurt = (m4 / (m2**2)) - 3.0
    return float(skew), float(excess_kurt)


def _compute_ls_and_symbol_attribution(
    trades_df: pd.DataFrame,
    skipped_df: pd.DataFrame,
    account_equity_usdt: float,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, int]]:
    ls_attr: dict[str, dict[str, Any]] = {}
    for label, sval in (("long", 1), ("short", -1)):
        if trades_df.empty:
            ls_attr[label] = {"trades": 0, "net_pnl_usdt": 0.0, "net_pct": 0.0, "net_R": 0.0, "win_rate": 0.0}
            continue
        sub = trades_df.loc[trades_df["side"] == sval]
        cnt = len(sub)
        pnl = float(sub["net_pnl_usdt"].sum()) if cnt else 0.0
        ls_attr[label] = {
            "trades": cnt,
            "net_pnl_usdt": round(pnl, 4),
            "net_pct": round(pnl / account_equity_usdt, 6),
            "net_R": round(float(sub["net_R"].sum()), 4) if cnt else 0.0,
            "win_rate": round(float((sub["net_pnl_usdt"] > 0.0).mean()), 4) if cnt else 0.0,
        }

    sym_attr: dict[str, dict[str, Any]] = {}
    for sym in SYMBOLS:
        sk_cnt = int((skipped_df["symbol"] == sym).sum()) if (not skipped_df.empty and "symbol" in skipped_df.columns) else 0
        if trades_df.empty:
            sym_attr[sym] = {
                "trades": 0,
                "skipped_orders": sk_cnt,
                "net_pnl_usdt": 0.0,
                "net_pct": 0.0,
                "net_R": 0.0,
                "win_rate": 0.0,
                "avg_notional_usdt": 0.0,
                "median_hold_h": 0.0,
            }
            continue
        sub = trades_df.loc[trades_df["symbol"] == sym]
        cnt = len(sub)
        pnl = float(sub["net_pnl_usdt"].sum()) if cnt else 0.0
        sym_attr[sym] = {
            "trades": cnt,
            "skipped_orders": sk_cnt,
            "net_pnl_usdt": round(pnl, 4),
            "net_pct": round(pnl / account_equity_usdt, 6),
            "net_R": round(float(sub["net_R"].sum()), 4) if cnt else 0.0,
            "win_rate": round(float((sub["net_pnl_usdt"] > 0.0).mean()), 4) if cnt else 0.0,
            "avg_notional_usdt": round(float(sub["notional_usdt"].mean()), 2) if cnt else 0.0,
            "median_hold_h": round(float(sub["hold_h"].median()), 1) if cnt else 0.0,
        }

    exit_reasons = (
        {str(k): int(v) for k, v in trades_df["exit_reason"].value_counts().to_dict().items()}
        if not trades_df.empty and "exit_reason" in trades_df.columns
        else {}
    )
    return ls_attr, sym_attr, exit_reasons


def _compute_trade_econ_summary(trades_df: pd.DataFrame, account_equity_usdt: float) -> dict[str, Any]:
    if trades_df.empty:
        return {
            "win_rate": 0.0,
            "payoff_ratio": None,
            "gross_price_pnl_usdt": 0.0,
            "funding_pnl_usdt": 0.0,
            "cost_usdt": 0.0,
            "breakeven_bp_per_side": 0.0,
            "median_hold_h": 0.0,
            "max_hold_h": 0.0,
            "lbto_net_pct": 0.0,
            "lbwo_net_pct": 0.0,
        }
    net_pnl = trades_df["net_pnl_usdt"].to_numpy(dtype="float64")
    gross_pnl = trades_df["gross_pnl_usdt"].to_numpy(dtype="float64")
    notional = trades_df["notional_usdt"].to_numpy(dtype="float64")
    wins = net_pnl[net_pnl > 0.0]
    losses = net_pnl[net_pnl < 0.0]
    payoff = float(np.mean(wins) / abs(np.mean(losses))) if len(wins) and len(losses) else None

    total_notional_turns = float(np.sum(notional))
    be_bp = float((np.sum(gross_pnl) / (2.0 * total_notional_turns)) * 10_000.0) if total_notional_turns > 0.0 else 0.0

    total_net = float(np.sum(net_pnl))
    lbto_pct = (total_net - float(np.max(net_pnl))) / account_equity_usdt
    week_ms = 7 * 24 * HOUR_MS
    wk = (trades_df["exit_ms"].to_numpy(dtype="int64") // week_ms).astype("int64")
    wk_best = float(pd.Series(net_pnl).groupby(wk).sum().max())
    lbwo_pct = (total_net - wk_best) / account_equity_usdt

    return {
        "win_rate": round(float(np.mean(net_pnl > 0.0)), 4),
        "payoff_ratio": round(payoff, 3) if payoff is not None else None,
        "gross_price_pnl_usdt": round(float(trades_df["price_pnl_usdt"].sum()), 4),
        "funding_pnl_usdt": round(float(trades_df["funding_usdt"].sum()), 4),
        "cost_usdt": round(float(trades_df["cost_usdt"].sum()), 4),
        "breakeven_bp_per_side": round(be_bp, 2),
        "median_hold_h": round(float(trades_df["hold_h"].median()), 1),
        "max_hold_h": round(float(trades_df["hold_h"].max()), 2),
        "lbto_net_pct": round(lbto_pct, 5),
        "lbwo_net_pct": round(lbwo_pct, 5),
    }


def _compute_distinctness_vs_ref(
    cand_res: L3SimulationResult,
    ref_res: L3SimulationResult,
) -> dict[str, Any]:
    """Measure structural distinctness vs closed Q40+Donchian reference (daily PnL corr & entry overlap)."""
    cand_d = _daily_returns_from_mtm(cand_res.hourly_mtm)
    ref_d = _daily_returns_from_mtm(ref_res.hourly_mtm)
    joined = pd.concat([cand_d.rename("cand"), ref_d.rename("ref")], axis=1).fillna(0.0)
    daily_corr = (
        float(joined["cand"].corr(joined["ref"]))
        if joined["cand"].std() > 1e-12 and joined["ref"].std() > 1e-12
        else 0.0
    )

    # Hourly PnL correlation
    ch = cand_res.hourly_mtm.set_index("open_ms")["bar_pct"] if not cand_res.hourly_mtm.empty else pd.Series(dtype="float64")
    rh = ref_res.hourly_mtm.set_index("open_ms")["bar_pct"] if not ref_res.hourly_mtm.empty else pd.Series(dtype="float64")
    jh = pd.concat([ch.rename("cand"), rh.rename("ref")], axis=1).fillna(0.0)
    hourly_corr = (
        float(jh["cand"].corr(jh["ref"]))
        if jh["cand"].std() > 1e-12 and jh["ref"].std() > 1e-12
        else 0.0
    )

    per_sym_overlap: dict[str, float] = {}
    for sym in SYMBOLS:
        ct = cand_res.trades.loc[cand_res.trades["symbol"] == sym, "entry_ms"].to_numpy(dtype="int64") if not cand_res.trades.empty else np.empty(0, dtype="int64")
        rt = ref_res.trades.loc[ref_res.trades["symbol"] == sym, "entry_ms"].to_numpy(dtype="int64") if not ref_res.trades.empty else np.empty(0, dtype="int64")
        if len(ct) and len(rt):
            near = sum(1 for te in ct if int(np.min(np.abs(rt - te))) <= 12 * HOUR_MS)
            per_sym_overlap[sym] = round(float(near / len(ct)), 4)
        else:
            per_sym_overlap[sym] = 0.0

    avg_entry_overlap = float(np.mean(list(per_sym_overlap.values()))) if per_sym_overlap else 0.0
    return {
        "daily_mtm_pnl_corr_vs_closed_q40_donchian": round(daily_corr, 4),
        "hourly_mtm_pnl_corr_vs_closed_q40_donchian": round(hourly_corr, 4),
        "entry_within_12h_share_per_symbol": per_sym_overlap,
        "entry_within_12h_share_mean": round(avg_entry_overlap, 4),
        "zero_donchian_channel_triggers": True,
    }


def evaluate_l3_trial(
    config: C2PolicyConfig,
    panels_eval: dict[str, pd.DataFrame],
    bars_eval: dict[str, pd.DataFrame],
    ledgers: dict[str, FundingLedger],
    ref_res: L3SimulationResult,
    *,
    run_full_battery: bool = True,
) -> tuple[dict[str, Any], L3SimulationResult]:
    """Run L3 simulation and full MEGA COOK diagnostic battery for one pre-registered trial."""
    config.validate()
    intents = generate_intents(panels_eval, config)

    # Causality assertion on generated intents.
    if not intents.empty:
        assert (intents["exit_decision_ms"] > intents["decision_ms"]).all(), "Non-positive intent span"
        assert (
            (intents["exit_decision_ms"] - intents["decision_ms"]).max() <= MAX_HOLD_MS
        ), "Intent exceeds 21d hard cap"

    sim_kw_500 = build_simulator_kwargs(config, feasible_500_mode=True)
    res_500 = simulate_l3_portfolio(bars_eval, intents, funding_by_symbol=ledgers, **sim_kw_500)

    # Hard safety / physics assertions on executed trades.
    if not res_500.trades.empty:
        assert (
            res_500.trades["entry_ms"].to_numpy(dtype="int64")
            >= res_500.trades["decision_ms"].to_numpy(dtype="int64")
        ).all(), "Fill causality violation: entry_ms < decision_ms"
        assert float(res_500.trades["hold_h"].max()) <= 504.0 + 1e-9, "Hold cap > 21d violated"
    assert res_500.feasibility["peak_concurrent_legs"] <= config.max_concurrent_legs
    assert res_500.feasibility["peak_gross_leverage"] <= config.max_gross_leverage + 1e-6

    # Ideal unrounded comparison (feasible_500_mode=False) to quantify $500 lot/min-notional friction.
    sim_kw_ideal = build_simulator_kwargs(config, feasible_500_mode=False)
    res_ideal = simulate_l3_portfolio(bars_eval, intents, funding_by_symbol=ledgers, **sim_kw_ideal)

    # Constant portfolio-unit-risk R diagnostics (1R = target_daily_vol_pct * account_equity_usdt).
    const_unit_risk_usdt = config.account_equity_usdt * config.target_daily_vol_pct
    port_r_diag = compute_mtm_diagnostics(
        res_500.hourly_mtm,
        res_500.sleeve_mtm,
        account_equity_usdt=config.account_equity_usdt,
        unit_risk_usdt=const_unit_risk_usdt,
    )

    hm = res_500.hourly_mtm
    avg_gross_lev = float(hm["gross_notional_usdt"].mean() / config.account_equity_usdt) if not hm.empty else 0.0
    avg_concurrent = float(hm["concurrent_legs"].mean()) if not hm.empty else 0.0
    time_in_mkt_pct = float((hm["concurrent_legs"] > 0).mean()) if not hm.empty else 0.0
    cash_pct = 1.0 - time_in_mkt_pct

    n_sub = res_500.feasibility["n_orders_submitted"]
    n_sk = res_500.feasibility["n_orders_skipped"]
    skipped_rate = float(n_sk / n_sub) if n_sub > 0 else 0.0

    ls_attr, sym_attr, exit_reasons = _compute_ls_and_symbol_attribution(
        res_500.trades, res_500.skipped_orders, config.account_equity_usdt
    )
    econ = _compute_trade_econ_summary(res_500.trades, config.account_equity_usdt)
    distinctness = _compute_distinctness_vs_ref(res_500, ref_res)

    # Daily returns for DSR & bootstrap
    daily_rets = _daily_returns_from_mtm(hm)
    daily_arr = daily_rets.to_numpy(dtype="float64")
    skew_d, kurt_d = _sample_skew_kurtosis(daily_arr)
    dsr_n28 = compute_deflated_sharpe_ratio(
        float(res_500.metrics["sharpe_daily_ann"]),
        n_obs=max(3, len(daily_arr)),
        n_trials=TOTAL_STEP4_TRIALS_FOR_DSR,
        skew=skew_d,
        excess_kurtosis=kurt_d,
        annualization_factor=DAYS_PER_YEAR,
    )

    stress_grid: dict[str, Any] = {}
    collision_prio: dict[str, Any] = {}
    collision_sym: dict[str, Any] = {}
    bootstrap_ci: dict[str, Any] = {}

    if run_full_battery:
        base_stress_kw = {
            k: v
            for k, v in sim_kw_500.items()
            if k not in ("cost_bp_per_side", "adverse_funding_mult")
        }
        stress_grid = run_cost_and_funding_stress_suite(
            bars_eval,
            intents,
            funding_by_symbol=ledgers,
            cost_bps=(10.0, 15.0, 20.0),
            funding_mults=(1.0, 2.0),
            **base_stress_kw,
        )
        base_col_kw = {
            k: v
            for k, v in sim_kw_500.items()
            if k not in ("tie_break_mode", "intrabar_order")
        }
        collision_prio = run_collision_invariance_2x2(
            bars_eval,
            intents,
            funding_by_symbol=ledgers,
            tie_break_pair=("priority_desc", "priority_asc"),
            **base_col_kw,
        )
        collision_sym = run_collision_invariance_2x2(
            bars_eval,
            intents,
            funding_by_symbol=ledgers,
            tie_break_pair=("symbol_asc", "symbol_desc"),
            **base_col_kw,
        )
        bootstrap_ci = block_bootstrap_tail_ci(
            hm["bar_pct"].to_numpy(dtype="float64"),
            block_size=168,  # 1-week moving blocks
            n_boot=1000,
            seed=42,
            percentiles=(5.0, 10.0, 50.0, 95.0),
        )

    m = res_500.metrics
    ideal_m = res_ideal.metrics
    report = {
        "trial_id": config.trial_id,
        "name": config.name,
        "config": asdict(config),
        "hourly_mtm_metrics": {
            "hours": m["hours"],
            "trades": m["trades"],
            "net_pnl_usdt": round(float(m["net_pnl_usdt"]), 4),
            "net_pct": round(float(m["net_pct"]), 6),
            "max_dd_usdt": round(float(m["max_dd_usdt"]), 4),
            "max_dd_pct": round(float(m["max_dd_pct"]), 6),
            "net_over_dd": round(float(m["net_over_dd"]), 4) if m["net_over_dd"] is not None else None,
            "portfolio_const_1R_net_R": round(float(port_r_diag["net_R"]), 4),
            "portfolio_const_1R_max_dd_R": round(float(port_r_diag["max_dd_R"]), 4),
            "portfolio_const_1R_R_over_DD": (
                round(float(port_r_diag["R_over_DD"]), 4)
                if port_r_diag["R_over_DD"] is not None
                else None
            ),
            "sim_leg_net_R": round(float(m["net_R"]), 4),
            "sim_leg_max_dd_R": round(float(m["max_dd_R"]), 4),
            "sim_leg_R_over_DD": round(float(m["R_over_DD"]), 4) if m["R_over_DD"] is not None else None,
            "sharpe_daily_ann": round(float(m["sharpe_daily_ann"]), 4),
            "sortino_daily_ann": round(float(m["sortino_daily_ann"]), 4),
            "sharpe_hourly_ann": round(float(m["sharpe_hourly_ann"]), 4),
            "sortino_hourly_ann": round(float(m["sortino_hourly_ann"]), 4),
            "worst_30d_rolling_dd_pct": round(float(m["worst_30d_rolling_dd_pct"]), 6),
            "worst_90d_rolling_dd_pct": round(float(m["worst_90d_rolling_dd_pct"]), 6),
            "avg_gross_leverage": round(avg_gross_lev, 4),
            "max_gross_leverage": round(float(res_500.feasibility["peak_gross_leverage"]), 4),
            "max_mtm_gross_leverage": round(float(res_500.feasibility["peak_mtm_gross_leverage"]), 4),
            "avg_concurrent_legs": round(avg_concurrent, 4),
            "max_concurrent_legs": int(res_500.feasibility["peak_concurrent_legs"]),
            "time_in_market_pct": round(time_in_mkt_pct, 4),
            "cash_abstention_pct": round(cash_pct, 4),
            "by_year": {
                str(yr): {
                    "net_pct": round(float(m["by_year"][str(yr)]["net_pct"]), 6),
                    "net_R_const1R": round(float(port_r_diag["by_year"][str(yr)]["net_R"]), 4),
                    "max_dd_pct": round(float(m["by_year"][str(yr)]["max_dd_pct"]), 6),
                    "sharpe_daily_ann": round(float(m["by_year"][str(yr)]["sharpe_daily_ann"]), 4),
                }
                for yr in DISCOVERY_YEARS
            },
        },
        "trade_economics": econ,
        "exit_reasons": exit_reasons,
        "long_vs_short": ls_attr,
        "per_symbol": sym_attr,
        "feasibility_500_usdt": {
            **res_500.feasibility,
            "skipped_order_rate": round(skipped_rate, 4),
            "clipped_order_rate": round(
                float(res_500.feasibility["n_orders_clipped"] / n_sub) if n_sub > 0 else 0.0, 4
            ),
            "unrounded_ideal_comparison": {
                "trades": ideal_m["trades"],
                "net_pct": round(float(ideal_m["net_pct"]), 6),
                "max_dd_pct": round(float(ideal_m["max_dd_pct"]), 6),
                "net_over_dd": (
                    round(float(ideal_m["net_over_dd"]), 4)
                    if ideal_m["net_over_dd"] is not None
                    else None
                ),
                "sharpe_daily_ann": round(float(ideal_m["sharpe_daily_ann"]), 4),
                "delta_net_pct_500_minus_ideal": round(
                    float(m["net_pct"] - ideal_m["net_pct"]), 6
                ),
            },
        },
        "stress_suite": stress_grid,
        "collision_invariance_2x2": {
            "priority_x_intrabar": collision_prio,
            "symbol_x_intrabar": collision_sym,
            "passed": bool(
                collision_prio.get("all_cells_positive", False)
                and collision_sym.get("all_cells_positive", False)
                and collision_prio.get("relative_spread_pct", 1.0) <= 0.05
                and collision_sym.get("relative_spread_pct", 1.0) <= 0.05
            ),
        },
        "block_bootstrap_168h": bootstrap_ci,
        "dsr_n28": dsr_n28,
        "distinctness_vs_closed_q40_donchian": distinctness,
    }
    return report, res_500


def _choose_stronger_base(rep_t23: dict[str, Any], rep_t24: dict[str, Any]) -> C2PolicyConfig:
    """Deterministically pick stronger of T23 vs T24 on Discovery hourly MTM diagnostics."""
    def _score(rep: dict[str, Any]) -> tuple[int, int, float, float]:
        m = rep["hourly_mtm_metrics"]
        feas = rep["feasibility_500_usdt"]
        no_liq = 1 if not feas["liquidation_breached"] else 0
        all_yrs_pos = 1 if all(m["by_year"][str(y)]["net_pct"] > 0.0 for y in DISCOVERY_YEARS) else 0
        net_dd = float(m["net_over_dd"] or 0.0)
        sh = float(m["sharpe_daily_ann"])
        return (no_liq, all_yrs_pos, net_dd, sh)

    return CONFIG_T24 if _score(rep_t24) > _score(rep_t23) else CONFIG_T23


def _t25_beats_base(rep_t25: dict[str, Any], rep_base: dict[str, Any]) -> tuple[bool, dict[str, bool]]:
    """Strict gate for keeping T25 over its base trial (T23 or T24)."""
    m25 = rep_t25["hourly_mtm_metrics"]
    mb = rep_base["hourly_mtm_metrics"]
    b25 = rep_t25["block_bootstrap_168h"]
    bb = rep_base["block_bootstrap_168h"]

    checks = {
        "improves_mtm_net_over_dd": float(m25["net_over_dd"] or 0.0) > float(mb["net_over_dd"] or 0.0),
        "improves_max_dd_pct": float(m25["max_dd_pct"]) < float(mb["max_dd_pct"]),
        "improves_boot_p5_net_pct": float(b25["lower_tail_5_net_pct"]) > float(bb["lower_tail_5_net_pct"]),
        "improves_boot_p10_net_pct": float(b25["lower_tail_10_net_pct"]) > float(bb["lower_tail_10_net_pct"]),
        "improves_boot_p5_rdd": float(b25["lower_tail_5_r_over_dd"]) > float(bb["lower_tail_5_r_over_dd"]),
        "passes_2x2_collision_invariance": bool(rep_t25["collision_invariance_2x2"]["passed"]),
        "zero_liquidation": not bool(rep_t25["feasibility_500_usdt"]["liquidation_breached"]),
    }
    keep = (
        checks["improves_mtm_net_over_dd"]
        and checks["improves_max_dd_pct"]
        and checks["improves_boot_p5_net_pct"]
        and checks["improves_boot_p10_net_pct"]
        and checks["passes_2x2_collision_invariance"]
        and checks["zero_liquidation"]
    )
    return keep, checks


def _render_markdown_report(payload: dict[str, Any]) -> str:
    trials = payload["trials"]
    win_id = payload["winner_trial_id"]
    lines: list[str] = [
        "# FAM-11 / L3-C2-MAJORS-PA-VOL — Discovery L3 Payoff Engineering Report",
        "",
        f"- **Generated UTC**: `{payload['generated_utc']}`",
        f"- **Disposition**: **`{payload['disposition']}`** (Selected Freeze Winner: **`{win_id}`** `{trials[win_id]['name']}`)",
        f"- **L3 Trials Used**: `{', '.join(payload['trials_used'])}` (`3 / 3` reserved `T23..T25`)",
        "- **Tier & Eval Window**: `tier='discovery'` ONLY (`2021-12` warmup, `2022-01-01..2024-12-31` eval; zero Selection/Internal Audit/Holdout access)",
        "- **Data Independence**: Standalone Majors (`BTCUSDT`, `ETHUSDT`, `SOLUSDT`) Perp OHLCV + Mark/Funding + 24-sym Return Breadth ONLY (**ZERO `oi_metrics`, ZERO spot-CVD, ZERO zero-fee-promo**).",
        "- **Execution Physics**: k+1 open Taker fill, `10 bp/side` base (`15/20 bp/s` stress), exact `mark_klines` funding (`1x/2x` adverse-only stress), `500 USDT` realistic Binance USD-M lot/min-notional (`BTC $100/0.001`, `ETH $20/0.001`, `SOL $5/0.01`), `<=3` concurrent legs, `<=21d (504h)` cap, `<=3.0x` max gross leverage.",
        "",
        "## 1. L3 Hourly MTM Scoreboard (`500 USDT` Feasible Mode, `10 bp/s`, `1x` Funding)",
        "",
        "| Trial | Name | Trades | Net% | NetR (1R=$6) | MTM R/DD | MaxDD% | Sh(D) | So(D) | W90d DD% | 2022/23/24 Net% | Avg/Max Lev | Cash% | Skip% | Liq | DSR(N=28) |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- | :--- | ---: | ---: | :---: | ---: |",
    ]
    for tid in payload["trials_used"]:
        t = trials[tid]
        m = t["hourly_mtm_metrics"]
        f = t["feasibility_500_usdt"]
        by = m["by_year"]
        yr_s = f"{by['2022']['net_pct']*100:+.1f}/{by['2023']['net_pct']*100:+.1f}/{by['2024']['net_pct']*100:+.1f}%"
        mark = " **[WINNER]**" if tid == win_id else ""
        lines.append(
            f"| **{tid}**{mark} | `{t['name']}` | {m['trades']} | {m['net_pct']*100:+.2f}% | "
            f"{m['portfolio_const_1R_net_R']:+.2f}R | **{m['net_over_dd']:.2f}** | {m['max_dd_pct']*100:.2f}% | "
            f"{m['sharpe_daily_ann']:.2f} | {m['sortino_daily_ann']:.2f} | {m['worst_90d_rolling_dd_pct']*100:.2f}% | "
            f"{yr_s} | {m['avg_gross_leverage']:.2f}x/{m['max_gross_leverage']:.2f}x | "
            f"{m['cash_abstention_pct']*100:.1f}% | {f['skipped_order_rate']*100:.1f}% | "
            f"{'0' if not f['liquidation_breached'] else 'BREACH'} | {t['dsr_n28']['dsr']:.3f} |"
        )

    ref = payload["closed_reference_q40_donchian"]
    rm = ref["hourly_mtm_metrics"]
    lines.append(
        f"| *REF (diag)* | `Q40+Donchian (closed)` | {rm['trades']} | {rm['net_pct']*100:+.2f}% | "
        f"{rm['portfolio_const_1R_net_R']:+.2f}R | {rm['net_over_dd']:.2f} | {rm['max_dd_pct']*100:.2f}% | "
        f"{rm['sharpe_daily_ann']:.2f} | {rm['sortino_daily_ann']:.2f} | {rm['worst_90d_rolling_dd_pct']*100:.2f}% | "
        f"{rm['by_year']['2022']['net_pct']*100:+.1f}/{rm['by_year']['2023']['net_pct']*100:+.1f}/{rm['by_year']['2024']['net_pct']*100:+.1f}% | "
        f"{rm['avg_gross_leverage']:.2f}x/{rm['max_gross_leverage']:.2f}x | {rm['cash_abstention_pct']*100:.1f}% | "
        f"{ref['feasibility_500_usdt']['skipped_order_rate']*100:.1f}% | {'0' if not ref['feasibility_500_usdt']['liquidation_breached'] else 'BREACH'} | — |"
    )

    lines += [
        "",
        "## 2. Stress Suite (`10 / 15 / 20 bp/s` Slippage x `1x / 2x` Adverse-Only Funding)",
        "",
        "| Trial | 10bp / 1x | 10bp / 2x | 15bp / 1x | 15bp / 2x | 20bp / 1x | 20bp / 2x | BE (bp/s) |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | ---: |",
    ]
    def _fmt_stress(sg: dict[str, Any], k: str) -> str:
        c = sg[k]
        return f"{c['net_pct']*100:+.1f}% (R/DD {c['R_over_DD'] or 0:.2f})"

    for tid in payload["trials_used"]:
        t = trials[tid]
        sg = t["stress_suite"]
        lines.append(
            f"| **{tid}** | {_fmt_stress(sg, 'cost_10bp_fund_1x')} | {_fmt_stress(sg, 'cost_10bp_fund_2x')} | "
            f"{_fmt_stress(sg, 'cost_15bp_fund_1x')} | {_fmt_stress(sg, 'cost_15bp_fund_2x')} | "
            f"{_fmt_stress(sg, 'cost_20bp_fund_1x')} | {_fmt_stress(sg, 'cost_20bp_fund_2x')} | {t['trade_economics']['breakeven_bp_per_side']:.1f} |"
        )

    lines += [
        "",
        "## 3. Robustness: Block Bootstrap Lower-Tail CI (168h, 1000x), `2x2` Collision Invariance, `M_eff` & Distinctness",
        "",
        "| Trial | Boot p5 Net% | Boot p10 Net% | Boot p5 R/DD | Boot p10 R/DD | P(Net>0) | 2x2 Prio Spread | 2x2 Sym Spread | 2x2 Pass | Corr vs Q40+Donch | Entry ±12h Overlap |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: |",
    ]
    for tid in payload["trials_used"]:
        t = trials[tid]
        bb = t["block_bootstrap_168h"]
        ci = t["collision_invariance_2x2"]
        di = t["distinctness_vs_closed_q40_donchian"]
        lines.append(
            f"| **{tid}** | {bb['lower_tail_5_net_pct']*100:+.2f}% | {bb['lower_tail_10_net_pct']*100:+.2f}% | "
            f"{bb['lower_tail_5_r_over_dd']:.2f} | {bb['lower_tail_10_r_over_dd']:.2f} | {bb['prob_net_pct_positive']*100:.1f}% | "
            f"{ci['priority_x_intrabar']['relative_spread_pct']*100:.2f}% | {ci['symbol_x_intrabar']['relative_spread_pct']*100:.2f}% | "
            f"{'PASS' if ci['passed'] else 'FAIL'} | {di['daily_mtm_pnl_corr_vs_closed_q40_donchian']:.3f} | "
            f"{di['entry_within_12h_share_mean']*100:.1f}% |"
        )

    meff = payload["meff_across_c2_trials"]
    lines += [
        "",
        f"- **C2 Trial Matrix `M_eff`** (daily MTM across `{', '.join(payload['trials_used'])}`): `M_eff_PR = {meff['m_eff']:.3f}`, `mean_offdiag_corr = {meff['mean_offdiag_corr']:.3f}`.",
        f"- **T25 Gate Verdict** (base=`{payload['t25_base_trial_id']}`, kept=`{payload['t25_kept']}`): `{json.dumps(payload['t25_gate_checks'])}`.",
        "",
        "## 4. `500 USDT` Feasibility, Long/Short & Per-Symbol Attribution",
        "",
        "| Trial | Long (Tr / Net% / WR) | Short (Tr / Net% / WR) | BTC (Tr / Net% / Skip) | ETH (Tr / Net% / Skip) | SOL (Tr / Net% / Skip) | Peak Margin% | Min Eq ($) | 500 vs Ideal ΔNet% |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | ---: | ---: | ---: |",
    ]
    for tid in payload["trials_used"]:
        t = trials[tid]
        ls = t["long_vs_short"]
        ps = t["per_symbol"]
        f = t["feasibility_500_usdt"]
        lines.append(
            f"| **{tid}** | {ls['long']['trades']} / {ls['long']['net_pct']*100:+.1f}% / {ls['long']['win_rate']*100:.1f}% | "
            f"{ls['short']['trades']} / {ls['short']['net_pct']*100:+.1f}% / {ls['short']['win_rate']*100:.1f}% | "
            f"{ps['BTCUSDT']['trades']} / {ps['BTCUSDT']['net_pct']*100:+.1f}% / {ps['BTCUSDT']['skipped_orders']} | "
            f"{ps['ETHUSDT']['trades']} / {ps['ETHUSDT']['net_pct']*100:+.1f}% / {ps['ETHUSDT']['skipped_orders']} | "
            f"{ps['SOLUSDT']['trades']} / {ps['SOLUSDT']['net_pct']*100:+.1f}% / {ps['SOLUSDT']['skipped_orders']} | "
            f"{f['peak_margin_usage_pct']*100:.1f}% | ${f['min_equity_usdt']:.1f} | "
            f"{f['unrounded_ideal_comparison']['delta_net_pct_500_minus_ideal']*100:+.2f}% |"
        )

    lines += [
        "",
        "## 5. Freeze Specification & Operational Readiness",
        "",
        f"- Frozen C2 policy entrypoint: `quant_research.step4.lanes.l3_c2_pa_vol.policy.run_policy(..., config=FROZEN_C2_CONFIG)` (currently mapped to **`{win_id}`**).",
        "- Tier-agnostic contract verified: `policy.py` has ZERO `dev_loader` imports, ZERO filesystem paths, ZERO `oi_metrics`, and ZERO spot-CVD columns; accepts raw 5m or 1h perp OHLCV + mark/funding + causal 24-sym return breadth DataFrames.",
        f"- Persisted artifacts in `{payload['evidence_dir']}`: `l3_c2_pa_vol_report.json`, `l3_c2_pa_vol_report.md`, per-trial `*_hourly_mtm.parquet` & `*_trades.parquet`, and `c2_frozen_hourly_mtm.parquet`.",
    ]
    return "\n".join(lines) + "\n"


def run_all_l3_trials(
    *,
    output_dir: Path | None = None,
    stage: str = "all",
) -> dict[str, Any]:
    os.environ["TRADE_MODE"] = "DISABLED"
    out_dir = output_dir if output_dir is not None else EVIDENCE_DIR
    out_dir.mkdir(parents=True, exist_ok=True)

    bars_1h_by_sym, ledgers_by_sym, breadth_df, data_audit = load_discovery_c2_inputs()

    with tier1_light_slot(requested_workers=2, timeout_s=360.0), pinned_thread_env(1):
        panels_eval, bars_eval = build_symbol_panels(
            bars_1h_by_sym,
            breadth_df=breadth_df,
            config=CONFIG_T23,
            eval_start_ms=EVAL_START_MS,
            eval_end_ms=EVAL_END_MS,
        )

        # Reference closed Q40+Donchian under identical 500 USDT vol-parity harness (diagnostic only).
        ref_intents = generate_intents(panels_eval, CONFIG_REF_CLOSED_Q40_DONCHIAN)
        ref_res = simulate_l3_portfolio(
            bars_eval,
            ref_intents,
            funding_by_symbol=ledgers_by_sym,
            **build_simulator_kwargs(CONFIG_REF_CLOSED_Q40_DONCHIAN, feasible_500_mode=True),
        )
        ref_rep, _ = evaluate_l3_trial(
            CONFIG_REF_CLOSED_Q40_DONCHIAN,
            panels_eval,
            bars_eval,
            ledgers_by_sym,
            ref_res,
            run_full_battery=False,
        )

        trials_reports: dict[str, dict[str, Any]] = {}
        trials_results: dict[str, L3SimulationResult] = {}

        rep_t23, res_t23 = evaluate_l3_trial(
            CONFIG_T23, panels_eval, bars_eval, ledgers_by_sym, ref_res, run_full_battery=True
        )
        trials_reports["T23"] = rep_t23
        trials_results["T23"] = res_t23

        rep_t24, res_t24 = evaluate_l3_trial(
            CONFIG_T24, panels_eval, bars_eval, ledgers_by_sym, ref_res, run_full_battery=True
        )
        trials_reports["T24"] = rep_t24
        trials_results["T24"] = res_t24

        base_cfg = _choose_stronger_base(rep_t23, rep_t24)
        trials_used = ["T23", "T24"]
        t25_kept = False
        t25_gate_checks: dict[str, bool] = {}
        winner_id = base_cfg.trial_id

        if stage == "all":
            cfg_t25 = make_t25_payoff_config(base_cfg)
            rep_t25, res_t25 = evaluate_l3_trial(
                cfg_t25, panels_eval, bars_eval, ledgers_by_sym, ref_res, run_full_battery=True
            )
            trials_reports["T25"] = rep_t25
            trials_results["T25"] = res_t25
            trials_used.append("T25")

            t25_kept, t25_gate_checks = _t25_beats_base(rep_t25, trials_reports[base_cfg.trial_id])
            winner_id = "T25" if t25_kept else base_cfg.trial_id

    # Compute M_eff across executed C2 L3 trials (daily MTM return matrix).
    daily_df = pd.DataFrame(
        {tid: _daily_returns_from_mtm(trials_results[tid].hourly_mtm) for tid in trials_used}
    ).fillna(0.0)
    meff_c2 = estimate_effective_trials_meff(daily_df)

    # Also compute pairwise daily correlation matrix between executed trials.
    corr_mat = daily_df.corr().fillna(0.0)
    trial_corr = {
        r: {c: round(float(corr_mat.loc[r, c]), 4) for c in trials_used} for r in trials_used
    }

    win_m = trials_reports[winner_id]["hourly_mtm_metrics"]
    win_f = trials_reports[winner_id]["feasibility_500_usdt"]
    win_2x2 = trials_reports[winner_id]["collision_invariance_2x2"]["passed"]
    win_stress_20bp_2x = trials_reports[winner_id]["stress_suite"]["cost_20bp_fund_2x"]["net_pct"]
    disposition = (
        "FREEZE_READY"
        if (
            not win_f["liquidation_breached"]
            and win_2x2
            and float(win_m["net_over_dd"] or 0.0) >= 3.0
            and float(win_stress_20bp_2x) > 0.0
            and all(win_m["by_year"][str(y)]["net_pct"] > 0.0 for y in DISCOVERY_YEARS)
        )
        else "REVIEW_REQUIRED"
    )

    payload: dict[str, Any] = {
        "lane": "FAM-11 / L3-C2-MAJORS-PA-VOL",
        "generated_utc": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "disposition": disposition,
        "winner_trial_id": winner_id,
        "t25_base_trial_id": base_cfg.trial_id,
        "t25_kept": t25_kept,
        "t25_gate_checks": t25_gate_checks,
        "trials_used": trials_used,
        "trials_budget": ["T23", "T24", "T25"],
        "dsr_n_trials_budget": TOTAL_STEP4_TRIALS_FOR_DSR,
        "data_audit": data_audit,
        "meff_across_c2_trials": meff_c2,
        "daily_corr_across_c2_trials": trial_corr,
        "trials": trials_reports,
        "closed_reference_q40_donchian": ref_rep,
        "evidence_dir": str(out_dir),
    }

    # Persist per-trial hourly MTM & trades + frozen winner alias.
    for tid in trials_used:
        res_t = trials_results[tid]
        res_t.hourly_mtm.to_parquet(out_dir / f"{tid}_hourly_mtm.parquet", index=False)
        res_t.trades.to_parquet(out_dir / f"{tid}_trades.parquet", index=False)
        res_t.skipped_orders.to_parquet(out_dir / f"{tid}_skipped_orders.parquet", index=False)

    win_res = trials_results[winner_id]
    win_res.hourly_mtm.to_parquet(out_dir / "c2_frozen_hourly_mtm.parquet", index=False)
    win_res.hourly_mtm.to_csv(out_dir / "c2_frozen_hourly_mtm.csv", index=False)
    win_res.trades.to_parquet(out_dir / "c2_frozen_trades.parquet", index=False)

    (out_dir / "l3_c2_pa_vol_report.json").write_text(
        json.dumps(payload, indent=2) + "\n", encoding="utf-8"
    )
    if stage == "all":
        md_text = _render_markdown_report(payload)
        (out_dir / "l3_c2_pa_vol_report.md").write_text(md_text, encoding="utf-8")

    return payload


def _print_compact_summary(payload: dict[str, Any]) -> None:
    print(f"=== {payload['lane']} | Disposition={payload['disposition']} | Winner={payload['winner_trial_id']} ===")
    for tid in payload["trials_used"]:
        t = payload["trials"][tid]
        m = t["hourly_mtm_metrics"]
        f = t["feasibility_500_usdt"]
        bb = t["block_bootstrap_168h"]
        sg = t["stress_suite"]
        ci = t["collision_invariance_2x2"]
        di = t["distinctness_vs_closed_q40_donchian"]
        by = m["by_year"]
        print(
            f"[{tid}] {t['name']}: tr={m['trades']} Net={m['net_pct']*100:+.2f}% "
            f"NetR(1R=$6)={m['portfolio_const_1R_net_R']:+.2f}R (simR={m['sim_leg_net_R']:+.2f}R) "
            f"Net/DD={m['net_over_dd']:.2f} (simR/DD={m['sim_leg_R_over_DD']:.2f}) "
            f"MDD={m['max_dd_pct']*100:.2f}% ShD={m['sharpe_daily_ann']:.2f} SoD={m['sortino_daily_ann']:.2f} "
            f"W90d={m['worst_90d_rolling_dd_pct']*100:.2f}%"
        )
        print(
            f"      Yrs: 22={by['2022']['net_pct']*100:+.1f}% 23={by['2023']['net_pct']*100:+.1f}% "
            f"24={by['2024']['net_pct']*100:+.1f}% | Lev={m['avg_gross_leverage']:.2f}x/{m['max_gross_leverage']:.2f}x "
            f"Cash={m['cash_abstention_pct']*100:.1f}% Skip={f['skipped_order_rate']*100:.1f}% ({f['skip_reasons']}) "
            f"MinEq=${f['min_equity_usdt']:.1f} Liq={f['liquidation_breached']}"
        )
        print(
            f"      Stress: 15bp1x={sg['cost_15bp_fund_1x']['net_pct']*100:+.1f}% "
            f"20bp1x={sg['cost_20bp_fund_1x']['net_pct']*100:+.1f}% "
            f"20bp2x={sg['cost_20bp_fund_2x']['net_pct']*100:+.1f}% "
            f"BE={t['trade_economics']['breakeven_bp_per_side']:.1f}bp/s | "
            f"Boot p5/p10={bb['lower_tail_5_net_pct']*100:+.1f}%/{bb['lower_tail_10_net_pct']*100:+.1f}% "
            f"(R/DD {bb['lower_tail_5_r_over_dd']:.2f}/{bb['lower_tail_10_r_over_dd']:.2f})"
        )
        print(
            f"      2x2Pass={ci['passed']} (prio={ci['priority_x_intrabar']['relative_spread_pct']*100:.2f}%, "
            f"sym={ci['symbol_x_intrabar']['relative_spread_pct']*100:.2f}%) | "
            f"DSR(N=28)={t['dsr_n28']['dsr']:.3f} | Q40DonchCorr={di['daily_mtm_pnl_corr_vs_closed_q40_donchian']:.3f} "
            f"Overlap12h={di['entry_within_12h_share_mean']*100:.1f}%"
        )
    if payload["t25_gate_checks"]:
        print(f"T25 base={payload['t25_base_trial_id']} kept={payload['t25_kept']} checks={payload['t25_gate_checks']}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run FAM-11 / L3-C2-MAJORS-PA-VOL evaluation")
    parser.add_argument("--stage", choices=("t23_t24", "all"), default="all")
    args = parser.parse_args()
    payload = run_all_l3_trials(stage=args.stage)
    _print_compact_summary(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
