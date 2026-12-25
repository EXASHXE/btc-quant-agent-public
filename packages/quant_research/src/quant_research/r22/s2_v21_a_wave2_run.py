"""Consolidated Wave 2 Lane A offline Linux DEV runner (V21-A-ML-HOLD + V21-A-EXEC-MICRO + STRESS-S3).

Invoke strictly under the shared host lock with single-thread math envs pinned to 1:
  flock -x -w 180 /tmp/quant-wave-d-heavy.lock env TRADE_MODE=DISABLED \\
    OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 \\
    NUMEXPR_NUM_THREADS=1 ARROW_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1 \\
    python -m quant_research.r22.s2_v21_a_wave2_run
"""

from __future__ import annotations

import json
import math
import multiprocessing as mp
import os
import subprocess
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

from .._common import ResearchError
from .s2_v15_cont_contracts import oom_count
from .s2_v15_exec_contracts import DEV_CUTOFF_MS, OOS_START_MS
from .s2_v15_risk_reval_contracts import check_host_memory, enforce_r5_host_env, peak_rss_mib
from .s2_v15_short72_contracts import (
    ASSETS,
    COSTS,
    EXPECTED_OOS_72H_CLOCKS,
    LAST_OOS_72H_CLOCK_MS,
    PURGE_72H_MS,
    sha256_file,
)
from .s2_v20_port_risk import TIERS
from .s2_v20_port_study import load_inputs
from .s2_v21_a_exec_micro import (
    EXEC_MICRO_FINALISTS,
    EXEC_MICRO_TTLS,
    MakerExecConfig,
    evaluate_exec_micro_gate,
    simulate_portfolio_exec_micro,
)
from .s2_v21_a_ml_hold import (
    ML2_FOLDS,
    ML2_MODEL_NAMES,
    ML2_PARENT_VARIANTS,
    WAVE1_EVIDENCE_DIR,
    evaluate_ml2_fixed_entry_attribution,
    evaluate_ml2_hard_gates,
    fit_ml2_expanding_cv,
    load_wave1_ml2_inputs,
    simulate_v21_ml2,
    verify_ml2_native_parity,
)
from .s2_v21_a_path_diag import load_dev_flow_5m, write_parquet_strict
from .s2_v21_a_port import VARIANT_BY_NAME, paired_v21, score_v21, simulate_v21, variant_signals_v21
from .s2_v21_a_stress import (
    STRESS_16_PATHS,
    STRESS_BASE_FINALISTS,
    evaluate_stress_finalist_verdict,
    run_stress_s3_for_finalist,
    verify_stress_native_parity,
)

BASE, ADV = COSTS

OUT_DIR = Path("/root/workspace/quant/evidence/PKG-R22-V21-A-WAVE2-20261218")
REPO_ROOT = Path(__file__).resolve().parents[5]

SOURCE_FILES_REL: tuple[str, ...] = (
    "packages/quant_research/src/quant_research/r22/s2_v21_a_ml_hold.py",
    "packages/quant_research/src/quant_research/r22/s2_v21_a_exec_micro.py",
    "packages/quant_research/src/quant_research/r22/s2_v21_a_stress.py",
    "packages/quant_research/src/quant_research/r22/s2_v21_a_wave2_run.py",
    "packages/quant_research/tests/test_r22_s2_v21_a_wave2.py",
)

# Inherited read-only across Linux fork workers to avoid pickling/reloading tapes.
_SHARED: dict[str, Any] = {}


def _sanitize_json(obj: Any) -> Any:
    if isinstance(obj, float):
        return None if (math.isnan(obj) or math.isinf(obj)) else obj
    if isinstance(obj, dict):
        return {k: _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    return obj


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        json.dump(_sanitize_json(payload), fh, allow_nan=False, separators=(",", ":"))
        fh.write("\n")


def _git_rev(ref: str) -> str:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "rev-parse", ref],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        return out.strip()
    except (subprocess.SubprocessError, OSError):
        return "UNKNOWN"


def _fmt_pct(v: float | None, digits: int = 2) -> str:
    return "—" if v is None else f"{100.0 * v:.{digits}f}%"


def _fmt_num(v: float | None, digits: int = 4) -> str:
    return "—" if v is None else f"{v:.{digits}f}"


