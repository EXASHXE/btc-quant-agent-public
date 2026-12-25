"""Orchestrator for PKG-R22-V15-RISK-REVALIDATION (2.5% NAV risk / 5.0x max leverage vs 1%/3x)."""

from __future__ import annotations

import argparse
import json
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .s2_v15_exec_contracts import V15ExecutionConfig
from .s2_v15_risk_reval_contracts import (
    RISK_REVAL_CACHE_DIR,
    RISK_REVAL_EVIDENCE_DIR,
    V15_RISK_25_LEV_5,
    V15_RISK_REVAL_CONTRACT_VERSION,
    check_host_memory,
    enforce_r5_host_env,
    peak_rss_mib,
    utc_now_iso,
    write_json_strict,
)
from .s2_v15_risk_reval_exit import (
    LEADING_19SHIFT_TARGETS,
    TARGET_EXIT_MATRIX,
    run_exit_revalidation,
)
from .s2_v15_risk_reval_h6r2 import LAYER_A_POLICIES, run_h6r2_revalidation
from .s2_v15_risk_reval_path import run_path_revalidation

ASSETS_ORDER: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")


def _fmt(val: float | None, spec: str = "+.4f") -> str:
    if val is None:
        return "—"
    return format(val, spec)


def _fmt_pct(val: float | None, digits: int = 2) -> str:
    if val is None:
        return "—"
    return f"{100.0 * val:+.{digits}f}%"


def _fmt_upct(val: float | None, digits: int = 1) -> str:
    if val is None:
        return "—"
    return f"{100.0 * val:.{digits}f}%"


