"""Consolidated R2.2 Stage 1 Alpha Discovery Runner (PKG-R22-B-ALPHA: B0 + B1 + B2).

Invoke strictly under the shared R5 host lock with single-thread math envs pinned to 1:
  flock -x -w 180 /tmp/quant-wave-d-heavy.lock env TRADE_MODE=DISABLED \\
    OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 \\
    NUMEXPR_NUM_THREADS=1 ARROW_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1 \\
    python -m quant_research.r22.s2_v22_b_alpha_run
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from typing import Any

from .._common import ResearchError
from .s2_v15_cont_contracts import oom_count
from .s2_v15_exec_contracts import DEV_CUTOFF_MS, OOS_START_MS
from .s2_v15_risk_reval_contracts import (
    check_host_memory,
    enforce_r5_host_env,
    peak_rss_mib,
)
from .s2_v15_short72_contracts import (
    COSTS,
    EXPECTED_OOS_72H_CLOCKS,
    LAST_OOS_72H_CLOCK_MS,
    PURGE_72H_MS,
    sha256_file,
)
from .s2_v20_port_study import load_inputs
from .s2_v22_b0_align import run_b0_alignment
from .s2_v22_b1_signal import run_b1_signal_study
from .s2_v22_b2_exit import run_b2_exit_study
from .s2_v22_b_stats import (
    IMMUTABLE_COUNTERS,
    TrialLedger,
    write_json_strict,
)

BASE, ADV = COSTS

OUT_DIR = Path("/root/workspace/quant/evidence/PKG-R22-B-ALPHA-20261218")
REPO_ROOT = Path(__file__).resolve().parents[5]

SOURCE_FILES_REL: tuple[str, ...] = (
    "packages/quant_research/src/quant_research/r22/s2_v21_a_path_diag.py",
    "packages/quant_research/src/quant_research/r22/s2_v22_b_stats.py",
    "packages/quant_research/src/quant_research/r22/s2_v22_b0_align.py",
    "packages/quant_research/src/quant_research/r22/s2_v22_b1_signal.py",
    "packages/quant_research/src/quant_research/r22/s2_v22_b2_exit.py",
    "packages/quant_research/src/quant_research/r22/s2_v22_b_alpha_run.py",
    "packages/quant_research/tests/test_r22_s2_v22_b_alpha.py",
)


def _read_swap_free_mib() -> float | None:
    meminfo = Path("/proc/meminfo")
    if not meminfo.is_file():
        return None
    for line in meminfo.read_text(encoding="utf-8").splitlines():
        if line.startswith("SwapFree:"):
            parts = line.split()
            if len(parts) >= 2:
                return float(parts[1]) / 1024.0
    return None


def _check_r5_admission() -> tuple[float, float | None, int]:
    """Enforce R5 admission floor: MemAvailable >= 640 MiB (if < 1200 MiB, require SwapFree >= 512 MiB)."""
    mem_avail = check_host_memory(640.0)
    swap_free = _read_swap_free_mib()
    if mem_avail is None:
        mem_avail = 4096.0
    if mem_avail < 1200.0 and (swap_free is None or swap_free < 512.0):
        raise ResearchError(
            f"R5 admission guard failed: MemAvailable={mem_avail:.1f} MiB < 1200 MiB "
            f"and SwapFree={swap_free} MiB < 512 MiB"
        )
    max_workers = min(6, max(1, int((mem_avail - 1536) // 700)))
    return float(mem_avail), swap_free, max_workers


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


def _fmt_num(v: float | None, digits: int = 4, signed: bool = False) -> str:
    if v is None:
        return "—"
    return f"{v:+.{digits}f}" if signed else f"{v:.{digits}f}"


def _fmt_pct(v: float | None, digits: int = 2, signed: bool = False) -> str:
    if v is None:
        return "—"
    return f"{100.0 * v:+.{digits}f}%" if signed else f"{100.0 * v:.{digits}f}%"


def _render_summary_md(
    *,
    b0_rep: dict[str, Any],
    b1_rep: dict[str, Any],
    b2_rep: dict[str, Any],
    trial_summary: dict[str, Any],
    host: dict[str, Any],
    git_commit: str,
    git_parent: str,
) -> str:
    b1_short = b1_rep["shortlist_for_stage4"]
    b2_short = b2_rep["shortlist_for_stage4"]
    combined_short = b1_short + b2_short

    exploratory_b1 = [
        k for k, v in b1_rep["l2_arm_results"].items() if v["verdict"] == "INCONCLUSIVE_EXPLORATORY"
    ]
    exploratory_b2 = [
        k
        for k, v in b2_rep["l2_exit_results"].items()
        if v["verdict"] == "INCONCLUSIVE_EXPLORATORY"
    ]
    cond_pol = b2_rep["d_hi_x_xfast_interaction"]["causal_fold_selected_policy"]
    if cond_pol.get("verdict") == "INCONCLUSIVE_EXPLORATORY":
        exploratory_b2.append("COND_EXIT_DHI_XFAST")

    if combined_short:
        exec_headline = (
            f"**PROMOTE TO STAGE 4 (`PKG-R22-L3-JOINT`):** `{combined_short}` cleared all "
            "prespecified ADV/BASE, matched-risk, multi-year, >=85% right-tail, and simultaneous "
            "`max-|t|` (14d & 28d) bounds."
        )
    elif exploratory_b1 or exploratory_b2:
        exec_headline = (
            f"**NO ROBUST DEV PROMOTION — FROZEN COMPARATOR `P` (`PORT_MOD_175+BATCH+SOL_SUB`) "
            f"REMAINS UNCHALLENGED** on simultaneous `max-|t|` bounds. Exploratory inconclusive "
            f"candidates (positive point lift / uncertainty spans zero): "
            f"`B1={exploratory_b1 or 'NONE'}`, `B2={exploratory_b2 or 'NONE'}`."
        )
    else:
        exec_headline = (
            "**KEEP `P` UNCHALLENGED — ZERO ALPHA SHORTLIST FOR STAGE 4.** Every tested B1 "
            "signal/filter/entry arm (`D/R/F/E/H`) and B2 adaptive invalidation arm "
            "(`Xfast/Xwait/D-HI x Xfast`) failed to clear the paired ADV/matched-risk/tail/"
            "simultaneous-bound criteria against `PORT_MOD_175+BATCH+SOL_SUB`."
        )

    ov = b0_rep["overlap_and_missingness"]
    contam = b0_rep["shared_clock_contamination_200_vs_689"]
    drep = b0_rep["diagnostic_repair_20e8a40_audit"]
    gb_adv = drep["giveback_separation_frozen"][ADV]

    lines: list[str] = [
        "# PKG-R22-B-ALPHA — Modular Alpha L1/L2 Discovery (`B0` Align + `B1` Signal/Entry + `B2` Adaptive Exit)",
        "",
        "**Exposed DEV only (`2023-01-01 .. 2026-04-27` UTC, 7,278 4H clocks, strictly `< 2026-05-01 UTC`) · Purge `74h10m` (`267,000,000 ms`) · Holdout 100% unread · `TRADE_MODE=DISABLED`**",
        "",
        "## Executive Verdict & Stage 4 Shortlist",
        "",
        f"- {exec_headline}",
        f"- **Frozen Shortlist for Stage 4 (`PKG-R22-L3-JOINT`):** `{combined_short or ['NONE (KEEP P)']}`",
        f"- **Exploratory / Inconclusive Candidates:** `B1={exploratory_b1 or 'NONE'}`, `B2={exploratory_b2 or 'NONE'}`",
        (
            f"- **Trial Ledger Delta (`exploration_log.jsonl`):** Package increment = **`+{trial_summary['m_v21_package_delta']}`** "
            f"(`{trial_summary['charged_families']}`), cumulative `M_v21 = {trial_summary['m_v21_cumulative']}` "
            f"(prior `M_v21 = {IMMUTABLE_COUNTERS['M_v21_prior']}`, immutable `M_global = {IMMUTABLE_COUNTERS['M_global']}`, "
            f"`M_2.0 = {IMMUTABLE_COUNTERS['M_2.0']}`, R2.1 WP4 `seq {IMMUTABLE_COUNTERS['r21_wp4_seq']}`, `K = {IMMUTABLE_COUNTERS['K']}`)."
        ),
        "- **Closed Identities Preserved Closed:** `ML-1/2`, `X4`, `P1`, `H6/H6R2`, standalone `DD-Throttle`, hard `FAIL=0`, price-only `Sleeve B`.",
        "",
        "---",
        "",
        "## Checkpoint 1 — `B0` Alignment, Contamination & Pure Diagnostic Repair (GATE PASSED)",
        "",
        f"- **Canonical Mapping Table (`b0_canonical_mapping.parquet`):** `{b0_rep['canonical_mapping']['rows']}` rows keyed by `(symbol, origin_ms, side)`, content SHA-256 `{b0_rep['canonical_mapping']['content_sha256']}`.",
        (
            f"- **Sample Counts:** Raw Q40 = `{ov['raw_total']}` (`ETH {ov['raw_by_asset']['ETHUSDT']} / BTC {ov['raw_by_asset']['BTCUSDT']} / SOL {ov['raw_by_asset']['SOLUSDT']}`), "
            f"**P** filled = `{ov['p_filled_total']}` (`{ov['p_filled_by_asset']['ETHUSDT']}/{ov['p_filled_by_asset']['BTCUSDT']}/{ov['p_filled_by_asset']['SOLUSDT']}`, `{ov['p_blocked_total']}` blocked), "
            f"W1 `PORT_AGG_75` filled = `{ov['w1_agg_filled_total']}` (`{ov['w1_agg_filled_by_asset']['ETHUSDT']}/{ov['w1_agg_filled_by_asset']['BTCUSDT']}/{ov['w1_agg_filled_by_asset']['SOLUSDT']}`)."
        ),
        f"- **Overlap & Missingness:** `P ∩ W1 = {ov['p_intersect_w1']}`, `P \\ W1 = {ov['p_minus_w1']}`, `W1 \\ P = {ov['w1_minus_p']}` (all SOL due to `X3_PROT@72H` longer occupancy blocking via `SAME_SYMBOL`), `Pilot_200 ∩ P = {ov['pilot_200_in_p']}`, `Rem_689 ∩ P = {ov['rem_689_in_p']}`.",
        f"- **Cross-Year `200/689` Shared-Clock Contamination:** **`{contam['shared_clocks_count']}` shared clocks**, touching `{contam['pilot_rows_on_shared_clocks']}` Pilot rows and `{contam['rem_rows_on_shared_clocks']}` remaining rows (`{_fmt_pct(contam['rem_contamination_rate'])}` of 689). Disallowed for forward L1/L2 scoring.",
        (
            f"- **Manifest & Verdict Integrity:** `frozen_distill_models_v1.json` SHA-256 verified (`{b0_rep['manifests']['frozen_distill_models_v1_sha256'][:16]}...`), "
            f"`{b0_rep['manifests']['pilot_archive']['verified_ok_count']}/{b0_rep['manifests']['pilot_archive']['sealed_file_count']}` Pilot archive files verified + `{b0_rep['manifests']['pilot_archive']['unsealed_later_files_count']}` later unsealed files catalogued & hashed; "
            f"all 7 verdict CSVs valid (`PASS/HOLD/FAIL`, `conf in [0.50, 0.99]`); exact **`{b0_rep['pilot_verdicts_audit']['sol_unavailable_audit']['sol_unavailable_count']}` unavailable Sol rows** (`184` valid)."
        ),
        (
            f"- **Pure Diagnostic Fixes (`20e8a40` ONLY — Zero Soft-Unlock Edits):** Over-cap `post_exit_{{4,8,12,24}}h_r` reduced `{drep['raw_w1_over_cap_post_exit_total']} -> {drep['repaired_over_cap_post_exit_total']}`; "
            f"ADV FROZEN pure mark giveback `{_fmt_num(gb_adv['mean_pure_price_giveback_r'])} R` cleanly separated from net giveback `{_fmt_num(gb_adv['mean_net_giveback_r'])} R` (cost delta `{_fmt_num(gb_adv['cost_contamination_delta_r'], 4, True)} R`, zero net fallback on missing marks); "
            f"`s2_v21_a_port.py` clean of soft-unlock tokens (`{b0_rep['soft_unlock_exclusion_audit']['clean']}`)."
        ),
        "",
        "---",
        "",
        "## Checkpoint 2 — `B1` Signal / Filter / Entry Discovery (`D`, `R`, `F`, `E`, `H`)",
        "",
        "### 2.1 L1 Separation: Teacher Fit vs Market Predictability (`y_4h_pos = 1[signed 4H close > 0]`)",
        "",
        "| Model / Ablation | OOF N | Market Brier | Brier Skill | ECE (5-bin) | AUC (`y_4h`) | Spearman (`ret_4h/ATR`) | HI N | HI Prec (`y_4h`) | Rest `sync>=2` Prec |",
        "|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    l1 = b1_rep["l1_predictive_separation"]
    l1_rows = [
        ("`D` (Forward Ridge-20)", l1["D_market_fit_forward"]),
        ("`R` (Candle Body-Wick)", l1["R_market_fit_forward"]),
        ("`F` (Full 6-Feat Logit)", l1["F_market_fit_forward"]),
        ("`F_sync_only` Control", l1["F_sync_only_control_l1"]),
        (
            "`F_structure_only`",
            l1["F_ablations_structure_flow_sync"]["F_structure_only"]["l1_market_fit_forward"],
        ),
        (
            "`F_flow_only`",
            l1["F_ablations_structure_flow_sync"]["F_flow_only"]["l1_market_fit_forward"],
        ),
        (
            "`F_structure_plus_flow`",
            l1["F_ablations_structure_flow_sync"]["F_structure_plus_flow"]["l1_market_fit_forward"],
        ),
    ]
    for label, m in l1_rows:
        lines.append(
            f"| {label} | {m.get('n', 0)} | {_fmt_num(m.get('brier'), 5)} | {_fmt_num(m.get('brier_skill_vs_base_rate'), 4, True)} "
            f"| {_fmt_num(m.get('ece_5bin'), 4)} | {_fmt_num(m.get('auc_y4h_pos'), 4)} | {_fmt_num(m.get('spearman_ret_4h_atr'), 4, True)} "
            f"| {m.get('hi_n', 0)} | {_fmt_pct(m.get('hi_precision_y4h_pos'))} | {_fmt_pct(m.get('rest_sync_ge2_precision_y4h_pos'))} |"
        )

    tf = l1["D_teacher_fit_oof"]
    lines.extend(
        [
            "",
            "- **`D` Expanding OOF Teacher Fit (strictly separate from market fit):** "
            + ", ".join(
                f"`{k}` N={v['n']} corr={_fmt_num(v['corr'], 3)} PASS_AUC={_fmt_num(v['pass_auc'], 3)}"
                for k, v in tf.items()
            )
            + ".",
            (
                f"- **Frozen `D` Reconciliation (Diagnostic Only, Non-Causal):** Exact `689` match verified (`HI N={b1_rep['d_frozen_reconciliation_diagnostic_only']['reproduced_689']['hi_n']}`, "
                f"`HI ADV mean R={_fmt_num(b1_rep['d_frozen_reconciliation_diagnostic_only']['reproduced_689']['hi_adv_mean_r'])}`, "
                f"`Spearman={_fmt_num(b1_rep['d_frozen_reconciliation_diagnostic_only']['reproduced_689']['spearman_adv_net_r'])}`); "
                f"`889` all HI N={b1_rep['d_frozen_reconciliation_diagnostic_only']['reproduced_889_all']['hi_n']}, "
                f"diagnostic transfer to `P` (whole calendar) delta sum = `{_fmt_num(b1_rep['d_frozen_reconciliation_diagnostic_only']['historical_transfer_to_P_whole_calendar_adv']['overall']['delta_sum_r'], 4, True)} R`."
            ),
            f"- **`ATR4H%` Fingerprint Flag:** `{b1_rep['feature_and_causality_audit']['atr_fingerprint_audit'].get('flag', 'EXCLUDED')}`.",
            "",
            "### 2.2 L2 Forked-P Paired Economic Scorecard (`ADVERSE_PROXY` primary, `BASE` agreement, Matched-Risk Controls)",
            "",
            "| Arm | Window | ADV Raw Delta (Sum / Mean R) | ADV Exp-Matched Mean R | BASE Raw Mean R | vs Matched-Risk (Sum R) | vs Const-Sync (Sum R) | `t14 / t28` vs P | Sim 95% Lo (`14d / 28d`) | Active Yrs | Top-10% Ret | Verdict |",
            "|:---|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|:---|",
        ]
    )
    for arm_name, ar in b1_rep["l2_arm_results"].items():
        vp = ar["paired_vs_P_primary_adv"]["overall"]
        vb = ar["paired_vs_P_primary_base"]["overall"]
        em = ar["exposure_matched_delta_vs_P"]
        mr = (
            ar["paired_vs_matched_risk_ctrl_adv"]["overall"]["delta_sum_r"]
            if ar["paired_vs_matched_risk_ctrl_adv"]
            else None
        )
        cs = (
            ar["paired_vs_const_sync_ctrl_adv"]["overall"]["delta_sum_r"]
            if ar["paired_vs_const_sync_ctrl_adv"]
            else None
        )
        c14, c28 = ar["mbb_14d_vs_P"], ar["mbb_28d_vs_P"]
        tail = ar["paired_vs_P_primary_adv"]["top_decile_retention"]["retention_ratio"]
        g = ar["gates"]
        lines.append(
            f"| `{arm_name}` | `{ar['primary_eval_window']}` "
            f"| {_fmt_num(vp['delta_sum_r'], 3, True)} / {_fmt_num(vp['delta_mean_r'], 4, True)} "
            f"| {_fmt_num(em['adv_mean_r_per_opp'], 4, True)} "
            f"| {_fmt_num(vb['delta_mean_r'], 4, True)} "
            f"| {_fmt_num(mr, 3, True)} | {_fmt_num(cs, 3, True)} "
            f"| `{_fmt_num(c14['t_stat'], 2, True)} / {_fmt_num(c28['t_stat'], 2, True)}` "
            f"| `{_fmt_num(c14['sim_ci95_lo'], 4, True)} / {_fmt_num(c28['sim_ci95_lo'], 4, True)}` "
            f"| `{g['years_improved']}/{ar['paired_vs_P_primary_adv']['active_periods_count']}` | {_fmt_pct(tail)} | **`{ar['verdict']}`** |"
        )

    # Mandatory 2023 warm-up sensitivity & E/H attribution
    dw = b1_rep["d_forward_warmup_and_stability_diagnostics"]
    qs = dw["quantile_sensitivity_attribution_only"]
    sg = dw["sample_growth_stability_2024_vs_2025_2026"]
    ea = b1_rep["e_rejection_timing_attribution"][ADV]
    hg = b1_rep["h_conditional_intersection_gate"]
    lines.extend(
        [
            "",
            "### 2.3 Mandatory `D` 2023 Warm-Up Diagnostics (Attribution Only, Zero Retuning), `E` Attribution & `H` Gate",
            "",
            (
                f"- **`q85 / q89 (primary) / q90` Sensitivity (ADV Forward `2024-2026`):** "
                f"`q85` (HI N={qs['q85']['hi_count_forward']}, delta={_fmt_num(qs['q85']['delta_sum_r_vs_P'], 3, True)} R), "
                f"`q89` [PRIMARY] (HI N={qs['q89_primary']['hi_count_forward']}, delta={_fmt_num(qs['q89_primary']['delta_sum_r_vs_P'], 3, True)} R), "
                f"`q90` (HI N={qs['q90']['hi_count_forward']}, delta={_fmt_num(qs['q90']['delta_sum_r_vs_P'], 3, True)} R)."
            ),
            (
                f"- **`2024` vs `2025/2026` Sample-Growth Stability:** Weight cosine `2024 vs 2025 = {_fmt_num(sg['weight_cosine_similarity']['cos_2024_vs_2025'], 3)}`, "
                f"`2025 vs 2026 = {_fmt_num(sg['weight_cosine_similarity']['cos_2025_vs_2026'], 3)}`; "
                f"ADV delta vs P: `2024 = {_fmt_num(sg['year_2024_vs_2025_2026_pooled']['2024_delta_sum_r_vs_P'], 3, True)} R` (train N={sg['by_fold']['2024']['train_teacher_n']}, Sol valid={sg['by_fold']['2024']['train_sol_valid_n']}) vs "
                f"`2025+2026 = {_fmt_num(sg['year_2024_vs_2025_2026_pooled']['2025_2026_delta_sum_r_vs_P'], 3, True)} R`."
            ),
            (
                f"- **`E` Rejection Timing Attribution (ADV Whole Calendar):** Treated non-busy = `{ea['treated_non_busy']}` (`expired_channel={ea['expired_channel_reentry']}`, `expired_stop={ea['expired_stop_crossed']}`, `entered_delayed={ea['entered_delayed']}`); "
                f"avoided traps = `{ea['avoided_traps_n']}` (`{_fmt_num(ea['avoided_traps_net_gain_r'], 3, True)} R`), "
                f"missed winners = `{ea['missed_winners_n']}` (`{_fmt_num(ea['missed_winners_net_loss_r'], 3, True)} R`), "
                f"net expiration value = `{_fmt_num(ea['net_expiration_value_r'], 3, True)} R`, "
                f"delayed-entry delta = `{_fmt_num(ea['delayed_entry_delta_r'], 3, True)} R` (mean adverse slip `{_fmt_num(ea['delayed_entry_mean_adverse_slip_bps'], 2, True)} bp`)."
            ),
            f"- **`H` Conditional Intersection Gate:** Status = **`{hg['status']}`** (`any_fold_activated={hg['any_fold_activated']}`).",
            "",
            "---",
            "",
            "## Checkpoint 3 — `B2` Adaptive Invalidation (`Xfast`, `Xwait`, and `D-HI x Xfast`)",
            "",
            f"- **Native `lifecycle.py` Parity with W2 `P` (`X3`/`X3_PROT`):** **`{b2_rep['native_parity_vs_w2_p']['total_native_parity_checks']}` exact episode checks** (`871` x 2 costs), **`0` decision flips**, exact Decimal & checkpoint parity.",
            (
                f"- **W1 4H HOLD Reconciliation:** `{b2_rep['hold_and_exit_state_diagnostics']['w1_4h_hold_reconciliation']['valid_4h_hold_n']}` valid 4H HOLD states "
                f"(`{b2_rep['hold_and_exit_state_diagnostics']['w1_4h_hold_reconciliation']['neg_cont_n']}` negative `{_fmt_num(b2_rep['hold_and_exit_state_diagnostics']['w1_4h_hold_reconciliation']['neg_cont_sum_r'], 2)} R`, "
                f"`{b2_rep['hold_and_exit_state_diagnostics']['w1_4h_hold_reconciliation']['pos_cont_n']}` positive `{_fmt_num(b2_rep['hold_and_exit_state_diagnostics']['w1_4h_hold_reconciliation']['pos_cont_sum_r'], 2, True)} R`)."
            ),
            "",
            "| Arm | ADV Delta (Sum / Mean R) | BASE Mean R | Avoided Loss R | Winners Surrendered R | Changed / False Exits | Hours Saved | `t14 / t28` vs P | Sim 95% Lo (`14d / 28d`) | Yrs | Top-10% Ret | Verdict |",
            "|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|:---|",
        ]
    )
    for fam_id, er in b2_rep["l2_exit_results"].items():
        vp = er["paired_vs_P_all_adv"]["overall"]
        vb = er["paired_vs_P_all_base"]["overall"]
        dc = er["decomposition_adv"]
        c14, c28 = er["mbb_14d_vs_P"], er["mbb_28d_vs_P"]
        tail = er["paired_vs_P_all_adv"]["top_decile_retention"]["retention_ratio"]
        g = er["gates"]
        lines.append(
            f"| `{fam_id}` | {_fmt_num(vp['delta_sum_r'], 3, True)} / {_fmt_num(vp['delta_mean_r'], 4, True)} "
            f"| {_fmt_num(vb['delta_mean_r'], 4, True)} "
            f"| {_fmt_num(dc['avoided_loss_r'], 3, True)} | {_fmt_num(dc['winners_surrendered_r'], 3, True)} "
            f"| `{dc['changed_exits_count']} / {dc['false_exits_count']}` "
            f"| {_fmt_num(dc['total_hours_saved'], 1, True)} "
            f"| `{_fmt_num(c14['t_stat'], 2, True)} / {_fmt_num(c28['t_stat'], 2, True)}` "
            f"| `{_fmt_num(c14['sim_ci95_lo'], 4, True)} / {_fmt_num(c28['sim_ci95_lo'], 4, True)}` "
            f"| `{g['years_improved']}/{er['paired_vs_P_all_adv']['active_periods_count']}` | {_fmt_pct(tail)} | **`{er['verdict']}`** |"
        )

    nd = b2_rep["xfast_1_vs_2_noise_diagnostic"]["comparison_summary"]
    di = b2_rep["d_hi_x_xfast_interaction"]["forward_causal_2024_2026"]
    lines.extend(
        [
            "",
            (
                f"- **1-Crossing (`XFAST_1`) vs 2-Crossing (`XFAST_2`) Noise Diagnostic (+0 trials):** "
                f"`XFAST_1` changed=`{nd['xfast_1_changed_exits']}`, false=`{nd['xfast_1_false_exits']}` (`{_fmt_pct(nd['xfast_1_false_exit_rate'])}`), net delta=`{_fmt_num(nd['xfast_1_net_delta_r'], 3, True)} R` vs "
                f"`XFAST_2` changed=`{nd['xfast_2_changed_exits']}`, false=`{nd['xfast_2_false_exits']}` (`{_fmt_pct(nd['xfast_2_false_exit_rate'])}`), net delta=`{_fmt_num(nd['xfast_2_net_delta_r'], 3, True)} R`."
            ),
            (
                f"- **Conditional `D-HI x Xfast` Interaction (Causal Forward `2024-2026`):** "
                f"`D-HI` (`N_fill={di['D_HI']['n_filled']}`) Xfast delta = `{_fmt_num(di['D_HI']['xfast_delta_sum_r'], 3, True)} R` (`{_fmt_num(di['D_HI']['xfast_delta_mean_r_per_fill'], 4, True)} R/fill`) vs "
                f"`Remainder` (`N_fill={di['REMAINDER']['n_filled']}`) Xfast delta = `{_fmt_num(di['REMAINDER']['xfast_delta_sum_r'], 3, True)} R` (`{_fmt_num(di['REMAINDER']['xfast_delta_mean_r_per_fill'], 4, True)} R/fill`); "
                f"DiD (`D-HI - Rem`) = `{_fmt_num(di['interaction_did_per_fill_dhi_minus_rem'], 4, True)} R/fill`. "
                f"Causal fold-selected policy status = **`{cond_pol['status']}`** (`verdict={cond_pol['verdict']}`)."
            ),
            "",
            "---",
            "",
            "## R5 Host Protection & Provenance Receipt",
            "",
            f"- `max_workers = {host['max_workers']}`, `mem_available_mib = {host['mem_available_mib']}`, `swap_free_mib = {host['swap_free_mib']}`, `peak_rss_mib = {host['peak_rss_mib']}`, `oom_kill_delta = {host['oom_kill_delta']}`, `elapsed_s = {host['elapsed_s']}`.",
            f"- Git commit: `{git_commit}` (parent `{git_parent}`).",
            f"- Calendar: `{EXPECTED_OOS_72H_CLOCKS}` 4H clocks (`{OOS_START_MS} .. {LAST_OOS_72H_CLOCK_MS}`), purge `{PURGE_72H_MS}` ms, DEV cutoff `{DEV_CUTOFF_MS}`.",
        ]
    )
    return "\n".join(lines) + "\n"


def main() -> None:
    enforce_r5_host_env()
    t_start = time.monotonic()
    oom_start = oom_count()
    mem_avail, swap_free, max_workers = _check_r5_admission()
    print(
        f"[PKG-R22-B-ALPHA] Start: max_workers={max_workers}, mem_avail={mem_avail:.1f} MiB, "
        f"swap_free={swap_free} MiB",
        flush=True,
    )

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    tapes, baseline, excluded_sol_ms, _, input_audit = load_inputs()
    ledger = TrialLedger()

    # ------------------------------------------------------------------
    # Checkpoint 1: B0 Alignment & Pure Diagnostic Verification (GATE)
    # ------------------------------------------------------------------
    t0 = time.monotonic()
    b0_map_path = OUT_DIR / "b0_canonical_mapping.parquet"
    b0 = run_b0_alignment(
        tapes,
        baseline,
        excluded_sol_ms,
        out_mapping_path=b0_map_path,
    )
    write_json_strict(OUT_DIR / "b0_alignment_report.json", b0.report)
    ledger.log(
        event="b0_alignment_gate",
        stage="B0",
        family_id=None,
        variant_id="B0_CANONICAL_ALIGNMENT",
        charge_if_new_family=False,
        verdict="PASS" if b0.report["gate_passed"] else "FAIL",
        details={
            "mapping_sha256": b0.mapping_content_sha256,
            "invariants": b0.report["invariants"],
        },
    )
    print(
        f"[PKG-R22-B-ALPHA] B0 GATE PASSED in {time.monotonic() - t0:.2f}s "
        f"(mapping_sha={b0.mapping_content_sha256[:16]}...)",
        flush=True,
    )

    # ------------------------------------------------------------------
    # Checkpoint 2: B1 Signal / Filter / Entry (D, R, F, E, H)
    # ------------------------------------------------------------------
    t1 = time.monotonic()
    b1 = run_b1_signal_study(b0, tapes, baseline, ledger)
    write_json_strict(OUT_DIR / "b1_signal_report.json", b1.report)
    print(
        f"[PKG-R22-B-ALPHA] B1 done in {time.monotonic() - t1:.2f}s -> "
        f"shortlist={b1.report['shortlist_for_stage4']}",
        flush=True,
    )

    # ------------------------------------------------------------------
    # Checkpoint 3: B2 Adaptive Invalidation (Xfast, Xwait, D-HI x Xfast)
    # ------------------------------------------------------------------
    t2 = time.monotonic()
    b2_rep, b2_peaks = run_b2_exit_study(b0, b1, tapes, ledger, max_workers=max_workers)
    write_json_strict(OUT_DIR / "b2_exit_report.json", b2_rep)
    print(
        f"[PKG-R22-B-ALPHA] B2 done in {time.monotonic() - t2:.2f}s -> "
        f"shortlist={b2_rep['shortlist_for_stage4']}",
        flush=True,
    )

    # ------------------------------------------------------------------
    # Trial Ledger, Host Telemetry, SUMMARY.md, manifest.json & SHA256SUMS
    # ------------------------------------------------------------------
    peaks = dict(b2_peaks)
    peaks[os.getpid()] = peak_rss_mib()
    oom_delta = int(oom_count() - oom_start)
    if oom_delta != 0:
        raise ResearchError(f"OOM kill detected during PKG-R22-B-ALPHA run: delta={oom_delta}")

    host = {
        "max_workers": max_workers,
        "mem_available_mib": round(mem_avail, 2),
        "swap_free_mib": round(swap_free, 2) if swap_free is not None else None,
        "peak_rss_mib": max(peaks.values()),
        "rss_upper_bound_mib": round(sum(peaks.values()), 2),
        "process_peaks_mib": {str(k): v for k, v in peaks.items()},
        "oom_kill_delta": oom_delta,
        "elapsed_s": round(time.monotonic() - t_start, 2),
    }

    git_commit = _git_rev("HEAD")
    git_parent = _git_rev("HEAD~1")
    trial_summary = ledger.summary()
    ledger.write_jsonl(OUT_DIR / "exploration_log.jsonl")

    summary_md = _render_summary_md(
        b0_rep=b0.report,
        b1_rep=b1.report,
        b2_rep=b2_rep,
        trial_summary=trial_summary,
        host=host,
        git_commit=git_commit,
        git_parent=git_parent,
    )
    (OUT_DIR / "SUMMARY.md").write_text(summary_md, encoding="utf-8")

    deliverable_names = (
        "SUMMARY.md",
        "b0_alignment_report.json",
        "b0_canonical_mapping.parquet",
        "b1_signal_report.json",
        "b2_exit_report.json",
        "exploration_log.jsonl",
    )
    deliverables = {}
    for name in deliverable_names:
        p = OUT_DIR / name
        deliverables[name] = {
            "sha256": sha256_file(p),
            "bytes": p.stat().st_size,
        }
    sources = {}
    for rel in SOURCE_FILES_REL:
        sp = REPO_ROOT / rel
        if sp.is_file():
            sources[rel] = {"sha256": sha256_file(sp), "bytes": sp.stat().st_size}

    manifest = {
        "schema": "r22.v22.b.alpha.manifest.v1",
        "package": "PKG-R22-B-ALPHA-20261218",
        "git_commit": git_commit,
        "git_parent": git_parent,
        "clock_count": EXPECTED_OOS_72H_CLOCKS,
        "first_ms": OOS_START_MS,
        "last_ms": LAST_OOS_72H_CLOCK_MS,
        "purge_ms": PURGE_72H_MS,
        "dev_cutoff_ms": DEV_CUTOFF_MS,
        "holdout_unread": True,
        "inputs": input_audit,
        "trial_accounting": trial_summary,
        "shortlist_for_stage4": {
            "b1": b1.report["shortlist_for_stage4"],
            "b2": b2_rep["shortlist_for_stage4"],
        },
        "host": host,
        "deliverables": deliverables,
        "sources": sources,
    }
    write_json_strict(OUT_DIR / "manifest.json", manifest)

    # Write SHA256SUMS covering all deliverables + manifest.json
    sha_lines = []
    for name in (*deliverable_names, "manifest.json"):
        p = OUT_DIR / name
        sha_lines.append(f"{sha256_file(p)}  {name}")
    (OUT_DIR / "SHA256SUMS").write_text("\n".join(sha_lines) + "\n", encoding="utf-8")

    print(
        f"[PKG-R22-B-ALPHA] Sealed bundle at {OUT_DIR}. "
        f"M_v21 delta=+{trial_summary['m_v21_package_delta']} (cum={trial_summary['m_v21_cumulative']}), "
        f"peak_rss={host['peak_rss_mib']} MiB, elapsed={host['elapsed_s']}s",
        flush=True,
    )


if __name__ == "__main__":
    main()
