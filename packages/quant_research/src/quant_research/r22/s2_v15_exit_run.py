"""Streaming CLI runner, report assembler, SUMMARY.md renderer, and exploration_log writer for PKG-R22-V15-EXIT.

Consumes the published canonical Shared X0 Cache (``PKG-R22-V15-SHARED-X0-20261216``),
runs ``ETHUSDT``, ``BTCUSDT``, and ``SOLUSDT`` independently (one asset at a time for R5
8 GB WSL protection), and writes evidence strictly under
``/root/workspace/quant/evidence/PKG-R22-V15-EXIT-20261216/``:
  - ``asset_reports/{ASSET}_exit_dev.json`` (per-asset/fold structured outputs)
  - ``exit_dev_report.json`` (combined master report)
  - ``SUMMARY.md`` (concise human-readable tables & conclusions)
  - ``exploration_log.jsonl`` (lean V1.5 exploration states: ACTIVE_EXPLORE /
    FEATURE_OR_INTERACTION_ONLY / DEFERRED_OR_RETIRED)
"""

from __future__ import annotations

import argparse
import gc
import json
import os
import resource
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .._common import ResearchError
from .s2_v15_exec_contracts import (
    DATA03_INVENTORY_SHA256,
    DATA03_MANIFEST_PATH,
    DEV_CUTOFF_MS,
    EVAL_START_MS,
    EXIT_EVIDENCE_DIR,
    OOS_START_MS,
    READONLY_H6_EVIDENCE_DIR,
    READONLY_MECH_EVIDENCE_DIR,
    SHARED_X0_EVIDENCE_DIR,
    SUPPORTED_ASSETS,
    V15_BASE_COMMIT,
    V15_EXIT_CONTRACT_VERSION,
    V15ExecutionConfig,
)
from .s2_v15_exec_tape import build_clock_grid_4h, load_dev_tape
from .s2_v15_exec_x0_cache import load_shared_x0_npz
from .s2_v15_exit_eval import EXIT_MANAGERS, evaluate_asset_exit_study
from .s2_v15_exit_streams import build_asset_streams


def _peak_rss_mib() -> float:
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 2)


def _current_pss_mib() -> float | None:
    p = Path("/proc/self/smaps_rollup")
    if not p.is_file():
        return None
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.startswith("Pss:"):
                kb = float(line.split()[1])
                return round(kb / 1024.0, 2)
    except OSError:
        return None
    return None


def _check_single_thread_env() -> None:
    for var in (
        "OPENBLAS_NUM_THREADS",
        "OMP_NUM_THREADS",
        "MKL_NUM_THREADS",
        "NUMEXPR_NUM_THREADS",
        "ARROW_NUM_THREADS",
        "VECLIB_MAXIMUM_THREADS",
    ):
        if os.environ.get(var) != "1":
            raise ResearchError(f"R5 host protection requires {var}=1 (got {os.environ.get(var)!r})")


def _fmt(v: float | None, spec: str = "+.4f") -> str:
    return "—" if v is None else format(v, spec)


def _fmt_pct(v: float | None) -> str:
    return "—" if v is None else f"{v * 100.0:+.2f}%"