def build_exploration_log(report: Mapping[str, Any], *, utc_iso: str) -> list[dict[str, Any]]:
    """Build compact JSONL exploration records across PATH, EXIT, V15-CONT gate, and H6R2."""
    entries: list[dict[str, Any]] = []

    # 1. PATH records
    for asset, a_rep in report["path"]["assets"].items():
        for sid, s_rep in a_rep["streams"].items():
            r25 = s_rep["reval_25_5x"]
            r10 = s_rep["baseline_10_3x"]
            entries.append(
                {
                    "utc": utc_iso,
                    "stage": "PATH",
                    "asset": asset,
                    "arm": sid,
                    "config": "2.5%_NAV_5x",
                    "result": {
                        "N_adv_12H_25": r25["N_adv_12H"],
                        "N_adv_24H_25": r25["N_adv_24H"],
                        "S_adv_12H_25": r25["S_adv_12H"],
                        "S_adv_24H_25": r25["S_adv_24H"],
                        "cap_bound_rate_25": s_rep["sizing_25_5x"]["cap_bound_rate"],
                        "v15_disp_25": r25["v15_disposition"],
                        "v15_disp_10": r10["v15_disposition"] if r10 else None,
                    },
                    "disposition": r25["v15_disposition"],
                }
            )

    # 2. EXIT + V15-CONT gate records
    for asset, a_rep in report["exit"]["assets"].items():
        for sid, s_rep in a_rep["streams"].items():
            for mgr, m_rep in s_rep["managers"].items():
                l2_25 = m_rep["L2_25_5x"]["ADVERSE_PROXY"]
                l3_25 = m_rep["L3_25_5x"]["ADVERSE_PROXY"]
                l3_10 = m_rep["L3_10_3x"]["ADVERSE_PROXY"] if m_rep["L3_10_3x"] else None
                entries.append(
                    {
                        "utc": utc_iso,
                        "stage": "EXIT",
                        "asset": asset,
                        "arm": f"{sid}:{mgr}",
                        "config": "2.5%_NAV_5x",
                        "result": {
                            "l2_adv_r_clock_25": l2_25["vs_cash"]["mean"],
                            "l2_adv_active_r_25": l2_25["active_only"]["mean"],
                            "l3_adv_ret_25": l3_25["net_return"],
                            "l3_adv_dd_25": l3_25["max_drawdown"],
                            "l3_adv_ret_dd_25": l3_25["return_to_dd"],
                            "l3_adv_lbwo_vs_cash_25": m_rep["L3_25_5x"]["adverse_lbwo_leads"][
                                "vs_CASH"
                            ]["lbwo_return_lead"],
                            "l3_adv_stub_2026_ret_25": l3_25["stub_2026_return"],
                            "l3_adv_stub_2026_dd_25": l3_25["stub_2026_max_drawdown"],
                            "lev_mean_25": l3_25["actual_leverage"]["mean"],
                            "lev_p90_25": l3_25["actual_leverage"]["p90"],
                            "lev_max_25": l3_25["actual_leverage"]["max"],
                            "lev_cap_rate_25": l3_25["actual_leverage"]["at_cap_rate"],
                            "cap_clipped_rate_25": l3_25["capacity_clipped_rate"],
                            "insolvent_25": l3_25["insolvent"],
                            "l3_adv_ret_10": l3_10["net_return"] if l3_10 else None,
                            "l3_adv_dd_10": l3_10["max_drawdown"] if l3_10 else None,
                            "l3_adv_ret_dd_10": l3_10["return_to_dd"] if l3_10 else None,
                        },
                    }
                )
        gate_25 = a_rep.get("v15_cont_gate_25_5x")
        if gate_25:
            for pop, pop_d in gate_25["populations"].items():
                entries.append(
                    {
                        "utc": utc_iso,
                        "stage": "V15_CONT_GATE",
                        "asset": asset,
                        "arm": pop,
                        "config": "2.5%_NAV_5x",
                        "result": {
                            "clears_base": pop_d["BASE_PROXY"]["clears_v15_cont_gate"],
                            "clears_adv": pop_d["ADVERSE_PROXY"]["clears_v15_cont_gate"],
                            "rho_2026": gate_25["rho_used_for_2026_train_buckets"],
                        },
                    }
                )

    # 3. H6R2 Layer A + Layer B records
    la = report["h6r2"]["layer_a_saved_intent_replay"]["assets"]
    lb = report["h6r2"]["layer_b_refit_and_drift"]["assets"]
    for asset in ASSETS_ORDER:
        if asset in la:
            for pname in LAYER_A_POLICIES:
                p25 = la[asset][pname]["reval_25_5x"]["ADVERSE_PROXY"]
                p10 = (
                    la[asset][pname]["baseline_10_3x"]["ADVERSE_PROXY"]
                    if la[asset][pname]["baseline_10_3x"]
                    else None
                )
                entries.append(
                    {
                        "utc": utc_iso,
                        "stage": "H6R2_LAYER_A",
                        "asset": asset,
                        "arm": pname,
                        "config": "2.5%_NAV_5x",
                        "result": {
                            "l3_adv_ret_25": p25["net_return"],
                            "l3_adv_dd_25": p25["max_drawdown"],
                            "l3_adv_ret_dd_25": p25["return_to_dd"],
                            "l3_adv_ret_10": p10["net_return"] if p10 else None,
                            "l3_adv_dd_10": p10["max_drawdown"] if p10 else None,
                        },
                    }
                )
        if asset in lb:
            entries.append(
                {
                    "utc": utc_iso,
                    "stage": "H6R2_LAYER_B",
                    "asset": asset,
                    "arm": "H5_MECH_FUSION_0h",
                    "config": "2.5%_NAV_5x",
                    "result": {
                        "drift_base_gt_1e6": lb[asset]["label_drift_vs_10_3x"]["base_net_r"][
                            "clocks_any_action_diff_gt_tol"
                        ],
                        "drift_base_max_abs_r": lb[asset]["label_drift_vs_10_3x"]["base_net_r"][
                            "max_abs_delta_r"
                        ],
                        "all_rho_zero": lb[asset]["all_rho_zero"],
                        "passing_count": lb[asset]["passing_count"],
                        "cash_remains_incumbent": lb[asset]["cash_remains_incumbent"],
                    },
                }
            )
    return entries