def _ml2_replay_worker(
    task: tuple[str, str],
) -> tuple[str, str, dict[str, Any], list[dict[str, Any]], int, float]:
    mname, pname = task
    tapes = _SHARED["tapes"]
    flows = _SHARED["flows"]
    baseline = _SHARED["baseline"]
    sched = _SHARED["ml2_schedules"][mname]
    cv_summary = _SHARED["ml2_cv_summary"]
    fixed_attr = _SHARED["ml2_fixed_attr"][mname][ADV]
    parent_adv_run = _SHARED["ml2_parent_runs"][pname][ADV]
    parent_adv_st = _SHARED["ml2_parent_stats"][pname][ADV]
    parent_adv_cv = _SHARED["ml2_parent_curves"][pname][ADV]
    parent_base_st = _SHARED["ml2_parent_stats"][pname][BASE]

    var = VARIANT_BY_NAME[pname]
    spec = TIERS[var.tier]

    ml2_adv_run, ml2_adv_meta = simulate_v21_ml2(
        tapes, flows, baseline, spec, sched, adverse=True, batch_weight=var.batch_weight
    )
    ml2_adv_st, ml2_adv_cv = score_v21(ml2_adv_run, tapes, spec)

    ml2_base_run, ml2_base_meta = simulate_v21_ml2(
        tapes, flows, baseline, spec, sched, adverse=False, batch_weight=var.batch_weight
    )
    ml2_base_st, _ = score_v21(ml2_base_run, tapes, spec)

    parity = verify_ml2_native_parity(
        tapes, flows, ml2_adv_run, parent_adv_run, sched, label=f"{mname}:{pname}:ADV"
    )
    gate_eval = evaluate_ml2_hard_gates(
        model_name=mname,
        parent_name=pname,
        parent_adv_stats=parent_adv_st,
        parent_adv_curves=parent_adv_cv,
        parent_adv_run=parent_adv_run,
        parent_base_stats=parent_base_st,
        ml2_adv_stats=ml2_adv_st,
        ml2_adv_curves=ml2_adv_cv,
        ml2_adv_run=ml2_adv_run,
        ml2_adv_meta=ml2_adv_meta,
        ml2_base_stats=ml2_base_st,
        parity_receipts=parity,
        cv_summary=cv_summary,
        fixed_attr_adv=fixed_attr,
    )
    gate_eval["base_meta"] = ml2_base_meta
    return mname, pname, gate_eval, parity, os.getpid(), peak_rss_mib()


def _exec_micro_worker(fname: str) -> tuple[str, dict[str, Any], int, float]:
    tapes = _SHARED["tapes"]
    baseline = _SHARED["baseline"]
    variant = VARIANT_BY_NAME[fname]
    sigs = variant_signals_v21(variant, baseline)

    primary_cfgs = [
        MakerExecConfig("TAKER_ADV", ttl_bars=0, eligible_exit_mode="TAKER_ONLY"),
        *(
            MakerExecConfig(f"MAKER_TTL{ttl}", ttl_bars=ttl, eligible_exit_mode="SCHEDULED_ONLY")
            for ttl in EXEC_MICRO_TTLS
        ),
    ]
    diag_cfgs = [
        MakerExecConfig(
            "DIAG_PLUS_TRAIL_TTL2",
            ttl_bars=2,
            eligible_exit_mode="SCHEDULED_PLUS_TRAIL",
            diagnostic_only=True,
        ),
        MakerExecConfig(
            "DIAG_PASSIVE_ENTRY_NO_CHASE_TTL2",
            ttl_bars=2,
            eligible_exit_mode="TAKER_ONLY",
            passive_entry_mode="PASSIVE_NO_CHASE",
            diagnostic_only=True,
        ),
        MakerExecConfig(
            "DIAG_PASSIVE_ENTRY_CHASE_TTL2",
            ttl_bars=2,
            eligible_exit_mode="TAKER_ONLY",
            passive_entry_mode="PASSIVE_CHASE",
            diagnostic_only=True,
        ),
    ]

    primary_arms: dict[str, Any] = {}
    for cfg in primary_cfgs:
        _, micro = simulate_portfolio_exec_micro(tapes, sigs, variant, cfg)
        primary_arms[cfg.name] = micro

    taker_stats = primary_arms["TAKER_ADV"]["stats"]
    gates_by_ttl: dict[str, Any] = {}
    for ttl in EXEC_MICRO_TTLS:
        arm_name = f"MAKER_TTL{ttl}"
        gates_by_ttl[arm_name] = evaluate_exec_micro_gate(
            taker_stats, primary_arms[arm_name]["stats"]
        )

    best_ttl_name = max(
        (f"MAKER_TTL{ttl}" for ttl in EXEC_MICRO_TTLS),
        key=lambda k: primary_arms[k]["stats"]["net_return"],
    )

    diag_arms: dict[str, Any] = {}
    for dcfg in diag_cfgs:
        _, dmicro = simulate_portfolio_exec_micro(tapes, sigs, variant, dcfg)
        dmicro["comparison_vs_taker"] = evaluate_exec_micro_gate(taker_stats, dmicro["stats"])
        diag_arms[dcfg.name] = dmicro

    payload = {
        "primary_arms": primary_arms,
        "gates_by_ttl": gates_by_ttl,
        "best_ttl_arm": best_ttl_name,
        "finalist_verdict": gates_by_ttl[best_ttl_name]["verdict"],
        "diagnostic_arms": diag_arms,
    }
    return fname, payload, os.getpid(), peak_rss_mib()


def _stress_finalist_worker(
    task: tuple[str, str, str | None],
) -> tuple[str, dict[str, dict[str, Any]], dict[str, Any], int, float]:
    label, base_variant_name, ml2_model_name = task
    tapes = _SHARED["tapes"]
    baseline = _SHARED["baseline"]
    flows = _SHARED["flows"]
    sched = _SHARED["ml2_schedules"][ml2_model_name] if ml2_model_name is not None else None
    var = VARIANT_BY_NAME[base_variant_name]
    paths_table, runs_for_parity = run_stress_s3_for_finalist(
        label,
        tapes,
        baseline,
        variant_override=var,
        ml2_schedule=sched,
        flows=flows if sched is not None else None,
    )
    # Run stratified native Decimal lifecycle.py parity inside worker to avoid pickling Trade lists
    parity = verify_stress_native_parity(
        tapes,
        runs_for_parity,
        per_run_cap=5,
        min_distinct_episodes=40,
        ml2_schedule=sched,
        flows=flows if sched is not None else None,
    )
    return label, paths_table, parity, os.getpid(), peak_rss_mib()