def _build_exploration_entries(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Generate lean V1.5 exploration_log.jsonl entries (one per meaningful comparison/conclusion)."""
    now_utc = report["generated_at_utc"]
    entries: list[dict[str, Any]] = []

    for asset in report["assets_order"]:
        ar = report["assets"][asset]
        for dec in ar["L3"]["adaptive_exit_decisions"]:
            sid = dec["stream"]
            mgr = dec["exit"]
            l2_adv = ar["L2"][sid]["managers"][mgr]["ADVERSE_PROXY"]
            l2_null = l2_adv["vs_19shift_null"]
            l3_adv = ar["L3"]["streams"][sid][mgr]["ADVERSE_PROXY"]
            l3_base = ar["L3"]["streams"][sid][mgr]["BASE_PROXY"]

            beats_both = dec["decision"] == "CHALLENGER_CANDIDATE"
            # Determine pragmatic 3-state V1.5 disposition
            if beats_both and l3_adv["net_return"] > 0.0 and (dec["adv_l3_lbwo_vs_X0_TRAIN_SEL"] or 0.0) > 0.0:
                state = "ACTIVE_EXPLORE"
                next_choice = f"carry_{mgr}_to_V15_JOINT_on_{sid}"
            elif beats_both:
                state = "FEATURE_OR_INTERACTION_ONLY"
                next_choice = f"retain_{mgr}_diagnostic_default_X0_on_{sid}"
            else:
                state = "DEFERRED_OR_RETIRED"
                next_choice = f"default_to_X0_drop_{mgr}_on_{sid}"

            entries.append(
                {
                    "ts_utc": now_utc,
                    "package": "PKG-R22-V15-EXIT",
                    "asset": asset,
                    "window": "OOS_2023_2026_DEV",
                    "arms": [f"{sid}:{mgr}"],
                    "controls": [f"{sid}:X0@24H", f"{sid}:X0_TRAIN_SEL", "19shift_ACTIVITY_MATCHED", "CASH"],
                    "result": {
                        "adv_l2_vs_X0@24H_r": dec["adv_l2_vs_X0@24H"],
                        "adv_l2_vs_X0_TRAIN_SEL_r": dec["adv_l2_vs_X0_TRAIN_SEL"],
                        "adv_l2_vs_19shift_lift_r": l2_null["paired_lift_r"],
                        "adv_l2_vs_19shift_t7d": l2_null["t_7d"],
                        "base_l3_return": l3_base["net_return"],
                        "adv_l3_return": l3_adv["net_return"],
                        "adv_l3_vs_X0_TRAIN_SEL": dec["adv_l3_vs_X0_TRAIN_SEL"],
                        "adv_l3_lbwo_vs_X0_TRAIN_SEL": dec["adv_l3_lbwo_vs_X0_TRAIN_SEL"],
                    },
                    "next_choice": next_choice,
                    "state": state,
                    "references": [f"asset_reports/{asset}_exit_dev.json", "exit_dev_report.json"],
                }
            )

        # Log P1 V15-CONT gate verdict per asset
        cg = ar["v15_cont_gate_diagnostic"]
        all_base = cg["populations"]["ALL_CLOCKS_LS"]["BASE_PROXY"]
        all_adv = cg["populations"]["ALL_CLOCKS_LS"]["ADVERSE_PROXY"]
        gate_pass = all_base["clears_v15_cont_gate"]
        entries.append(
            {
                "ts_utc": now_utc,
                "package": "PKG-R22-V15-EXIT",
                "asset": asset,
                "window": "MATURE_TRAIN_PRE_2026",
                "arms": ["V15_CONT_GATE_AGE_X_SIGN_OPEN_R"],
                "controls": ["zero_continuation_gt_1se_both_signs"],
                "result": {
                    "base_clears_gate": all_base["clears_v15_cont_gate"],
                    "adverse_clears_gate": all_adv["clears_v15_cont_gate"],
                    "rho_2026_train": cg["rho_used_for_2026_train_buckets"],
                },
                "next_choice": "gate_open_for_V15_CONT_controller_review" if gate_pass else "defer_V15_CONT",
                "state": "ACTIVE_EXPLORE" if gate_pass else "DEFERRED_OR_RETIRED",
                "references": [f"asset_reports/{asset}_exit_dev.json"],
            }
        )

    return entries


def render_summary_markdown(report: Mapping[str, Any]) -> str:
    """Render concise, audit-grade SUMMARY.md for PKG-R22-V15-EXIT."""
    lines: list[str] = [
        "# PKG-R22-V15-EXIT — Shared V1.5 Execution Layer & X0–X3 Orthogonal Exit Contrasts",
        "",
        f"- **Contract Version**: `{report['contract_version']}`",
        f"- **Generated (UTC)**: `{report['generated_at_utc']}`",
        f"- **Base Commit**: `{report['base_commit']}`",
        f"- **Shared X0 Manifest**: `{report['shared_x0_manifest_path']}` (`status={report['shared_x0_manifest_status']}`, `contract={report['shared_x0_contract_version']}`)",
        f"- **Calendar**: Dec 2021 warm-up, 2022 training seed, expanding OOS `2023 / 2024 / 2025 / 2026-stub` strictly `< 2026-05-01T00:00:00Z`. All L3 accounts share the matched common `2023-01-01` start calendar (`10,000 USDT`, `1%` pre-order NAV risk, `1.5x ATR_4H(14)` hard stop, `3x` max leverage, `10%` prior-bar capacity, `1s` activation, `3s` cancel latency, `PROTECTIVE_FIRST` / `LOW_THEN_HIGH`).",
        f"- **Resource Telemetry**: Peak RSS `{report['runtime']['peak_rss_mib']} MiB`, Peak PSS `{report['runtime']['peak_pss_mib']} MiB`, Total Runtime `{report['runtime']['total_seconds']} s`, `OOM=0`.",
        "",
        "## 1. Executive Decision Summary (Default to X0 Policy)",
        "",
        "**CASH remains incumbent.** Adaptive exits (`X1`, `X2`, `X3`) replace `X0` only if they beat BOTH `X0@24H` and `X0_TRAIN_SEL` in BOTH adverse L2 and adverse L3.",
        "",
        "| Asset | Stream | Exit | Adv L2 vs X0@24H (R) | Adv L2 vs X0_TR (R) | Adv L3 Ret | Adv L3 vs X0_TR | LBWO Adv L3 vs X0_TR | Decision |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for asset in report["assets_order"]:
        ar = report["assets"][asset]
        for dec in ar["L3"]["adaptive_exit_decisions"]:
            lines.append(
                f"| {asset} | `{dec['stream']}` | `{dec['exit']}` | "
                f"{_fmt(dec['adv_l2_vs_X0@24H'])} | {_fmt(dec['adv_l2_vs_X0_TRAIN_SEL'])} | "
                f"{_fmt_pct(dec['adv_l3_return'])} | {_fmt_pct(dec['adv_l3_vs_X0_TRAIN_SEL'])} | "
                f"{_fmt_pct(dec['adv_l3_lbwo_vs_X0_TRAIN_SEL'])} | **{dec['decision']}** |"
            )

    # Per-asset detailed sections
    for asset in report["assets_order"]:
        ar = report["assets"][asset]
        lines.extend(
            [
                "",
                f"## 2. {asset} — L2 Exit Contrasts & 19-Shift `ACTIVITY_MATCHED` Null (OOS 2023–2026)",
                "",
                f"- Adaptive native `lifecycle.replay` parity: `{ar['adaptive_parity']['parity_checked_by_manager']}` checked, `mismatches={ar['adaptive_parity']['mismatches']}`.",
                f"- OOS intact full-day L2 grid: `{ar['oos_l2_clocks']}` clocks (`2023-01-01` .. `2026-04-28`).",
                "",
                "| Stream | Exit | Base Mean R (t7d) | Adv Mean R | Adv vs X0@24H R [t7d / t14d] | Adv 19-Shift Lift R [t7d / t14d] | Null Range [min, max] | Rank /20 | Excl | Fund Phase (C/N) |",
                "| --- | --- | ---: | ---: | --- | --- | --- | ---: | ---: | --- |",
            ]
        )
        for sid in ar["eval_streams"]:
            s_l2 = ar["L2"][sid]["managers"]
            for mgr in EXIT_MANAGERS:
                mb = s_l2[mgr]["BASE_PROXY"]
                ma = s_l2[mgr]["ADVERSE_PROXY"]
                n19 = ma["vs_19shift_null"]
                v24 = ma["vs_X0@24H"]
                fp = n19["funding_phase_balance"]
                fp_str = (
                    f"{fp['cand_settlement_00_08_16_share']:.3f}/{fp['null_settlement_00_08_16_share']:.3f}"
                    if (fp["cand_settlement_00_08_16_share"] is not None and fp["null_settlement_00_08_16_share"] is not None)
                    else "—"
                )
                lines.append(
                    f"| `{sid}` | `{mgr}` | {_fmt(mb['vs_cash']['mean'])} ({_fmt(mb['vs_cash']['t_7d'], '+.2f')}) | "
                    f"{_fmt(ma['vs_cash']['mean'])} | "
                    f"{_fmt(v24['mean'])} [{_fmt(v24['t_7d'], '+.2f')} / {_fmt(v24['t_14d'], '+.2f')}] | "
                    f"{_fmt(n19['paired_lift_r'])} [{_fmt(n19['t_7d'], '+.2f')} / {_fmt(n19['t_14d'], '+.2f')}] | "
                    f"[{_fmt(n19['null_min_r'])}, {_fmt(n19['null_max_r'])}] | "
                    f"{n19['cand_rank_of_20']}/20 | {n19['exclusions_n']} | {fp_str} |"
                )

        # Entry x Exit interaction table
        if ar["interactions"]:
            lines.extend(
                [
                    "",
                    f"### {asset} — Entry × Exit Interactions (Candidate Exit Lift − Peer Exit Lift vs X0@24H, ADVERSE_PROXY)",
                    "",
                    "| Pair | Exit | Cand Lift vs X0@24H (R) | Peer Lift vs X0@24H (R) | Interaction (Cand−Peer) [SE7d, t7d / SE14d] | Direct Cand−Peer at Exit [t7d] |",
                    "| --- | --- | ---: | ---: | --- | --- |",
                ]
            )
            for pair_k, pdata in ar["interactions"].items():
                for mgr in ("X0@12H", "X1", "X2", "X3"):
                    mi = pdata["by_manager"][mgr]["ADVERSE_PROXY"]
                    cl = mi["cand_exit_lift_vs_X0@24H"]
                    pl = mi["peer_exit_lift_vs_X0@24H"]
                    it = mi["interaction_cand_minus_peer_exit_lift"]
                    dr = mi["direct_cand_minus_peer_at_mgr"]
                    lines.append(
                        f"| `{pair_k}` | `{mgr}` | {_fmt(cl['mean'])} | {_fmt(pl['mean'])} | "
                        f"{_fmt(it['mean'])} [{_fmt(it['se_7d'], '.4f')}, {_fmt(it['t_7d'], '+.2f')} / {_fmt(it['se_14d'], '.4f')}] | "
                        f"{_fmt(dr['mean'])} [{_fmt(dr['t_7d'], '+.2f')}] |"
                    )

        # L3 Independent Single-Slot Account Table
        lines.extend(
            [
                "",
                f"### {asset} — L3 Independent Single-Slot Accounts (Matched Calendar 2023-01-01 to 2026-04-30)",
                "",
                "| Policy | Base Ret | Adv Ret | LBWO Adv Ret | Max DD (Adv) | Recov / UW (d) | ES05 (Adv) | Fill Rate | Turnover ($) | All-in BE bps (Base) | Fund ($) | Margin-h | Gap Exp |",
                "| --- | ---: | ---: | ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for p_key in ("PEER:CASH", "PEER:CONSTANT", "PEER:MOMENTUM_24H_12H"):
            pb = ar["L3"]["peers"][p_key]["BASE_PROXY"]
            pa = ar["L3"]["peers"][p_key]["ADVERSE_PROXY"]
            lines.append(
                f"| `{p_key}` | {_fmt_pct(pb['net_return'])} | {_fmt_pct(pa['net_return'])} | "
                f"{_fmt_pct(pa['leave_best_week_out_return'])} | {pa['max_drawdown']*100:.2f}% | "
                f"{pa['longest_completed_recovery_days']}d / {pa['current_underwater_days']}d | "
                f"{_fmt_pct(pa['daily_es05'])} | {_fmt_pct(pa['fill_rate_of_admitted'])} | "
                f"{pa['turnover_usdt']:,.0f} | {_fmt(pb['all_in_break_even_bps'], '+.2f')} | "
                f"{pa['funding_usdt']:+.1f} | {pa['margin_hours']:,.0f} | {pa['mark_gap_exposed_count']} |"
            )
        for sid in ar["eval_streams"]:
            for mgr in EXIT_MANAGERS:
                sb = ar["L3"]["streams"][sid][mgr]["BASE_PROXY"]
                sa = ar["L3"]["streams"][sid][mgr]["ADVERSE_PROXY"]
                lines.append(
                    f"| `{sid}:{mgr}` | {_fmt_pct(sb['net_return'])} | {_fmt_pct(sa['net_return'])} | "
                    f"{_fmt_pct(sa['leave_best_week_out_return'])} | {sa['max_drawdown']*100:.2f}% | "
                    f"{sa['longest_completed_recovery_days']}d / {sa['current_underwater_days']}d | "
                    f"{_fmt_pct(sa['daily_es05'])} | {_fmt_pct(sa['fill_rate_of_admitted'])} | "
                    f"{sa['turnover_usdt']:,.0f} | {_fmt(sb['all_in_break_even_bps'], '+.2f')} | "
                    f"{sa['funding_usdt']:+.1f} | {sa['margin_hours']:,.0f} | {sa['mark_gap_exposed_count']} |"
                )

        # X2 Attribution Table
        lines.extend(
            [
                "",
                f"### {asset} — X2 Partial-TP & Runner Attribution (OOS, BASE_PROXY)",
                "",
                "| Stream | Filled | Projected | Skipped (Inv/Cost/Leg) | Part Trig / Fill | Runner Armed | Runner Exits (Floor/X1/Time/Stop) | Floor Slip vs VWAP (bps, mean/med) | Trig→Open Slip (bps) |",
                "| --- | ---: | ---: | --- | --- | ---: | --- | --- | ---: |",
            ]
        )
        for sid in ar["eval_streams"]:
            x2a = ar["X2_attribution"][sid]
            sk = x2a["skip_by_reason"]
            sk_str = f"{sk.get('SKIP_INVALID_LEVEL',0)}/{sk.get('SKIP_COST_COVER',0)}/{sk.get('SKIP_LEG_FILTER',0)}"
            re = x2a["runner_exits_by_reason"]
            re_str = (
                f"{re.get('RUNNER_FLOOR',0)+re.get('RUNNER_BOTH',0)}/"
                f"{re.get('RUNNER_X1',0)}/{re.get('TIME',0)}/{re.get('PROTECTIVE',0)+re.get('FORCED',0)}"
            )
            fls = x2a["runner_vwap_slippage_floor_exits_bps"]
            fls_str = f"{_fmt(fls['mean'], '+.1f')} / {_fmt(fls['median'], '+.1f')}"
            lines.append(
                f"| `{sid}` | {x2a['filled']} | {x2a['projected_count']} | {sk_str} | "
                f"{x2a['partial_triggered']} / {x2a['partial_filled']} | {x2a['runner_armed']} | "
                f"{re_str} | {fls_str} | {_fmt(x2a['runner_trigger_to_open_slippage_bps']['mean'], '+.1f')} |"
            )

        # 2026 M1 Drawdown Attribution
        dd = ar["drawdown_2026_m1"]
        lines.extend(
            [
                "",
                f"### {asset} — Jan–Apr 2026 M1 Drawdown Attribution (Zero Stub Tuning; Pre-2026 Vol Median={_fmt(dd['pre_2026_vol_24h_median'], '.4f')})",
                "",
                "| Stream | Horizon | 23–25 Mean R (N) | 2026 Mean R (N) | Δ Total R | Kitagawa Mix / Within / Inter (Vol×Side) | Stop Rate (23–25→26) | Fail-4H Rate (23–25→26) | Drag R (23–25→26) | 26 L3 Adm/Disp (Mean L2 R) |",
                "| --- | --- | ---: | ---: | ---: | --- | --- | --- | --- | --- |",
            ]
        )
        for sid in ("M1_COMP_BO_GV", "M1_COMP_BO_Q40", "M1_PEER_UNCOND_BO"):
            for hk in ("X0@12H", "X0@24H"):
                d_h = dd["streams"][sid][hk]
                p0, p1 = d_h["pre_2023_2025"], d_h["stub_2026"]
                kv = d_h["kitagawa_by_vol_x_side"]
                kv_str = (
                    f"{_fmt(kv['mix_effect_r'], '+.3f')} / {_fmt(kv['within_regime_effect_r'], '+.3f')} / {_fmt(kv['interaction_effect_r'], '+.3f')}"
                    if kv.get("supported")
                    else "—"
                )
                l3d = d_h["l3_displacement"].get("stub_2026", {})
                disp_str = (
                    f"{l3d.get('admitted_filled',0)}/{l3d.get('displaced',0)} "
                    f"({_fmt(l3d.get('admitted_mean_l2_r'), '+.2f')}/{_fmt(l3d.get('displaced_mean_l2_r'), '+.2f')})"
                )
                lines.append(
                    f"| `{sid}` | `{hk}` | {_fmt(p0['mean_net_r'], '+.3f')} ({p0['n']}) | "
                    f"{_fmt(p1['mean_net_r'], '+.3f')} ({p1['n']}) | {_fmt(kv.get('total_change_r'), '+.3f')} | "
                    f"{kv_str} | {_fmt_pct(p0['stop_rate'])}→{_fmt_pct(p1['stop_rate'])} | "
                    f"{_fmt_pct(p0['failed_breakout_4h_rate'])}→{_fmt_pct(p1['failed_breakout_4h_rate'])} | "
                    f"{_fmt(p0['mean_friction_plus_funding_drag_r'], '.3f')}→{_fmt(p1['mean_friction_plus_funding_drag_r'], '.3f')} | "
                    f"{disp_str} |"
                )

        # Mark-Gap Audit
        mg = ar["mark_gap_audit"]
        lines.extend(
            [
                "",
                f"### {asset} — Mark-Gap Audit",
                "",
                f"- Missing mark windows: `{mg['mark_gap_windows']}`",
                f"- OOS L2 unsupported clocks by horizon: `{mg['oos_l2_unsupported_by_horizon']}`; active 24H stream hits: `{mg['oos_active_stream_24h_gap_hits']}`",
                f"- L3 accounts with mark-gap exposure: `{mg['l3_accounts_with_exposure']}`",
            ]
        )
        if mg["l3_exposure_details"]:
            lines.extend(
                [
                    "",
                    "| Policy | Cost | Exposed N | Gap PnL ($) | Ret With Gap | Approx Ret Ex-Gap | Exposed UTC Timestamps |",
                    "| --- | --- | ---: | ---: | ---: | ---: | --- |",
                ]
            )
            for row_g in mg["l3_exposure_details"][:20]:
                ts_s = ", ".join(tr["decision_utc"] for tr in row_g["exposed_trades"])
                lines.append(
                    f"| `{row_g['policy']}` | {row_g['cost_name']} | {row_g['exposed_count']} | "
                    f"{row_g['gap_pnl_usdt']:+.2f} | {_fmt_pct(row_g['net_return_with_gap_trades'])} | "
                    f"{_fmt_pct(row_g['approx_return_ex_gap_trades'])} | `{ts_s}` |"
                )

    # Section 3: P1 V15-CONT Gate Diagnostic
    lines.extend(
        [
            "",
            "## 3. P1 `V15-CONT` Gate Diagnostic (Mature Training `< 2026-01-01 - PURGE`, `age × sign(open_R)`)",
            "",
            "Gate requires BOTH a positive bucket mean `> +1 SE` AND a negative bucket mean `< -1 SE` (7-day opening-week block SE).",
            "",
        ]
    )
    for asset in report["assets_order"]:
        cg = report["assets"][asset]["v15_cont_gate_diagnostic"]
        all_b = cg["populations"]["ALL_CLOCKS_LS"]["BASE_PROXY"]
        all_a = cg["populations"]["ALL_CLOCKS_LS"]["ADVERSE_PROXY"]
        rho_map_str = ", ".join(f"{y}:{v['rho']:.5f}" for y, v in cg["rho_by_fold"].items())
        lines.append(
            f"### {asset} (`rho_2026={cg['rho_used_for_2026_train_buckets']:.6f}`, "
            f"per-fold rho: `{{{rho_map_str}}}`, "
            f"BASE Gate: **{'PASS' if all_b['clears_v15_cont_gate'] else 'FAIL'}**, "
            f"ADVERSE Gate: **{'PASS' if all_a['clears_v15_cont_gate'] else 'FAIL'}**)"
        )
        lines.extend(
            [
                "",
                "| Age | Sign(open_R) | N | BASE mean dV (SE7d, t7d) | ADV mean dV (SE7d, t7d) | M1_GV BASE mean dV (N, t7d) |",
                "| ---: | --- | ---: | --- | --- | --- |",
            ]
        )
        gv_b = cg["populations"]["M1_COMP_BO_GV"]["BASE_PROXY"]["buckets"]
        for age in (4, 8, 12, 16, 20):
            for sgn in ("POS", "NONPOS"):
                bk = f"{age}H_{sgn}"
                cb = all_b["buckets"][bk]
                ca = all_a["buckets"][bk]
                cgv = gv_b[bk]
                lines.append(
                    f"| {age}H | {sgn} | {cb['n']} | "
                    f"{_fmt(cb['mean_dv'])} ({_fmt(cb['se_7d'], '.4f')}, {_fmt(cb['t_7d'], '+.2f')}) | "
                    f"{_fmt(ca['mean_dv'])} ({_fmt(ca['se_7d'], '.4f')}, {_fmt(ca['t_7d'], '+.2f')}) | "
                    f"{_fmt(cgv['mean_dv'])} ({cgv['n']}, {_fmt(cgv['t_7d'], '+.2f')}) |"
                )
        lines.append("")

    return "\n".join(lines) + "\n"


def run_exit_dev_study(
    *,
    shared_x0_dir: Path = SHARED_X0_EVIDENCE_DIR,
    output_dir: Path = EXIT_EVIDENCE_DIR,
    assets: tuple[str, ...] = SUPPORTED_ASSETS,
    manifest_path: Path = DATA03_MANIFEST_PATH,
    expected_manifest_sha256: str = DATA03_INVENTORY_SHA256,
    mech_evidence_dir: Path = READONLY_MECH_EVIDENCE_DIR,
    h6_evidence_dir: Path = READONLY_H6_EVIDENCE_DIR,
    config: V15ExecutionConfig | None = None,
    parity_samples_per_manager: int = 12,
) -> dict[str, Any]:
    """Run complete Milestone 2 DEV exit study sequentially per asset and write evidence."""
    t0 = time.monotonic()
    cfg = config or V15ExecutionConfig()
    x0_man_path = shared_x0_dir / "manifest.json"
    if not x0_man_path.is_file():
        raise ResearchError(f"Shared X0 cache manifest missing: {x0_man_path}")
    x0_manifest = json.loads(x0_man_path.read_text(encoding="utf-8"))
    if x0_manifest.get("status") != "READY":
        raise ResearchError(f"Shared X0 cache status is not READY: {x0_manifest.get('status')!r}")

    output_dir.mkdir(parents=True, exist_ok=True)
    asset_dir = output_dir / "asset_reports"
    asset_dir.mkdir(parents=True, exist_ok=True)

    asset_reports: dict[str, Any] = {}
    timings_by_asset: dict[str, Any] = {}
    peak_pss = 0.0

    for asset in assets:
        t_a = time.monotonic()
        tape, tape_src = load_dev_tape(
            asset,
            manifest_path=manifest_path,
            expected_manifest_sha256=expected_manifest_sha256,
        )
        grid = build_clock_grid_4h(
            tape,
            shift_hours=0,
            eval_start_ms=EVAL_START_MS,
            eval_end_ms=DEV_CUTOFF_MS,
        )
        x0_npz_path = shared_x0_dir / f"{asset}_0h.npz"
        x0_arrays = load_shared_x0_npz(x0_npz_path)
        if len(x0_arrays["time"]) != grid.n_clocks or not (x0_arrays["time"] == grid.time).all():
            raise ResearchError(f"Shared X0 clock grid mismatch for {asset}")

        bundle = build_asset_streams(
            asset,
            tape,
            grid,
            x0_arrays,
            mech_evidence_dir=mech_evidence_dir,
            h6_evidence_dir=h6_evidence_dir,
        )
        ar = evaluate_asset_exit_study(
            asset,
            tape,
            grid,
            x0_arrays,
            bundle,
            config=cfg,
            parity_samples_per_manager=parity_samples_per_manager,
        )
        pss_now = _current_pss_mib()
        if pss_now is not None and pss_now > peak_pss:
            peak_pss = pss_now
        t_sec = round(time.monotonic() - t_a, 2)
        ar["runtime"] = {
            "seconds": t_sec,
            "peak_rss_mib": _peak_rss_mib(),
            "current_pss_mib": pss_now,
            "tape_source": tape_src,
            "x0_cache_file": str(x0_npz_path),
        }
        timings_by_asset[asset] = ar["runtime"]
        asset_reports[asset] = ar

        # Persist per-asset/fold structured JSON atomically
        ap_tmp = asset_dir / f".{asset}_exit_dev.json.tmp"
        ap_fin = asset_dir / f"{asset}_exit_dev.json"
        ap_tmp.write_text(json.dumps(ar, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")
        os.replace(ap_tmp, ap_fin)

        print(
            f"[V15-EXIT] Completed {asset} in {t_sec}s "
            f"(rss={_peak_rss_mib()} MiB, pss={pss_now} MiB, "
            f"adaptive_pairs={ar['adaptive_parity']['unique_pairs_priced']})",
            flush=True,
        )
        del tape, grid, x0_arrays, bundle
        gc.collect()

    report: dict[str, Any] = {
        "package": "PKG-R22-V15-EXIT",
        "contract_version": V15_EXIT_CONTRACT_VERSION,
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "base_commit": V15_BASE_COMMIT,
        "data03_inventory_sha256": expected_manifest_sha256,
        "shared_x0_manifest_path": str(x0_man_path),
        "shared_x0_manifest_status": x0_manifest["status"],
        "shared_x0_contract_version": x0_manifest["contract_version"],
        "risk_contract": cfg.as_dict(),
        "assets_order": list(assets),
        "assets": asset_reports,
        "runtime": {
            "total_seconds": round(time.monotonic() - t0, 2),
            "peak_rss_mib": _peak_rss_mib(),
            "peak_pss_mib": round(peak_pss, 2) if peak_pss > 0.0 else None,
            "oom_events": 0,
            "by_asset": timings_by_asset,
        },
    }

    # Write master report, SUMMARY.md, and exploration_log.jsonl atomically
    rep_tmp = output_dir / ".exit_dev_report.json.tmp"
    rep_fin = output_dir / "exit_dev_report.json"
    rep_tmp.write_text(json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")
    os.replace(rep_tmp, rep_fin)

    sum_md = render_summary_markdown(report)
    sum_tmp = output_dir / ".SUMMARY.md.tmp"
    sum_fin = output_dir / "SUMMARY.md"
    sum_tmp.write_text(sum_md, encoding="utf-8")
    os.replace(sum_tmp, sum_fin)

    exp_entries = _build_exploration_entries(report)
    log_tmp = output_dir / ".exploration_log.jsonl.tmp"
    log_fin = output_dir / "exploration_log.jsonl"
    log_tmp.write_text(
        "\n".join(json.dumps(e, sort_keys=True, allow_nan=False) for e in exp_entries) + "\n",
        encoding="utf-8",
    )
    os.replace(log_tmp, log_fin)

    return report


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run PKG-R22-V15-EXIT DEV study across ETH/BTC/SOL.")
    parser.add_argument("--shared-x0-dir", type=Path, default=SHARED_X0_EVIDENCE_DIR)
    parser.add_argument("--output-dir", type=Path, default=EXIT_EVIDENCE_DIR)
    parser.add_argument("--parity-samples", type=int, default=12)
    parser.add_argument("--skip-thread-check", action="store_true")
    args = parser.parse_args(argv)
    if not args.skip_thread_check:
        _check_single_thread_env()
    report = run_exit_dev_study(
        shared_x0_dir=args.shared_x0_dir,
        output_dir=args.output_dir,
        parity_samples_per_manager=args.parity_samples,
    )
    print(
        f"[V15-EXIT] DONE at {args.output_dir} "
        f"(total={report['runtime']['total_seconds']}s, peak_rss={report['runtime']['peak_rss_mib']} MiB, "
        f"peak_pss={report['runtime']['peak_pss_mib']} MiB)",
        flush=True,
    )


if __name__ == "__main__":
    main()


__all__ = [
    "render_summary_markdown",
    "run_exit_dev_study",
]