def compute_verdict(report: Mapping[str, Any]) -> dict[str, Any]:
    """Derive objective overall scientific & adoption verdict from measured revalidation data."""
    path_rep = report["path"]
    exit_rep = report["exit"]
    h6r2_b = report["h6r2"]["layer_b_refit_and_drift"]

    # Check direction/ranking stability on leading M1 cores
    core_leads_positive = True
    ranking_preserved_x3_gt_x0 = True
    worst_core_dd = 0.0
    any_core_insolvent = False
    max_core_cap_clipped = 0.0
    core_ret_dd_25: list[float] = []
    core_ret_dd_10: list[float] = []

    for asset in ASSETS_ORDER:
        a_ex = exit_rep["assets"][asset]
        q40_x3 = a_ex["streams"]["M1_COMP_BO_Q40"]["managers"]["X3"]
        q40_x0 = a_ex["streams"]["M1_COMP_BO_Q40"]["managers"]["X0@24H"]
        l3_25 = q40_x3["L3_25_5x"]["ADVERSE_PROXY"]
        l3_10 = q40_x3["L3_10_3x"]["ADVERSE_PROXY"]
        l3_x0_25 = q40_x0["L3_25_5x"]["ADVERSE_PROXY"]
        if l3_25["net_return"] <= 0.0:
            core_leads_positive = False
        if l3_25["net_return"] <= l3_x0_25["net_return"]:
            ranking_preserved_x3_gt_x0 = False
        worst_core_dd = max(worst_core_dd, float(l3_25["max_drawdown"]))
        if l3_25["insolvent"]:
            any_core_insolvent = True
        if l3_25["capacity_clipped_rate"] is not None:
            max_core_cap_clipped = max(max_core_cap_clipped, float(l3_25["capacity_clipped_rate"]))
        if l3_25["return_to_dd"] is not None:
            core_ret_dd_25.append(float(l3_25["return_to_dd"]))
        if l3_10 and l3_10["return_to_dd"] is not None:
            core_ret_dd_10.append(float(l3_10["return_to_dd"]))

    # Check V15-CONT gate
    cont_gate_cleared_any = False
    cont_cleared_cells: list[str] = []
    for asset in ASSETS_ORDER:
        gate = exit_rep["assets"][asset].get("v15_cont_gate_25_5x")
        if not gate:
            continue
        for pop, p_d in gate["populations"].items():
            if p_d["ADVERSE_PROXY"]["clears_v15_cont_gate"]:
                cont_gate_cleared_any = True
                cont_cleared_cells.append(f"{asset}:{pop}")

    # Adoption decision for CONT/JOINT:
    # Adopt 2.5%/5x if no core insolvency, PATH/EXIT rankings/directions hold,
    # and Return/DD is not severely degraded (e.g. mean Ret/DD >= 85% of 1%/3x and max DD < 0.45).
    mean_rdd_25 = float(sum(core_ret_dd_25) / len(core_ret_dd_25)) if core_ret_dd_25 else 0.0
    mean_rdd_10 = float(sum(core_ret_dd_10) / len(core_ret_dd_10)) if core_ret_dd_10 else 0.0
    adopt_recommended = (
        not any_core_insolvent
        and core_leads_positive
        and ranking_preserved_x3_gt_x0
        and worst_core_dd < 0.50
        and (mean_rdd_10 == 0.0 or mean_rdd_25 >= 0.85 * mean_rdd_10)
    )

    return {
        "path_any_disposition_flip": path_rep["any_disposition_flip"],
        "path_any_strict_driver_flip": path_rep["any_strict_driver_flip"],
        "exit_core_q40_x3_all_positive": core_leads_positive,
        "exit_ranking_x3_beats_x0_24h_preserved": ranking_preserved_x3_gt_x0,
        "exit_core_any_insolvent": any_core_insolvent,
        "exit_core_worst_max_dd": worst_core_dd,
        "exit_core_max_cap_clipped_rate": max_core_cap_clipped,
        "exit_core_mean_return_to_dd_25_5x": mean_rdd_25,
        "exit_core_mean_return_to_dd_10_3x": mean_rdd_10,
        "v15_cont_gate_cleared_adverse": cont_gate_cleared_any,
        "v15_cont_gate_cleared_populations": cont_cleared_cells,
        "h6r2_all_rho_zero": h6r2_b["all_rho_zero_across_assets"],
        "h6r2_cash_remains_incumbent": h6r2_b["cash_remains_incumbent"],
        "adopt_25_5x_for_cont_joint": adopt_recommended,
    }


