"""Consolidated R2.2 Stage 4A Runner — PKG-R22-L3-RULE-C2 (Rule Alphas L3 + C2 + Stress/LBYO/Collision).

Invoke strictly under the shared R5 host lock with single-thread math envs pinned to 1:
  flock -x -w 180 /tmp/quant-wave-d-heavy.lock env TRADE_MODE=DISABLED \\
    OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 \\
    NUMEXPR_NUM_THREADS=1 ARROW_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1 \\
    python -m quant_research.r22.s2_v22_l3_run
"""

from __future__ import annotations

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
from .s2_v21_a_port import VARIANT_BY_NAME, variant_signals_v21
from .s2_v22_b_stats import write_json_strict
from .s2_v22_l3_rule_c2 import (
    run_c2_frontier_and_compounding,
    run_rule_alphas_l3,
)
from .s2_v22_l3_stats import (
    EFFECTIVE_PORTFOLIO_EXIT_MAP,
    EFFECTIVE_SOL_EXIT_LABEL,
    L3_IMMUTABLE_COUNTERS,
    L3TrialLedger,
)
from .s2_v22_l3_stress import run_stress_lbyo_collision_suite

BASE, ADV = COSTS

OUT_DIR = Path("/root/workspace/quant/evidence/PKG-R22-L3-RULE-C2-20261218")
REPO_ROOT = Path(__file__).resolve().parents[5]

SOURCE_FILES_REL: tuple[str, ...] = (
    "packages/quant_research/src/quant_research/r22/s2_v22_a2_engine.py",
    "packages/quant_research/src/quant_research/r22/s2_v22_l3_stats.py",
    "packages/quant_research/src/quant_research/r22/s2_v22_l3_rule_c2.py",
    "packages/quant_research/src/quant_research/r22/s2_v22_l3_stress.py",
    "packages/quant_research/src/quant_research/r22/s2_v22_l3_run.py",
    "packages/quant_research/tests/test_r22_s2_v22_l3_rule_c2.py",
)


def _git_rev(ref: str) -> str:
    out = subprocess.check_output(
        ["git", "-C", str(REPO_ROOT), "rev-parse", ref], text=True
    ).strip()
    return out


def _read_swap_free_mib() -> float | None:
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("SwapFree:"):
                parts = line.split()
                if len(parts) >= 2:
                    return float(parts[1]) / 1024.0
    except OSError:
        return None
    return None