def _render_summary_md(report: dict[str, Any]) -> str:
    ml2 = report["v21_a_ml_hold"]
    em = report["v21_a_exec_micro"]
    st = report["stress_s3"]
    host = report["host"]

    lines: list[str] = [
        "# PKG-R22-V21-A-WAVE2 — Sleeve A Convergence Mega-Package (`ML-2` + `EXEC-MICRO` + `STRESS-S3`)",
        "",
        "**Exposed DEV OOS only (`2023-01-01 .. 2026-04-27` UTC, 7,278 aligned 4H clocks) · Purge `74h10m` (`267,000,000 ms`) · Holdout (`>= 2026-05-01 UTC`) 100% locked and unread · `TRADE_MODE=DISABLED`**",
        "",
        "## Executive Verdicts & Trial Accounting (`M_v21`)",
        "",
        f"- **`V21-A-ML-HOLD` (`ML-2 Delta V_t`):** `V21_ML2_LOGISTIC` -> **`{ml2['verdicts']['V21_ML2_LOGISTIC']}`** (`M_v21 +1`); `V21_ML2_TREE` -> **`{ml2['verdicts']['V21_ML2_TREE']}`** (`M_v21 +1`). Passing ML-2 models: `{ml2['passing_models'] or 'NONE (frozen X3 preserved)'}`.",
        f"- **`V21-A-EXEC-MICRO` (Conservative Maker-Exit, `M_v21 +0`):** Overall -> **`{em['overall_verdict']}`** ("
        + ", ".join(
            f"`{fn}`: `{em['finalists'][fn]['finalist_verdict']}` (best `{em['finalists'][fn]['best_ttl_arm']}`)"
            for fn in EXEC_MICRO_FINALISTS
        )
        + ").",
        "- **`STRESS-S3` (16-Path Stress & Parity, `M_v21 +0`):** "
        + ", ".join(
            f"`{fn}` -> **`{st['verdicts'][fn]['recommendation']}`** ({st['verdicts'][fn]['paths_positive_of_16']}/16 positive)"
            for fn in st["finalists"]
        )
        + f"; Native Decimal `lifecycle.py` parity: **{st['parity']['checks']} checks** across **{st['parity']['distinct_episodes']} distinct `(asset, origin_ms)` episodes**, **`{st['parity']['decision_flips']}` decision flips**.",
        "- **Trial Accounting (`M_v21`):** Package increment = **`+2`** (`V21_ML2_LOGISTIC +1`, `V21_ML2_TREE +1`; `V21-A-EXEC-MICRO +0`, `STRESS-S3 +0`). Immutable legacy counters preserved (`M_global=34`, `M_2.0=1`, R2.1 WP4 `seq 2-313`, Registry `v0.3.12`).",
        "",
        "---",
        "",
        "## Part 1 — `V21-A-ML-HOLD`: Post-Entry Incremental Value (`ML-2 Delta V_t`)",
        "",
        "Trained strictly on `ADVERSE_PROXY` `delta_r` (`eligible_policy & label_valid & coverage_ok`), 8 whitelisted causal features (`x1..x8`), per-origin weight summing to `1.0`, zero `path_diagnostics.parquet` reads, and Anti-X4 early de-risking policy (never vetoes frozen `X3`, never extends cap, never modifies BTC `24H+` floor/trail).",
        "",
        "### 1.1 Expanding Origin-Grouped CV Support & Off-Policy Diagnostics",
        "",
        "| Fold | Status | Train Rows / Origins / Groups | Test On-Policy Valid Rows | Test Off-Policy Rows | Logistic On-Policy Corr / NegRate | Tree On-Policy Corr / NegRate |",
        "|:---|:---|---:|---:|---:|---:|---:|",
    ]

    for fname, _, _ in ML2_FOLDS:
        f = ml2["cv"]["folds"][fname]
        l_on = f["V21_ML2_LOGISTIC"]["on_policy_oos"]
        t_on = f["V21_ML2_TREE"]["on_policy_oos"]
        l_str = (
            "INSUFFICIENT_SUPPORT"
            if f["status"] != "ACTIVE"
            else f"{_fmt_num(l_on['corr'], 3)} / {_fmt_pct(l_on['pred_neg_rate'])}"
        )
        t_str = (
            "INSUFFICIENT_SUPPORT"
            if f["status"] != "ACTIVE"
            else f"{_fmt_num(t_on['corr'], 3)} / {_fmt_pct(t_on['pred_neg_rate'])}"
        )
        lines.append(
            f"| `{fname}` | `{f['status']}` | {f['train_rows']} / {f['train_origins']} / {f['train_origin_groups']} "
            f"| {f['test_on_policy_valid_rows']} | {f['test_off_policy_rows']} | {l_str} | {t_str} |"
        )

    lines.extend(
        [
            "",
            "- **Off-Policy Diagnostics (`eligible_cf & ~eligible_policy`, strictly diagnostic):**",
        ]
    )
    for mname in ML2_MODEL_NAMES:
        op = ml2["cv"]["off_policy_diagnostics"][mname]["pooled"]
        lines.append(
            f"  - `{mname}`: `N={op['n_rows']}`, actual mean `delta_r={_fmt_num(op['mean_actual_delta_r'], 4)}`, "
            f"pred mean `delta_v={_fmt_num(op['mean_pred_delta_v'], 4)}`, sign agreement `{_fmt_pct(op['sign_agreement'])}`, "
            f"corr `{_fmt_num(op['corr'], 3)}`."
        )

    lines.extend(
        [
            "",
            "### 1.2 Dual Report (a) — Fixed 889-Entry Exit Attribution (Zero Re-Admission)",
            "",
            "| Model | Cost | Early Exits (4H/8H/12H) | OOS Frozen Mean R | OOS ML-2 Mean R | OOS Delta R (14D t / 28D t) | Top-10% Tail PnL Ret / Flip Rate |",
            "|:---|:---|---:|---:|---:|---:|---:|",
        ]
    )
    for mname in ML2_MODEL_NAMES:
        for cost in (ADV, BASE):
            fa = ml2["fixed_889_entry_attribution"][mname][cost]
            b14 = fa["oos_block_14d"]["t_stat"]
            b28 = fa["oos_block_28d"]["t_stat"]
            tl = fa["top10_tail_oos"]
            byh = fa["early_exits_by_h"]
            ex_str = (
                f"{fa['early_exits']} ({byh.get('4H', 0)}/{byh.get('8H', 0)}/{byh.get('12H', 0)})"
            )
            lines.append(
                f"| `{mname}` | `{cost}` | {ex_str} | {_fmt_num(fa['mean_r_frozen_oos'], 4)} "
                f"| {_fmt_num(fa['mean_r_ml2_oos'], 4)} "
                f"| {fa['delta_mean_r_oos']:+.4f} (`{_fmt_num(b14, 2)}` / `{_fmt_num(b28, 2)}`) "
                f"| {_fmt_pct(tl['pnl_retention'])} / {_fmt_pct(tl['flipped_non_profitable_rate'])} |"
            )

    lines.extend(
        [
            "",
            "### 1.3 Dual Report (b) — Full Signal-Calendar Re-Admission & 9-Gate Hard Kill Table (Determines Final Verdict)",
            "",
            "| Model / Parent | Adv Ret (ML2 vs Par) | Adv MaxDD (ML2 vs Par) | Adv R/DD Lift | Opp R Lift (14D t / 28D t) | OOS Pos / Ex-Best | Top-10% Ret / Flip | Paired LBWO | Base Sign | Re-Adm (+New/-Disp) | Gates | Verdict |",
            "|:---|---:|---:|---:|---:|---:|---:|---:|:---:|---:|---:|:---|",
        ]
    )
    for mname in ML2_MODEL_NAMES:
        for pname in ML2_PARENT_VARIANTS:
            ev = ml2["full_signal_calendar_replay"][mname][pname]
            m = ev["metrics"]
            g = ev["gates"]
            b14t = m["oos_per_opp_block_14d"]["t_stat"]
            b28t = m["oos_per_opp_block_28d"]["t_stat"]
            tl = m["top10_tail_full_replay"]
            ra = m["readmission"]
            lines.append(
                f"| `{mname}` on `{pname}` "
                f"| {_fmt_pct(m['ml2_adv_net_return'])} vs {_fmt_pct(m['parent_adv_net_return'])} "
                f"| {_fmt_pct(m['ml2_adv_max_dd'])} vs {_fmt_pct(m['parent_adv_max_dd'])} "
                f"| {_fmt_pct(m['adv_rdd_lift'])} "
                f"| {m['oos_per_opp_r_delta_mean']:+.4f} (`{_fmt_num(b14t, 2)}` / `{_fmt_num(b28t, 2)}`) "
                f"| `{m['oos_positive_periods']}/4` / `{_fmt_pct(m['ex_best_delta_sum'])}` "
                f"| {_fmt_pct(tl['pnl_retention'])} / {_fmt_pct(tl['flipped_non_profitable_rate'])} "
                f"| {_fmt_pct(m['paired_lbwo']['paired_lbwo_rel'])} "
                f"| {g['g9_base_agrees_positive']} "
                f"| +{ra['newly_admitted_count']}/-{ra['displaced_count']} "
                f"| `{ev['gates_passed']}/{ev['gates_total']}` "
                f"| **`{ev['verdict']}`** |"
            )

    lines.extend(
        [
            "",
            "---",
            "",
            "## Part 2 — `V21-A-EXEC-MICRO`: Conservative Maker-Exit Micro-Simulator (ADVERSE_PROXY)",
            "",
            "> **OHLC Queue Caveat:** " + em["ohlc_queue_caveat"],
            "",
            "### 2.1 Primary Arm (`SCHEDULED_ONLY`: Passive Post-Only on `X3_INVAL_*` & `TIME`; All Stops & Entries on 10 bp Taker)",
            "",
            "| Finalist | Arm | Maker Fill Rate | Timeout Rate | Timeout Adv Sel (Mean / Med bps) | Prot Coll | Blended Cost (bp/s) | Adv Net Ret | Rel Ret Lift | Adv MaxDD | Adv R/DD | Worst Yr Delta (pp) | Verdict |",
            "|:---|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|:---|",
        ]
    )
    for fname in EXEC_MICRO_FINALISTS:
        fdata = em["finalists"][fname]
        for arm_name in ("TAKER_ADV", *(f"MAKER_TTL{t}" for t in EXEC_MICRO_TTLS)):
            arm = fdata["primary_arms"][arm_name]
            s = arm["stats"]
            if arm_name == "TAKER_ADV":
                rel_str, wyr_str, v_str = "—", "—", "`BASELINE`"
            else:
                g = fdata["gates_by_ttl"][arm_name]
                rel_str = _fmt_pct(g["relative_net_return_lift"])
                wyr_str = f"{g['worst_year_delta_pp']:+.2f}"
                v_str = f"**`{g['verdict']}`**"
            lines.append(
                f"| `{fname}` | `{arm_name}` | {_fmt_pct(arm['maker_fill_rate'])} "
                f"| {_fmt_pct(arm['timeout_fallback_rate'])} "
                f"| {_fmt_num(arm['timeout_adverse_selection_mean_bps'], 2)} / {_fmt_num(arm['timeout_adverse_selection_median_bps'], 2)} "
                f"| {arm['protective_collision_during_ttl_count']} "
                f"| {_fmt_num(arm['blended_effective_cost_bp_side'], 2)} "
                f"| {_fmt_pct(s['net_return'])} | {rel_str} | {_fmt_pct(s['max_dd'])} "
                f"| {_fmt_num(s['return_over_dd'], 2)} | {wyr_str} | {v_str} |"
            )

    lines.extend(
        [
            "",
            "### 2.2 Secondary Diagnostic Arms (Strictly Diagnostic — Separate From Primary Gate)",
            "",
            "| Finalist | Diagnostic Arm | Trades | Maker Fills | Timeout/Expired | Blended Cost (bp/s) | Adv Net Ret | Rel Lift vs Taker | Adv MaxDD | Adv R/DD |",
            "|:---|:---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for fname in EXEC_MICRO_FINALISTS:
        fdata = em["finalists"][fname]
        for dname, darm in fdata["diagnostic_arms"].items():
            s = darm["stats"]
            cmp_g = darm["comparison_vs_taker"]
            mf = (
                darm["entry_maker_fills"]
                if darm["passive_entry_mode"] != "TAKER"
                else darm["maker_full_fills"]
            )
            te = (
                darm["entry_expired_unfilled"] + darm["entry_timeout_chases"]
                if darm["passive_entry_mode"] != "TAKER"
                else darm["timeout_fallback_count"]
            )
            lines.append(
                f"| `{fname}` | `{dname}` | {s['trades']} | {mf} | {te} "
                f"| {_fmt_num(darm['blended_effective_cost_bp_side'], 2)} "
                f"| {_fmt_pct(s['net_return'])} | {_fmt_pct(cmp_g['relative_net_return_lift'])} "
                f"| {_fmt_pct(s['max_dd'])} | {_fmt_num(s['return_over_dd'], 2)} |"
            )

    lines.extend(
        [
            "",
            "---",
            "",
            "## Part 3 — `STRESS-S3`: 16-Path Stress Matrix & Native Decimal Parity",
            "",
            "| Path ID | Stress Scenario | "
            + " | ".join(f"`{fn}` (Ret / MaxDD)" for fn in st["finalists"])
            + " |",
            "|:---|:---|" + "---:|" * len(st["finalists"]),
        ]
    )
    for pspec in STRESS_16_PATHS:
        pid = pspec.path_id
        cells = []
        for fn in st["finalists"]:
            row = st["paths_by_finalist"][fn][pid]
            extra = f" [{row['worst_drop_label']}]" if pid == "P16_ROBUST_SINGLE_ASSET_DROP" else ""
            cells.append(f"{_fmt_pct(row['net_return'])} / {_fmt_pct(row['max_dd'])}{extra}")
        lines.append(f"| `{pid}` | {pspec.description} | " + " | ".join(cells) + " |")

    lines.extend(
        [
            "",
            "### 3.1 Single-Asset Drop Sub-Table (`P16`, `ADVERSE_PROXY`)",
            "",
            "| Finalist | `ex-BTC` (Ret / MaxDD / Trades) | `ex-ETH` (Ret / MaxDD / Trades) | `ex-SOL` (Ret / MaxDD / Trades) | Worst Drop |",
            "|:---|---:|---:|---:|:---|",
        ]
    )
    for fn in st["finalists"]:
        p16 = st["paths_by_finalist"][fn]["P16_ROBUST_SINGLE_ASSET_DROP"]
        sub = p16["sub_table"]
        lines.append(
            f"| `{fn}` "
            f"| {_fmt_pct(sub['ex-BTC']['net_return'])} / {_fmt_pct(sub['ex-BTC']['max_dd'])} / {sub['ex-BTC']['trades']} "
            f"| {_fmt_pct(sub['ex-ETH']['net_return'])} / {_fmt_pct(sub['ex-ETH']['max_dd'])} / {sub['ex-ETH']['trades']} "
            f"| {_fmt_pct(sub['ex-SOL']['net_return'])} / {_fmt_pct(sub['ex-SOL']['max_dd'])} / {sub['ex-SOL']['trades']} "
            f"| `{p16['worst_drop_label']}` |"
        )

    lines.extend(
        [
            "",
            "### 3.2 Finalist Recommendations & Parity Receipt",
            "",
            "| Finalist | Paths > 0 | Worst Exec Stress | Worst Overall Path | V2.1 Target (`DD<30%` / `BE>=18bp`) | Recommendation |",
            "|:---|---:|---:|---:|:---:|:---|",
        ]
    )
    for fn in st["finalists"]:
        v = st["verdicts"][fn]
        te = v["v21_target_envelope"]
        lines.append(
            f"| `{fn}` | `{v['paths_positive_of_16']}/16` "
            f"| `{v['worst_exec_stress_path']}` ({_fmt_pct(v['worst_exec_stress_return'])}) "
            f"| `{v['worst_overall_path']}` ({_fmt_pct(v['worst_overall_return'])}) "
            f"| `{te['adv_max_dd_lt_30pct']}` / `{te['adv_be_ge_18bp']}` "
            f"| **`{v['recommendation']}`** |"
        )

    lines.extend(
        [
            "",
            f"- **Native Decimal `lifecycle.py` Parity:** `{st['parity']['checks']}` checks across `{st['parity']['distinct_episodes']}` distinct `(asset, origin_ms)` episodes (`min >= 40`), **`{st['parity']['decision_flips']}` decision flips**; strata = `{st['parity']['by_category']}`.",
            "- **Baseline Pairing Note:** `PORT_MOD_175+BATCH` and `PORT_MOD_175+BATCH+SOL_SUB` have zero pinned-vs-unpinned clipping differences (`+172.28%` and `+192.43%` ADV); `PORT_AGG_75+BATCH` unpinned ADV baseline (`+276.40%`) differs slightly from Wave 1 BASE-pinned ADV (`+272.05%`) on 5x leverage boundary clips and is used unpinned here for exact apples-to-apples stress & ML-2 re-admission comparison.",
            "",
            "---",
            "",
            "## R5 Host Resource & Provenance Receipt",
            "",
            f"- `max_workers = {host['max_workers']}`, `workers = {host['workers']}`, `mem_available_mib = {host['mem_available_mib']}`, `peak_rss_mib = {host['peak_rss_mib']}`, `oom_kill_delta = {host['oom_kill_delta']}`, `elapsed_s = {host['elapsed_s']}`.",
            f"- Git commit: `{report['git_commit']}` (parent `{report['git_parent']}`).",
        ]
    )
    return "\n".join(lines) + "\n"


def main() -> None:
    enforce_r5_host_env()
    t_start, oom_start, mem_avail = time.monotonic(), oom_count(), check_host_memory()
    if mem_avail is None:
        mem_avail = 4096.0
    max_workers = min(6, max(1, int((mem_avail - 1536) // 700)))
    print(
        f"[V21-A-WAVE2] Loading DEV inputs, max_workers={max_workers}, mem_avail={mem_avail:.1f} MiB",
        flush=True,
    )

    tapes, baseline, _, _, audit = load_inputs()
    flows = {a: load_dev_flow_5m(a) for a in ASSETS}
    origins_df, _, cp_df = load_wave1_ml2_inputs(WAVE1_EVIDENCE_DIR)
    print(
        f"[V21-A-WAVE2] Loaded 5m tapes, Q40 streams, Flow5m, and Wave 1 checkpoints ({len(cp_df)} rows)",
        flush=True,
    )

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    peaks: dict[int, float] = {}

    # ------------------------------------------------------------------
    # Part 1: V21-A-ML-HOLD (Expanding CV + Fixed 889 + Full Re-Admission)
    # ------------------------------------------------------------------
    t1 = time.monotonic()
    ml2_schedules, oof_df, ml2_cv_summary = fit_ml2_expanding_cv(cp_df)

    # Paired PORT_AGG_75 reference for fixed 889-entry attribution (zero path_diagnostics reads)
    agg_runs, _ = paired_v21(tapes, baseline, VARIANT_BY_NAME["PORT_AGG_75"])
    ml2_fixed_attr = evaluate_ml2_fixed_entry_attribution(
        cp_df, origins_df, agg_runs, ml2_schedules, tapes, flows
    )

    # Precompute parent baseline runs for PORT_AGG_75+BATCH & PORT_MOD_175+BATCH
    ml2_parent_runs: dict[str, dict[str, Any]] = {}
    ml2_parent_stats: dict[str, dict[str, Any]] = {}
    ml2_parent_curves: dict[str, dict[str, Any]] = {}
    for pname in ML2_PARENT_VARIANTS:
        var = VARIANT_BY_NAME[pname]
        spec = TIERS[var.tier]
        ml2_parent_runs[pname] = {}
        ml2_parent_stats[pname] = {}
        ml2_parent_curves[pname] = {}
        for cost, adv_flag in ((BASE, False), (ADV, True)):
            run = simulate_v21(
                tapes, baseline, spec, adverse=adv_flag, batch_weight=var.batch_weight
            )
            st, cv = score_v21(run, tapes, spec)
            ml2_parent_runs[pname][cost] = run
            ml2_parent_stats[pname][cost] = st
            ml2_parent_curves[pname][cost] = cv

    _SHARED.clear()
    _SHARED.update(
        tapes=tapes,
        flows=flows,
        baseline=baseline,
        ml2_schedules=ml2_schedules,
        ml2_cv_summary=ml2_cv_summary,
        ml2_fixed_attr=ml2_fixed_attr,
        ml2_parent_runs=ml2_parent_runs,
        ml2_parent_stats=ml2_parent_stats,
        ml2_parent_curves=ml2_parent_curves,
    )

    ml2_tasks = [(m, p) for m in ML2_MODEL_NAMES for p in ML2_PARENT_VARIANTS]
    full_replay_results: dict[str, dict[str, Any]] = {m: {} for m in ML2_MODEL_NAMES}
    ml2_parity_receipts: list[dict[str, Any]] = []
    with ProcessPoolExecutor(max_workers=max_workers, mp_context=mp.get_context("fork")) as pool:
        for mname, pname, gate_eval, parity, pid, rss in pool.map(_ml2_replay_worker, ml2_tasks):
            peaks[pid] = max(peaks.get(pid, 0.0), rss)
            full_replay_results[mname][pname] = gate_eval
            ml2_parity_receipts.extend(parity)
            print(
                f"  [ML-2] {mname:18s} on {pname:20s} -> {gate_eval['verdict']} "
                f"({gate_eval['gates_passed']}/{gate_eval['gates_total']} gates) rss={rss:.1f}",
                flush=True,
            )

    ml2_verdicts = {
        m: (
            "KEEP_ML2"
            if all(full_replay_results[m][p]["verdict"] == "KEEP_ML2" for p in ML2_PARENT_VARIANTS)
            else "KILL_ML2"
        )
        for m in ML2_MODEL_NAMES
    }
    passing_ml2 = [m for m, v in ml2_verdicts.items() if v == "KEEP_ML2"]
    ml2_report = {
        "m_v21_increment": {"V21_ML2_LOGISTIC": 1, "V21_ML2_TREE": 1, "total": 2},
        "cv": ml2_cv_summary,
        "fixed_889_entry_attribution": ml2_fixed_attr,
        "full_signal_calendar_replay": full_replay_results,
        "verdicts": ml2_verdicts,
        "passing_models": passing_ml2,
        "parity": {
            "checks": len(ml2_parity_receipts),
            "decision_flips": sum(r["decision_flips"] for r in ml2_parity_receipts),
            "samples": ml2_parity_receipts[:24],
        },
    }
    write_parquet_strict(oof_df, OUT_DIR / "ml2_oof_predictions.parquet")
    print(
        f"[V21-A-WAVE2] Part 1 (ML-2) done in {time.monotonic() - t1:.2f}s -> verdicts={ml2_verdicts}",
        flush=True,
    )

    # ------------------------------------------------------------------
    # Part 2: V21-A-EXEC-MICRO (Conservative Maker-Exit + Diagnostics)
    # ------------------------------------------------------------------
    t2 = time.monotonic()
    em_by_finalist: dict[str, Any] = {}
    with ProcessPoolExecutor(max_workers=max_workers, mp_context=mp.get_context("fork")) as pool:
        for fname, payload, pid, rss in pool.map(_exec_micro_worker, EXEC_MICRO_FINALISTS):
            peaks[pid] = max(peaks.get(pid, 0.0), rss)
            em_by_finalist[fname] = payload
            best_arm = payload["best_ttl_arm"]
            g_best = payload["gates_by_ttl"][best_arm]
            print(
                f"  [EXEC-MICRO] {fname:26s} best={best_arm} lift={g_best['relative_net_return_lift']:+.2%} "
                f"worst_yr={g_best['worst_year_delta_pp']:+.2f}pp -> {payload['finalist_verdict']} rss={rss:.1f}",
                flush=True,
            )

    em_all_pass = all(
        em_by_finalist[fn]["finalist_verdict"] == "ADVANCE_EXEC_MICRO"
        for fn in EXEC_MICRO_FINALISTS
    )
    exec_micro_report = {
        "m_v21_increment": 0,
        "maker_fee_bps": 2.0,
        "taker_cost_bps_per_side": 10.0,
        "ttls_bars": list(EXEC_MICRO_TTLS),
        "finalists": em_by_finalist,
        "overall_verdict": "ADVANCE_EXEC_MICRO" if em_all_pass else "KILL_EXEC_MICRO",
        "ohlc_queue_caveat": (
            "5m OHLC tapes cannot observe sub-bar L2 queue position, orderbook depth, or "
            "Post-Only reject/re-quote retries; strict fill-through penetration (high > limit "
            "or low < limit) requires V21-EXEC-LAB Shadow/live calibration before production sizing."
        ),
    }
    print(
        f"[V21-A-WAVE2] Part 2 (EXEC-MICRO) done in {time.monotonic() - t2:.2f}s -> verdict={exec_micro_report['overall_verdict']}",
        flush=True,
    )

    # ------------------------------------------------------------------
    # Part 3: STRESS-S3 (16-Path Stress & Native Decimal Parity)
    # ------------------------------------------------------------------
    t3 = time.monotonic()
    stress_tasks: list[tuple[str, str, str | None]] = [
        (fn, fn, None) for fn in STRESS_BASE_FINALISTS
    ]
    for mname in passing_ml2:
        stress_tasks.append((f"PORT_MOD_175+BATCH+{mname}", "PORT_MOD_175+BATCH", mname))
    stress_finalists = [t[0] for t in stress_tasks]
    stress_paths_by_finalist: dict[str, dict[str, dict[str, Any]]] = {}
    stress_parity_checks = 0
    stress_parity_flips = 0
    stress_parity_distinct_set: set[tuple[str, int]] = set()
    stress_parity_by_cat: dict[str, int] = {}
    stress_parity_samples: list[dict[str, Any]] = []

    with ProcessPoolExecutor(max_workers=max_workers, mp_context=mp.get_context("fork")) as pool:
        for fname, paths_table, parity, pid, rss in pool.map(_stress_finalist_worker, stress_tasks):
            peaks[pid] = max(peaks.get(pid, 0.0), rss)
            stress_paths_by_finalist[fname] = paths_table
            stress_parity_checks += int(parity["checks"])
            stress_parity_flips += int(parity["decision_flips"])
            for a_key, ms_key in parity["distinct_keys"]:
                stress_parity_distinct_set.add((str(a_key), int(ms_key)))
            for cat, cnt in parity["by_category"].items():
                stress_parity_by_cat[cat] = stress_parity_by_cat.get(cat, 0) + int(cnt)
            stress_parity_samples.extend(parity["samples"])
            print(
                f"  [STRESS-S3] {fname:26s} P04(15bp)={paths_table['P04_COST_STRESS_15BP']['net_return']:+.2%} "
                f"P16(drop)={paths_table['P16_ROBUST_SINGLE_ASSET_DROP']['net_return']:+.2%} "
                f"parity={parity['checks']}({parity['distinct_episodes']} distinct) rss={rss:.1f}",
                flush=True,
            )

    # Note: verify exact >= 40 distinct episodes across combined stratified stress checks
    combined_distinct = len(stress_parity_distinct_set)
    if combined_distinct < 40 or stress_parity_flips != 0:
        raise ResearchError(
            f"STRESS-S3 parity invariant failed: distinct={combined_distinct}, flips={stress_parity_flips}"
        )
    parity_ok = combined_distinct >= 40 and stress_parity_flips == 0

    stress_verdicts = {
        fn: evaluate_stress_finalist_verdict(fn, stress_paths_by_finalist[fn], parity_ok)
        for fn in stress_finalists
    }
    stress_report = {
        "m_v21_increment": 0,
        "finalists": stress_finalists,
        "ml2_finalists_included": passing_ml2,
        "path_specs": [
            {"path_id": p.path_id, "category": p.category, "description": p.description}
            for p in STRESS_16_PATHS
        ],
        "paths_by_finalist": stress_paths_by_finalist,
        "verdicts": stress_verdicts,
        "parity": {
            "checks": stress_parity_checks,
            "distinct_episodes": combined_distinct,
            "min_distinct_required": 40,
            "decision_flips": stress_parity_flips,
            "by_category": stress_parity_by_cat,
            "samples": stress_parity_samples[:40],
        },
    }
    _write_json(OUT_DIR / "stress_16path_table.json", stress_report)
    print(f"[V21-A-WAVE2] Part 3 (STRESS-S3) done in {time.monotonic() - t3:.2f}s", flush=True)

    # ------------------------------------------------------------------
    # Seal Report, SUMMARY.md & SHA-256 manifest.json
    # ------------------------------------------------------------------
    peaks[os.getpid()] = peak_rss_mib()
    oom_delta = int(oom_count() - oom_start)
    if oom_delta != 0:
        raise ResearchError(f"OOM kill detected during V21-A-WAVE2 run: delta={oom_delta}")

    host = {
        "max_workers": max_workers,
        "workers": max_workers,
        "total_worker_pids": max(1, len(peaks) - 1),
        "mem_available_mib": round(float(mem_avail), 2),
        "peak_rss_mib": max(peaks.values()),
        "rss_upper_bound_mib": round(sum(peaks.values()), 2),
        "process_peaks_mib": {str(k): v for k, v in peaks.items()},
        "oom_kill_delta": oom_delta,
        "elapsed_s": round(time.monotonic() - t_start, 2),
    }

    git_commit = _git_rev("HEAD")
    git_parent = _git_rev("HEAD~1")
    report = {
        "schema": "r22.v21.a.wave2.v1",
        "package": "PKG-R22-V21-A-WAVE2-20261218",
        "git_commit": git_commit,
        "git_parent": git_parent,
        "clock_count": EXPECTED_OOS_72H_CLOCKS,
        "first_ms": OOS_START_MS,
        "last_ms": LAST_OOS_72H_CLOCK_MS,
        "purge_ms": PURGE_72H_MS,
        "dev_cutoff_ms": DEV_CUTOFF_MS,
        "m_v21_increment": {
            "V21_ML2_LOGISTIC": 1,
            "V21_ML2_TREE": 1,
            "V21_A_EXEC_MICRO": 0,
            "STRESS_S3": 0,
            "package_total": 2,
        },
        "inputs": audit,
        "v21_a_ml_hold": ml2_report,
        "v21_a_exec_micro": exec_micro_report,
        "stress_s3": stress_report,
        "host": host,
    }
    _write_json(OUT_DIR / "v21_a_wave2_report.json", report)
    (OUT_DIR / "SUMMARY.md").write_text(_render_summary_md(report), encoding="utf-8")

    deliverable_names = (
        "SUMMARY.md",
        "v21_a_wave2_report.json",
        "ml2_oof_predictions.parquet",
        "stress_16path_table.json",
    )
    deliverables = {
        name: {"sha256": sha256_file(OUT_DIR / name), "bytes": (OUT_DIR / name).stat().st_size}
        for name in deliverable_names
    }
    sources = {
        rel: {"sha256": sha256_file(REPO_ROOT / rel), "bytes": (REPO_ROOT / rel).stat().st_size}
        for rel in SOURCE_FILES_REL
        if (REPO_ROOT / rel).is_file()
    }
    manifest = {
        "schema": "r22.v21.a.wave2.manifest.v1",
        "package": "PKG-R22-V21-A-WAVE2-20261218",
        "git_commit": git_commit,
        "git_parent": git_parent,
        "host": host,
        "deliverables": deliverables,
        "sources": sources,
    }
    _write_json(OUT_DIR / "manifest.json", manifest)
    print(f"[V21-A-WAVE2] Sealed manifest.json. Host={json.dumps(host)}", flush=True)


if __name__ == "__main__":
    main()