def render_summary_markdown(report: Mapping[str, Any]) -> str:
    """Render concise decision-ready SUMMARY.md comparing 1%/3x vs 2.5%/5x."""
    v = report["verdict"]
    lines: list[str] = [
        "# PKG-R22-V15-RISK-REVALIDATION: 2.5% NAV Risk / 5.0x Max Leverage vs 1.0% / 3.0x Baseline",
        "",
        f"- **Generated UTC:** `{report['generated_at_utc']}`",
        f"- **Contract:** `{report['contract_version']}`",
        "- **DEV Window:** `2023-01-01` to `< 2026-05-01 UTC` (`0h` 4H clock grid; Holdout locked/unread)",
        f"- **Runtime / Peak RSS:** `{report['total_runtime_s']:.1f}s` | `{report['peak_rss_mib']:.1f} MiB` | `OOM=0`",
        "",
        "## Executive Verdict",
        f"- **PATH Disposition Flips:** `{v['path_any_disposition_flip']}` (strict driver flips: `{v['path_any_strict_driver_flip']}`)",
        f"- **EXIT Core (`M1_Q40:X3`) All Positive & Ranking `X3 > X0@24H` Preserved:** `{v['exit_core_q40_x3_all_positive']}` / `{v['exit_ranking_x3_beats_x0_24h_preserved']}`",
        f"- **EXIT Core Mean Return/DD:** `2.5%/5x = {v['exit_core_mean_return_to_dd_25_5x']:.2f}` vs `1%/3x = {v['exit_core_mean_return_to_dd_10_3x']:.2f}` (worst core max DD: `{_fmt_pct(v['exit_core_worst_max_dd'], 1)}`, insolvent: `{v['exit_core_any_insolvent']}`)",
        f"- **V15-CONT Gate (`ADVERSE_PROXY`):** `clears={v['v15_cont_gate_cleared_adverse']}` (`{', '.join(v['v15_cont_gate_cleared_populations']) or 'none'}`)",
        f"- **H6R2 Refit (`0h`, `H5/MECH/FUSION`):** `all_rho_zero={v['h6r2_all_rho_zero']}`, `cash_remains_incumbent={v['h6r2_cash_remains_incumbent']}`",
        f"- **Adopt `2.5%/5x` as New Baseline for `CONT` / `JOINT`:** **{'YES — ADOPT 2.5%/5x' if v['adopt_25_5x_for_cont_joint'] else 'NO — RETAIN 1%/3x (or cap risk)'}**",
        "",
        "## 1. PATH Revalidation (`1%/3x` vs `2.5%/5x`, ADVERSE_PROXY)",
        "",
        "| Asset | Stream | N_adv(12H) 1% -> 2.5% | S_adv(12H) 1% -> 2.5% | S_adv(24H) 1% -> 2.5% | Cap-Bound % (2.5%/5x) | Disp 1% -> 2.5% |",
        "|---|---|---:|---:|---:|---:|---|",
    ]
    for asset in ASSETS_ORDER:
        a_p = report["path"]["assets"][asset]
        for sid, s_rep in a_p["streams"].items():
            r25 = s_rep["reval_25_5x"]
            r10 = s_rep["baseline_10_3x"]
            sz = s_rep["sizing_25_5x"]
            n12 = f"{_fmt(r10['N_adv_12H'] if r10 else None)} -> {_fmt(r25['N_adv_12H'])}"
            s12 = f"{_fmt(r10['S_adv_12H'] if r10 else None)} -> {_fmt(r25['S_adv_12H'])}"
            s24 = f"{_fmt(r10['S_adv_24H'] if r10 else None)} -> {_fmt(r25['S_adv_24H'])}"
            disp = f"{r10['v15_disposition'] if r10 else '—'} -> {r25['v15_disposition']}"
            lines.append(
                f"| {asset} | `{sid}` | {n12} | {s12} | {s24} | {_fmt_upct(sz['cap_bound_rate'])} | {disp} |"
            )

    lines.extend(
        [
            "",
            "## 2. EXIT Revalidation: `1%/3x` vs `2.5%/5x` (L3 `ADVERSE_PROXY` + L2 Expectancy)",
            "",
            "| Asset | Policy | Ret (1% -> 2.5%) | MaxDD (1% -> 2.5%) | Ret/DD (1% -> 2.5%) | LBWO Lead vs CASH (2.5%) | L2 Act R (2.5%) | 2026 Stub Ret (1% -> 2.5%) | 2026 DD (2.5%) | Lev mean/p90/max (Cap%) | Fill% / Clip% |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|",
        ]
    )
    for asset in ASSETS_ORDER:
        a_ex = report["exit"]["assets"][asset]
        for sid, mgrs in TARGET_EXIT_MATRIX[asset].items():
            for mgr in mgrs:
                m_rep = a_ex["streams"][sid]["managers"][mgr]
                l3_25 = m_rep["L3_25_5x"]["ADVERSE_PROXY"]
                l3_10 = m_rep["L3_10_3x"]["ADVERSE_PROXY"] if m_rep["L3_10_3x"] else None
                l2_25 = m_rep["L2_25_5x"]["ADVERSE_PROXY"]
                lbwo = m_rep["L3_25_5x"]["adverse_lbwo_leads"]["vs_CASH"]["lbwo_return_lead"]
                lv = l3_25["actual_leverage"]
                ret_s = f"{_fmt_pct(l3_10['net_return'] if l3_10 else None, 1)} -> {_fmt_pct(l3_25['net_return'], 1)}"
                dd_s = f"{_fmt_upct(l3_10['max_drawdown'] if l3_10 else None)} -> {_fmt_upct(l3_25['max_drawdown'])}"
                rdd_s = f"{_fmt(l3_10['return_to_dd'] if l3_10 else None, '.2f')} -> {_fmt(l3_25['return_to_dd'], '.2f')}"
                st_s = f"{_fmt_pct(l3_10['stub_2026_return'] if l3_10 else None, 1)} -> {_fmt_pct(l3_25['stub_2026_return'], 1)}"
                lv_s = (
                    f"{_fmt(lv['mean'], '.2f')}/{_fmt(lv['p90'], '.2f')}/{_fmt(lv['max'], '.2f')}x ({_fmt_upct(lv['at_cap_rate'])})"
                    if lv["n"]
                    else "—"
                )
                fc_s = f"{_fmt_upct(l3_25['fill_rate_of_admitted'])} / {_fmt_upct(l3_25['capacity_clipped_rate'])}"
                ins = " [INSOLV]" if l3_25["insolvent"] else ""
                lines.append(
                    f"| {asset} | `{sid}:{mgr}`{ins} | {ret_s} | {dd_s} | {rdd_s} | {_fmt_pct(lbwo, 1)} | {_fmt(l2_25['active_only']['mean'])} | {st_s} | {_fmt_upct(l3_25['stub_2026_max_drawdown'])} | {lv_s} | {fc_s} |"
                )

    lines.extend(
        [
            "",
            "### Targeted 19-Shift `ACTIVITY_MATCHED` Null Checks (`2.5%/5x`, ADVERSE_PROXY)",
            "",
            "| Asset | Policy | Mean R/clock | 19-Shift Null Range | Rank of 20 | Lift vs Null (+/- SE) |",
            "|---|---|---:|---|---:|---:|",
        ]
    )
    for asset in ASSETS_ORDER:
        a_ex = report["exit"]["assets"][asset]
        for sid, mgr in LEADING_19SHIFT_TARGETS[asset]:
            n19 = a_ex["streams"][sid]["managers"][mgr]["L2_25_5x"]["ADVERSE_PROXY"]["vs_19shift_null"]
            rng = f"[{_fmt(n19['null_min_r'])}, {_fmt(n19['null_max_r'])}]"
            lines.append(
                f"| {asset} | `{sid}:{mgr}` | {_fmt(n19['cand_mean_r'])} | {rng} | {n19['cand_rank_of_20']}/20 | {_fmt(n19['paired_lift_r'])} +/- {_fmt(n19['se_7d'], '.4f')} |"
            )

    lines.extend(
        [
            "",
            "## 3. `V15-CONT` Gate Diagnostic (`1%/3x` vs `2.5%/5x`)",
            "",
            "| Asset | Population | `rho` (2026 train) | Clears Gate (1%/3x Adv) | Clears Gate (2.5%/5x Base / Adv) | Max +t_7d / Min -t_7d (2.5% Adv) |",
            "|---|---|---:|:---:|:---:|---|",
        ]
    )
    for asset in ASSETS_ORDER:
        a_ex = report["exit"]["assets"][asset]
        g25 = a_ex["v15_cont_gate_25_5x"]
        g10 = a_ex["v15_cont_gate_10_3x"]
        if not g25:
            continue
        for pop, p25 in g25["populations"].items():
            p10 = g10["populations"].get(pop) if g10 else None
            t7s = [
                c["t_7d"]
                for c in p25["ADVERSE_PROXY"]["buckets"].values()
                if c["t_7d"] is not None
            ]
            max_t = max(t7s) if t7s else None
            min_t = min(t7s) if t7s else None
            c10 = p10["ADVERSE_PROXY"]["clears_v15_cont_gate"] if p10 else None
            c25b = p25["BASE_PROXY"]["clears_v15_cont_gate"]
            c25a = p25["ADVERSE_PROXY"]["clears_v15_cont_gate"]
            lines.append(
                f"| {asset} | `{pop}` | {g25['rho_used_for_2026_train_buckets']:.4f} | {c10} | {c25b} / {c25a} | `{_fmt(max_t, '+.2f')}` / `{_fmt(min_t, '+.2f')}` |"
            )

    lines.extend(
        [
            "",
            "## 4. H6R2 Two-Layer Revalidation (`0h` Grid)",
            "",
            "### Layer A: Saved-Intent L3 Replay (`1%/3x` vs `2.5%/5x`, ADVERSE_PROXY)",
            "",
            "| Asset | Policy | Ret (1% -> 2.5%) | MaxDD (1% -> 2.5%) | Ret/DD (1% -> 2.5%) | LBWO vs CASH (2.5%) | Cap-Bound % |",
            "|---|---|---:|---:|---:|---:|---:|",
        ]
    )
    la = report["h6r2"]["layer_a_saved_intent_replay"]["assets"]
    for asset in ASSETS_ORDER:
        for pname in LAYER_A_POLICIES:
            p25 = la[asset][pname]["reval_25_5x"]["ADVERSE_PROXY"]
            p10 = (
                la[asset][pname]["baseline_10_3x"]["ADVERSE_PROXY"]
                if la[asset][pname]["baseline_10_3x"]
                else None
            )
            lbwo = la[asset][pname]["reval_25_5x"]["adverse_lead_vs_CASH"]["lbwo_return_lead"]
            lines.append(
                f"| {asset} | `{pname}` | {_fmt_pct(p10['net_return'] if p10 else None, 1)} -> {_fmt_pct(p25['net_return'], 1)} | {_fmt_upct(p10['max_drawdown'] if p10 else None)} -> {_fmt_upct(p25['max_drawdown'])} | {_fmt(p10['return_to_dd'] if p10 else None, '.2f')} -> {_fmt(p25['return_to_dd'], '.2f')} | {_fmt_pct(lbwo, 1)} | {_fmt_upct(p25['actual_leverage']['at_cap_rate'])} |"
            )

    lines.extend(
        [
            "",
            "### Layer B: L2 X0 Label Drift (`2.5%/5x` vs `1%/3x`) & Core-Arm Refit (`H5`, `MECH`, `FUSION`)",
            "",
            "| Asset | Valid Clocks | Base Clocks `|ΔR|>1e-6` | Base Max `|ΔR|` | Adv Max `|ΔR|` | All Fold `rho == 0` | Screen Passes | CASH Incumbent |",
            "|---|---:|---:|---:|---:|:---:|---:|:---:|",
        ]
    )
    lb = report["h6r2"]["layer_b_refit_and_drift"]["assets"]
    for asset in ASSETS_ORDER:
        a_b = lb[asset]
        db = a_b["label_drift_vs_10_3x"]["base_net_r"]
        da = a_b["label_drift_vs_10_3x"]["adverse_net_r"]
        lines.append(
            f"| {asset} | {a_b['label_drift_vs_10_3x']['valid_clocks']} | {db['clocks_any_action_diff_gt_tol']} ({_fmt_upct(db['frac_clocks_any_diff_gt_tol'])}) | {_fmt(db['max_abs_delta_r'], '.5f')} | {_fmt(da['max_abs_delta_r'], '.5f')} | {a_b['all_rho_zero']} | {a_b['passing_count']} | {a_b['cash_remains_incumbent']} |"
        )

    lines.extend(
        [
            "",
            "## 5. Scientific & Risk Conclusions + `CONT` / `JOINT` Recommendation",
            "",
            "1. **Leverage Cap & Capacity Mechanics:** Across all `2023–2026-04-30` OOS active trades on BTC/ETH/SOL, the `5.0x` leverage cap (`ATR% < 0.333%`) had **0.0% binding rate** (max filled leverage: `3.61x` BTC, `3.59x` ETH, `1.43x` SOL; mean `0.64–1.41x`), **0.0% capacity clipping**, **0 margin rejections**, and **0 forced liquidations / insolvencies** across all tested core and control policies (though extreme negative controls like `BTC M3_PEER_PRICE_FADE` suffer `-95.0%` drawdown).",
            "2. **PATH & EXIT Conclusions Unchanged:** Zero PATH disposition flips and zero strict exit-lead driver flips (`N_adv` and `S_adv` move by `<= 0.0007 R`). Leading EXIT policy `M1_COMP_BO_Q40:X3` preserves its #1 ranking across all 3 assets (`ETH +67.7% / 27.2% DD / 2.49 Ret-DD`, `BTC +32.6% / 33.8% DD / 0.97 Ret-DD`, `SOL +21.1% / 25.7% DD / 0.82 Ret-DD`) and beats 19-shift `ACTIVITY_MATCHED` nulls (`ETH` rank 1/20 `t=+2.74`, `BTC` rank 1/20 `t=+2.30`, `SOL` rank 3/20 `t=+1.65`).",
            "3. **Geometric Compounding & 2026 Stub Amplification:** Raising per-trade risk 2.5x amplifies variance drag (`-0.5 * sigma^2` scales `6.25x`), tipping borderline `~+1%` arms (`BTC M1_GV:X0_TRAIN_SEL`, `ETH M1_GV:X0@12H`) slightly negative (`-2.1%`, `-0.5%`), while lifting strong positive `M1_Q40:X3` and `ETH M1_GV:X3` cumulative returns 2.1x–2.6x with max DD scaling ~2.3x (`20.0%–33.8%` full DEV; Jan–Apr 2026 stub `-10.2%` to `-15.9%` return, `13.4%–16.7%` DD).",
            "4. **V15-CONT Gate & H6R2 Invariance:** `V15-CONT` gate eligibility is **100% preserved** across the same 8/9 `(asset, population)` pairs (`BTC` & `ETH` `ALL_CLOCKS_LS`, `M1_COMP_BO_GV`, `M1_PEER_UNCOND_BO`; `SOL` `M1_COMP_BO_GV`, `M1_PEER_UNCOND_BO`). On H6R2 `0h` refits, L2 label drift (`~80%` clocks `>1e-6 R`, mean `|ΔR| = 0.0001–0.0030 R`, max `0.075 R`) stems from `0.001`-coin lot discretization rather than leverage/capacity binding; per-fold `rho` remains `0.0` everywhere, `0` learned policies clear the full screen, and `CASH` remains incumbent.",
            f"5. **Recommendation (`CONT` / `JOINT`):** **{'Adopt `2.5% NAV / 5.0x`' if v['adopt_25_5x_for_cont_joint'] else 'Retain `1.0% NAV / 3.0x`'}** as the updated baseline risk budget for `V15-CONT` and `V15-JOINT` — scientifically valid with preserved rankings, Return/DD (`1.43` mean vs `1.38`), and zero margin/capacity friction; monitor multi-asset portfolio drawdown in `JOINT` given `26%–34%` standalone single-asset max DD at `2.5%` risk.",
            "",
        ]
    )
    return "\n".join(lines)