def _check_r5_admission() -> tuple[float, float | None, int]:
    mem_avail = check_host_memory(640.0)
    swap_free = _read_swap_free_mib()
    if mem_avail is None:
        mem_avail = 4096.0
    if mem_avail < 1200.0 and (swap_free is None or swap_free < 512.0):
        raise ResearchError(
            f"R5 admission blocked: MemAvailable={mem_avail:.1f} MiB < 1200 and SwapFree={swap_free}"
        )
    max_workers = min(5, max(1, int((mem_avail - 1536.0) // 700.0)))
    return mem_avail, swap_free, max_workers


def _fmt_pct(v: float | None, digits: int = 2, signed: bool = False) -> str:
    if v is None:
        return "—"
    return f"{v * 100.0:+.{digits}f}%" if signed else f"{v * 100.0:.{digits}f}%"


def _fmt_num(v: float | None, digits: int = 2, signed: bool = False) -> str:
    if v is None:
        return "—"
    return f"{v:+.{digits}f}" if signed else f"{v:.{digits}f}"


def _render_summary_md(
    *,
    rule_rep: dict[str, Any],
    c2_rep: dict[str, Any],
    stress_rep: dict[str, Any],
    ledger: L3TrialLedger,
    host: dict[str, Any],
    git_commit: str,
    git_parent: str,
) -> str:
    top_arm = rule_rep["top_rule_arm_for_c2_stress"]
    led_sum = ledger.summary()
    lines: list[str] = [
        "# PKG-R22-L3-RULE-C2 — Stage 4A Rule Alphas L3 Verification, C2 Account Frontier & Stress/LBYO/Collision",
        "",
        f"**Exposed DEV only (`2023-01-01 .. 2026-04-27` UTC, `{EXPECTED_OOS_72H_CLOCKS}` 4H clocks, strictly `< 2026-05-01 UTC`) · Purge `74h10m` (`{PURGE_72H_MS} ms`) · Holdout 100% unread · `TRADE_MODE=DISABLED` · Effective SOL Exit Policy (`AC-01`): `{EFFECTIVE_SOL_EXIT_LABEL}`**",
        "",
        "## Executive Verdicts & Trial Accounting (`AC-01` / `AC-02` / `AC-03`)",
        "",
        f"- **Rule Champion Verdict:** **`{rule_rep['rule_champion_verdict']}`** (robust survivors: `{rule_rep['robust_survivors'] or 'NONE'}`; exploratory survivors: `{rule_rep['exploratory_survivors'] or 'NONE'}`; top rule arm carried into C2 & Stress: **`{top_arm}`**).",
        f"- **`ALPHA-02` (`Xfast 2x5m`) Final Retirement:** **`{'CONFIRMED_RETIRED' if rule_rep['alpha02_retirement_confirmed'] else 'REVIEW_NEEDED'}`** (both standalone and `+ ALPHA-04` dropped).",
        "- **`ALPHA-03` (Passive Maker):** Closed (`CONDITIONAL_KEEP_TAKER`; zero re-runs).",
        f"- **Independent Delay/Slip Parity (`P1-STRESS-01`):** **`{'PASS' if stress_rep['independent_delay_slip_parity']['passed'] else 'FAIL'}`** (`P02` native-vs-unified NAV diff `{stress_rep['independent_delay_slip_parity']['p02_native_vs_unified_nav_diff']}`, `P05` flips `{stress_rep['independent_delay_slip_parity']['p05_entry_delay_flips']}/{stress_rep['independent_delay_slip_parity']['p05_entry_delay_checked']}`, `P06` flips `{stress_rep['independent_delay_slip_parity']['p06_exit_delay_flips']}/{stress_rep['independent_delay_slip_parity']['p06_exit_delay_checked']}`, `P08` monotonic `{stress_rep['independent_delay_slip_parity']['p08_stop_slip_strictly_worse_or_equal']}`).",
        f"- **Trial Ledger (`AC-02`):** `M_global={L3_IMMUTABLE_COUNTERS['M_global']}`, `M_2.0={L3_IMMUTABLE_COUNTERS['M_2.0']}`, R2.1 `seq {L3_IMMUTABLE_COUNTERS['r21_wp4_seq']}`, `K={L3_IMMUTABLE_COUNTERS['K']}`, prior `M_v21={led_sum['immutable_counters']['M_v21_prior']}`, package delta **`+{led_sum['m_v21_package_delta']}`** (`{list(led_sum['charged_families'].keys())}`), cumulative **`M_v21={led_sum['m_v21_cumulative']}`** (within Rule L3 soft cap `<= +2` & pre-FINAL-QA cap `<= 18`).",
        "",
        "---",
        "",
        "## 1. Rule Alphas Continuous L3 Scorecard (`ADVERSE_PROXY` Primary + `BASE_PROXY` Agreement)",
        "",
        "| Arm ID | ADV Return | ADV MaxDD | ADV R/DD | BASE Return | Trades | BE (bp/s) | Peak/Mean Lev | 14d / 28d t (vs P) | Sim 95% CI Lo (14d/28d) | Top-10% Ret | Yrs Imp | Verdict |",
        "|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|:---|",
    ]

    for arm_id, arm_bundle in rule_rep["arms"].items():
        adv_s = arm_bundle[ADV]["summary"]
        base_s = arm_bundle[BASE]["summary"]
        v = rule_rep["verdicts"].get(arm_id)
        lev = adv_s["leverage_exposure"]
        if v is None:
            t_str = "—"
            ci_str = "—"
            tail_str = "—"
            yr_str = "—"
            verd_str = "`CONTROL`"
        else:
            t_str = f"{_fmt_num(v['t14_vs_P'], 2)} / {_fmt_num(v['t28_vs_P'], 2)}"
            ci_str = f"{_fmt_num(v['sim_ci95_14d_vs_P'][0], 3)} / {_fmt_num(v['sim_ci95_28d_vs_P'][0], 3)}"
            tail_str = _fmt_pct(v["top_decile_retention"])
            yr_str = f"{v['years_improved']}/{v['years_required']}"
            verd_str = f"**`{v['verdict']}`**"
        lines.append(
            f"| `{arm_id}` | {_fmt_pct(adv_s['net_return'], 2, True)} | {_fmt_pct(adv_s['max_dd'])} "
            f"| {_fmt_num(adv_s['return_over_dd'])} | {_fmt_pct(base_s['net_return'], 2, True)} "
            f"| {adv_s['trades']} | {_fmt_num(adv_s['be_cost_bp_side'])} "
            f"| {_fmt_num(lev['peak_gross_leverage'])}x / {_fmt_num(lev['mean_gross_leverage'])}x "
            f"| {t_str} | {ci_str} | {tail_str} | {yr_str} | {verd_str} |"
        )

    ms = rule_rep["ac02_mechanical_forward_selection"]
    lines.extend(
        [
            "",
            f"- **AC-02 Mechanical Expanding-Year Selection (Zero Same-Fold Leakage):** `ALPHA-01` fold choices = `{ms['alpha01_fold_choice']}`; `ALPHA-04 E` period switches = `{ms['alpha04_period_use_e']}`.",
            "",
            "---",
            "",
            "## 2. C2 Daily-Loss Frontier (`D0/D1/D2` × `3.5%/6%/8%/10%`, `AC-03` Intrabar Sensitivity) & Compounding",
            "",
            "| Arm | Mode | Limit | Basis | ADV Return | MaxDD | ES95 | Worst Day | Peak/Mean Lev | Locks / D2 Flat | Forgone Rebounds | Beats Matched Exp? |",
            "|:---|:---|---:|:---|---:|---:|---:|---:|---:|---:|---:|:---:|",
        ]
    )
    for r in c2_rep["daily_loss_frontier"]:
        if r["base_arm"] not in ("P", top_arm):
            continue
        lines.append(
            f"| `{r['base_arm']}` | `{r['mode']}` | {_fmt_pct(r['limit_fraction'], 1)} | `{r['trigger_basis']}` "
            f"| {_fmt_pct(r['net_return'], 2, True)} | {_fmt_pct(r['max_dd'])} "
            f"| {_fmt_pct(r['daily_es95'])} | {_fmt_pct(r['worst_day'])} "
            f"| {_fmt_num(r['peak_gross_leverage'])}x / {_fmt_num(r['mean_gross_leverage'])}x "
            f"| {r['lock_sets']} / {r['d2_flatten_exits']} | {_fmt_num(r['forgone_rebounds_usdt'], 1)} "
            f"| `{r['beats_matched_exposure_risk_only']}` |"
        )

    lines.extend(
        [
            "",
            "### Small-Balance Compounding (`500 / 800 / 1,000 / 10,000 USDT`, Hist BTC `50` vs `100 USDT` Min-Notional)",
            "",
            "| Arm | Filter Scenario | Init (USDT) | Final NAV | ADV Return | MaxDD | Trades | Filter Rej (BTC) | Mean Risk Dist | Tail Ret vs 10k | Feasible |",
            "|:---|:---|---:|---:|---:|---:|---:|---:|---:|---:|:---:|",
        ]
    )
    for c in c2_rep["compounding_table"]:
        lines.append(
            f"| `{c['base_arm']}` | `{c['filter_scenario']}` | {c['initial_cash_usdt']:.0f} "
            f"| {c['final_nav_usdt']:.2f} | {_fmt_pct(c['net_return'], 2, True)} | {_fmt_pct(c['max_dd'])} "
            f"| {c['trades']} | {c['filter_rejects']} ({c['btc_filter_rejects']}) "
            f"| {_fmt_pct(c['risk_distortion_mean_abs_rel'])} | {_fmt_pct(c['matched_tail_retention_vs_10k'])} "
            f"| **`{c['feasible']}`** |"
        )

    lines.extend(
        [
            "",
            f"- **First Feasible Balance (USDT):** `{c2_rep['first_feasible_balance_usdt']}`.",
            "",
            "---",
            "",
            "## 3. W2 16-Path Stress, Corrected Chronological LBYO, Combined Harsh & 2×2 Collision Matrix",
            "",
        ]
    )
    for arm, fdata in stress_rep["by_finalist"].items():
        lbyo = fdata["paths_16"]["P15_ROBUST_LBYO_CORRECTED"]
        harsh = fdata["combined_harsh_default"]
        sg = fdata["sol_mark_gap_sensitivity"]
        lines.extend(
            [
                f"### Finalist `{arm}` (`{fdata['paths_positive_of_16']}/16` Positive · Combined Harsh: `{_fmt_pct(harsh['net_return'], 2, True)}` / MaxDD `{_fmt_pct(harsh['max_dd'])}` · Corrected LBYO ex-`{lbyo['best_year']}`: `{_fmt_pct(lbyo['net_return'], 2, True)}` / MaxDD `{_fmt_pct(lbyo['max_dd'])}` · SOL Mark-Gap Delta: `{sg['return_delta_pp']:+.2f} pp`)",
                "",
                "| Path / Matrix Cell | Category | Engine | ADV Return | MaxDD | R/DD | Trades | Funding (USDT) |",
                "|:---|:---|:---|---:|---:|---:|---:|---:|",
            ]
        )
        for pid, prow in fdata["paths_16"].items():
            lines.append(
                f"| `{pid}` | `{prow.get('category', '')}` | `{prow.get('engine_used', 'CALENDAR')}` "
                f"| {_fmt_pct(prow['net_return'], 2, True)} | {_fmt_pct(prow['max_dd'])} "
                f"| {_fmt_num(prow.get('return_over_dd'))} | {prow.get('trades', '—')} "
                f"| {_fmt_num(prow.get('funding_usdt'), 2) if 'funding_usdt' in prow else '—'} |"
            )
        for cname, crow in fdata["collision_matrix_combined_harsh"].items():
            lines.append(
                f"| `HARSH:{cname}` | `COLLISION_2X2` | `{crow['engine_used']}` "
                f"| {_fmt_pct(crow['net_return'], 2, True)} | {_fmt_pct(crow['max_dd'])} "
                f"| {_fmt_num(crow.get('return_over_dd'))} | {crow['trades']} "
                f"| {_fmt_num(crow.get('funding_usdt'), 2)} |"
            )
        lines.append("")

    lines.extend(
        [
            f"- **Rank Inversions Across Finalists:** `{len(stress_rep['rank_inversions'])}` (`{stress_rep['rank_inversions']}`)",
            "",
            "---",
            "",
            "## 4. R5 Host Telemetry & Provenance",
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
        f"[PKG-R22-L3-RULE-C2] Start: max_workers={max_workers}, mem_avail={mem_avail:.1f} MiB, "
        f"swap_free={swap_free} MiB",
        flush=True,
    )

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    peak_rss = peak_rss_mib()
    ledger = L3TrialLedger()

    tapes, baseline, _, _, input_audit = load_inputs()
    v_p = VARIANT_BY_NAME["PORT_MOD_175+BATCH+SOL_SUB"]
    p_sigs = variant_signals_v21(v_p, baseline)

    # 1. Rule Alphas L3 + AC-01/AC-02 Mechanical Forward Selection
    t1 = time.monotonic()
    rule_rep, rss1 = run_rule_alphas_l3(tapes, p_sigs, ledger, max_workers=max_workers)
    peak_rss = max(peak_rss, rss1)
    write_json_strict(OUT_DIR / "l3_rule_alphas_report.json", rule_rep)
    top_rule_arm = rule_rep["top_rule_arm_for_c2_stress"]
    mech_sched = rule_rep["ac02_mechanical_forward_selection"]
    print(
        f"[PKG-R22-L3-RULE-C2] Part 1 Rule Alphas L3 done in {time.monotonic() - t1:.2f}s -> "
        f"verdict={rule_rep['rule_champion_verdict']}, top_arm={top_rule_arm}, "
        f"M_v21={ledger.m_v21_cumulative}",
        flush=True,
    )

    # 2. C2 Daily-Loss Frontier (AC-03 Intrabar) & Small-Balance Compounding
    t2 = time.monotonic()
    c2_rep, rss2 = run_c2_frontier_and_compounding(
        tapes,
        p_sigs,
        top_rule_arm=top_rule_arm,
        mech_schedule=mech_sched,
        ledger=ledger,
        max_workers=max_workers,
    )
    peak_rss = max(peak_rss, rss2)
    write_json_strict(OUT_DIR / "c2_frontier_compounding_report.json", c2_rep)
    print(
        f"[PKG-R22-L3-RULE-C2] Part 2 C2 Frontier & Compounding done in {time.monotonic() - t2:.2f}s -> "
        f"first_feasible={c2_rep['first_feasible_balance_usdt']}",
        flush=True,
    )

    # 3. W2 16-Path Stress + Corrected LBYO + Combined Harsh + 2x2 Collision + Parity
    t3 = time.monotonic()
    stress_rep, rss3 = run_stress_lbyo_collision_suite(
        tapes,
        p_sigs,
        finalist_arms=("P", top_rule_arm),
        mech_schedule=mech_sched,
        ledger=ledger,
        max_workers=max_workers,
    )
    peak_rss = max(peak_rss, rss3, peak_rss_mib())
    write_json_strict(OUT_DIR / "stress_lbyo_collision_report.json", stress_rep)
    print(
        f"[PKG-R22-L3-RULE-C2] Part 3 Stress/LBYO/Collision done in {time.monotonic() - t3:.2f}s -> "
        f"parity={stress_rep['independent_delay_slip_parity']['passed']}",
        flush=True,
    )

    if not stress_rep["independent_delay_slip_parity"]["passed"]:
        raise ResearchError(
            f"Independent delay/slip parity FAILED: {stress_rep['independent_delay_slip_parity']}"
        )

    # 4. Write exploration_log.jsonl, SUMMARY.md, manifest.json & SHA256SUMS
    ledger.write_jsonl(OUT_DIR / "exploration_log.jsonl")
    oom_delta = int(oom_count() - oom_start)
    if oom_delta != 0:
        raise ResearchError(f"OOM kill detected during PKG-R22-L3-RULE-C2: delta={oom_delta}")

    host = {
        "max_workers": max_workers,
        "mem_available_mib": round(mem_avail, 2),
        "swap_free_mib": round(swap_free, 2) if swap_free is not None else None,
        "peak_rss_mib": round(peak_rss, 2),
        "oom_kill_delta": oom_delta,
        "elapsed_s": round(time.monotonic() - t_start, 2),
    }

    git_commit = _git_rev("HEAD")
    git_parent = _git_rev("HEAD~1")

    summary_md = _render_summary_md(
        rule_rep=rule_rep,
        c2_rep=c2_rep,
        stress_rep=stress_rep,
        ledger=ledger,
        host=host,
        git_commit=git_commit,
        git_parent=git_parent,
    )
    (OUT_DIR / "SUMMARY.md").write_text(summary_md, encoding="utf-8")

    deliverable_names = (
        "SUMMARY.md",
        "l3_rule_alphas_report.json",
        "c2_frontier_compounding_report.json",
        "stress_lbyo_collision_report.json",
        "exploration_log.jsonl",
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
        "schema": "r22.v22.l3.rule_c2.manifest.v1",
        "package": "PKG-R22-L3-RULE-C2-20261218",
        "git_commit": git_commit,
        "git_parent": git_parent,
        "effective_sol_exit_policy": EFFECTIVE_SOL_EXIT_LABEL,
        "effective_exit_map": dict(EFFECTIVE_PORTFOLIO_EXIT_MAP),
        "clock_count": EXPECTED_OOS_72H_CLOCKS,
        "first_ms": OOS_START_MS,
        "last_ms": LAST_OOS_72H_CLOCK_MS,
        "purge_ms": PURGE_72H_MS,
        "dev_cutoff_ms": DEV_CUTOFF_MS,
        "holdout_unread": True,
        "trade_mode": "DISABLED",
        "rule_champion_verdict": rule_rep["rule_champion_verdict"],
        "top_rule_arm_for_c2_stress": top_rule_arm,
        "alpha02_retirement_confirmed": rule_rep["alpha02_retirement_confirmed"],
        "independent_delay_slip_parity_passed": stress_rep["independent_delay_slip_parity"]["passed"],
        "trial_ledger": ledger.summary(),
        "inputs": input_audit,
        "host": host,
        "deliverables": deliverables,
        "sources": sources,
    }
    write_json_strict(OUT_DIR / "manifest.json", manifest)

    sha_lines = [
        f"{sha256_file(OUT_DIR / name)}  {name}" for name in (*deliverable_names, "manifest.json")
    ]
    (OUT_DIR / "SHA256SUMS").write_text("\n".join(sha_lines) + "\n", encoding="utf-8")

    print(
        f"[PKG-R22-L3-RULE-C2] Sealed bundle at {OUT_DIR}. "
        f"HEAD={git_commit[:12]}, M_v21={ledger.m_v21_cumulative}, "
        f"peak_rss={host['peak_rss_mib']} MiB, elapsed={host['elapsed_s']}s",
        flush=True,
    )


if __name__ == "__main__":
    main()