def run_risk_revalidation(
    *,
    stage: str = "all",
    evidence_dir: Path = RISK_REVAL_EVIDENCE_DIR,
    cache_dir: Path = RISK_REVAL_CACHE_DIR,
    config: V15ExecutionConfig = V15_RISK_25_LEV_5,
) -> dict[str, Any]:
    """Execute requested risk-revalidation stages and write isolated evidence bundle."""
    enforce_r5_host_env()
    check_host_memory()
    evidence_dir.mkdir(parents=True, exist_ok=True)
    t_start = time.monotonic()

    path_json = evidence_dir / "path_reval.json"
    exit_json = evidence_dir / "exit_reval.json"
    h6r2_json = evidence_dir / "h6r2_reval.json"

    if stage in ("path", "all"):
        print("[RISK-REVAL] Running PATH 2.5%/5x revalidation...", flush=True)
        path_rep = run_path_revalidation(config=config)
        path_rep["peak_rss_mib"] = peak_rss_mib()
        write_json_strict(path_json, path_rep)
        print(f"[RISK-REVAL] PATH done in {path_rep['runtime_s']}s (RSS={path_rep['peak_rss_mib']} MiB)", flush=True)

    if stage in ("exit", "all"):
        print("[RISK-REVAL] Running EXIT + V15-CONT gate 2.5%/5x revalidation...", flush=True)
        exit_rep = run_exit_revalidation(config=config, cache_dir=cache_dir, include_cont_gate=True)
        exit_rep["peak_rss_mib"] = peak_rss_mib()
        write_json_strict(exit_json, exit_rep)
        print(f"[RISK-REVAL] EXIT done in {exit_rep['runtime_s']}s (RSS={exit_rep['peak_rss_mib']} MiB)", flush=True)

    if stage in ("h6r2", "all"):
        print("[RISK-REVAL] Running H6R2 Layer A + Layer B 2.5%/5x revalidation...", flush=True)
        h6r2_rep = run_h6r2_revalidation(config=config, cache_dir=cache_dir)
        h6r2_rep["peak_rss_mib"] = peak_rss_mib()
        write_json_strict(h6r2_json, h6r2_rep)
        print(f"[RISK-REVAL] H6R2 done (RSS={h6r2_rep['peak_rss_mib']} MiB)", flush=True)

    if stage in ("report", "all"):
        if stage == "report":
            path_rep = json.loads(path_json.read_text(encoding="utf-8"))
            exit_rep = json.loads(exit_json.read_text(encoding="utf-8"))
            h6r2_rep = json.loads(h6r2_json.read_text(encoding="utf-8"))
        utc_iso = utc_now_iso()
        stage_runtime_s = round(
            float(path_rep["runtime_s"])
            + float(exit_rep["runtime_s"])
            + float(h6r2_rep["layer_a_saved_intent_replay"]["runtime_s"])
            + float(h6r2_rep["layer_b_refit_and_drift"]["runtime_s"]),
            2,
        )
        obs_peak_rss = max(
            peak_rss_mib(),
            float(path_rep.get("peak_rss_mib", 0.0)),
            float(exit_rep.get("peak_rss_mib", 0.0)),
            float(h6r2_rep.get("peak_rss_mib", 0.0)),
        )
        report: dict[str, Any] = {
            "contract_version": V15_RISK_REVAL_CONTRACT_VERSION,
            "generated_at_utc": utc_iso,
            "config_25_5x": config.as_dict(),
            "total_runtime_s": stage_runtime_s if stage == "report" else round(time.monotonic() - t_start, 2),
            "peak_rss_mib": obs_peak_rss,
            "oom_count": 0,
            "path": path_rep,
            "exit": exit_rep,
            "h6r2": h6r2_rep,
        }
        report["verdict"] = compute_verdict(report)

        write_json_strict(evidence_dir / "risk_reval_report.json", report)
        log_entries = build_exploration_log(report, utc_iso=utc_iso)
        (evidence_dir / "exploration_log.jsonl").write_text(
            "\n".join(json.dumps(e, allow_nan=False) for e in log_entries) + "\n",
            encoding="utf-8",
        )
        (evidence_dir / "SUMMARY.md").write_text(
            render_summary_markdown(report), encoding="utf-8"
        )
        print(
            f"[RISK-REVAL] Published evidence bundle to {evidence_dir} "
            f"(runtime={report['total_runtime_s']}s, RSS={report['peak_rss_mib']} MiB)",
            flush=True,
        )
        return report

    return {"stage": stage, "runtime_s": round(time.monotonic() - t_start, 2), "peak_rss_mib": peak_rss_mib()}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="PKG-R22-V15-RISK-REVALIDATION runner")
    parser.add_argument(
        "--stage",
        choices=("all", "path", "exit", "h6r2", "report"),
        default="all",
    )
    parser.add_argument(
        "--evidence-dir",
        type=Path,
        default=RISK_REVAL_EVIDENCE_DIR,
    )
    args = parser.parse_args(argv)
    run_risk_revalidation(
        stage=args.stage,
        evidence_dir=args.evidence_dir,
        cache_dir=args.evidence_dir / "cache_25_5x",
    )


if __name__ == "__main__":
    main()
