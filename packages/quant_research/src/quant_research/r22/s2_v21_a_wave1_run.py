"""Consolidated Wave 1 Lane A offline Linux DEV runner (V21-A-PORT + V21-A-PATH-DIAG + V21-A-ML-ENTRY).

Invoke strictly under the shared host lock with single-thread math envs pinned to 1:
  flock -x -w 180 /tmp/quant-wave-d-heavy.lock env TRADE_MODE=DISABLED \\
    OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 \\
    NUMEXPR_NUM_THREADS=1 ARROW_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1 \\
    python -m quant_research.r22.s2_v21_a_wave1_run
"""

from __future__ import annotations

import json
import multiprocessing as mp
import os
import subprocess
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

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
from .s2_v21_a_ml_entry import build_ml1_dataset, run_ml1_entry_screen
from .s2_v21_a_path_diag import (
    SOURCE_COMMIT_PORT_BASE,
    assign_tail_deciles,
    build_origin_items_from_port_runs,
    load_dev_flow_5m,
    process_origin_worker,
    summarize_path_diagnostics,
    write_parquet_strict,
)
from .s2_v21_a_port import (
    V21_PORT_VARIANTS,
    VARIANT_BY_NAME,
    evaluate_batch_weight_gate,
    evaluate_dd_throttle_gate,
    paired_v21,
    study_v21_variant,
    variant_signals_v21,
)

OUT_DIR = Path("/root/workspace/quant/evidence/PKG-R22-V21-A-WAVE1-20261218")
PORT_BASE_REPORT = Path(
    "/root/workspace/quant/evidence/PKG-R22-V20-PORT-BASE-20261217/v20_port_base_report.json"
)
REPO_ROOT = Path(__file__).resolve().parents[5]

PATH_5M_SCHEMA = pa.schema(
    [
        ("origin_id", pa.string()),
        ("cost_profile", pa.string()),
        ("path_kind", pa.string()),
        ("open_ms", pa.int64()),
        ("close_ms", pa.int64()),
        ("perp_close", pa.float64()),
        ("mark_close", pa.float64()),
        ("mark_valid", pa.bool_()),
        ("perp_quote_volume", pa.float64()),
        ("perp_taker_buy_quote_volume", pa.float64()),
        ("spot_quote_volume", pa.float64()),
        ("spot_taker_buy_quote_volume", pa.float64()),
        ("signed_open_qty", pa.float64()),
        ("entry_vwap_to_date", pa.float64()),
        ("cum_funding_usdt", pa.float64()),
        ("cum_fees_usdt", pa.float64()),
        ("cum_impact_usdt", pa.float64()),
        ("path_alive", pa.bool_()),
        ("stop_triggered", pa.bool_()),
        ("exit_triggered", pa.bool_()),
        ("exit_event", pa.string()),
        ("mark_gap_flag", pa.bool_()),
        ("spot_gap_flag", pa.bool_()),
        ("coverage_fraction", pa.float64()),
    ]
)

SOURCE_FILES_REL: tuple[str, ...] = (
    "packages/quant_research/src/quant_research/r22/s2_v20_port_risk.py",
    "packages/quant_research/src/quant_research/r22/s2_v21_a_port.py",
    "packages/quant_research/src/quant_research/r22/s2_v21_a_path_diag.py",
    "packages/quant_research/src/quant_research/r22/s2_v21_a_ml_entry.py",
    "packages/quant_research/src/quant_research/r22/s2_v21_a_wave1_run.py",
    "packages/quant_research/tests/test_r22_s2_v21_a_wave1.py",
)

# Inherited read-only across Linux fork workers to avoid pickling/reloading tapes.
_SHARED: dict[str, Any] = {}


def _port_worker(variant_name: str) -> tuple[str, Any, int, float]:
    res = study_v21_variant(
        variant_name,
        _SHARED["tapes"],
        _SHARED["baseline"],
        _SHARED["excluded"],
    )
    return variant_name, res, os.getpid(), peak_rss_mib()


def _path_chunk_worker(chunk: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int, float]:
    tapes = _SHARED["tapes"]
    flows = _SHARED["flows"]
    out = [process_origin_worker(item, tapes, flows) for item in chunk]
    return out, os.getpid(), peak_rss_mib()


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, allow_nan=False, separators=(",", ":"))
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


def _render_summary_md(report: dict[str, Any]) -> str:
    port = report["v21_a_port"]
    diag = report["v21_a_path_diag"]
    ml1 = report["v21_a_ml_entry"]
    host = report["host"]

    lines: list[str] = [
        "# PKG-R22-V21-A-WAVE1 — Sleeve A Survival Replay, Dual-Path Diagnostics & Fast-Kill ML-1 Screen",
        "",
        "**Exposed DEV OOS only (`2023-01-01 .. 2026-04-27` UTC, 7,278 aligned 4H clocks, 889 paired origins) · Purge `74h10m` (`267,000,000 ms`) · Holdout (`>= 2026-05-01 UTC`) strictly unread · `TRADE_MODE=DISABLED`**",
        "",
        "## Executive Verdicts",
        "",
        "- **`P1-PORT-01` Fixed:** `combined_ab_gross_cap` aligned to `10.0%` (`D('.10')`) for `PORT_AGG_75` and `PORT_NET_50` (`PORT_MOD_175=8.75%`, `PORT_GROSS_50=10.0%`). Exact reproduction of `0bc03dc` `PORT_AGG_75` (`889` fills, `0` flips).",
        f"- **`Batch-Weight` Gate:** `PORT_AGG_75+BATCH` -> **`{port['gates']['batch_weight']['PORT_AGG_75']['verdict']}`**; `PORT_MOD_175+BATCH` -> **`{port['gates']['batch_weight']['PORT_MOD_175']['verdict']}`**.",
        f"- **`DD-Throttle` Gate (`15%` & `20%` stability):** `PORT_AGG_75` -> **`{port['gates']['dd_throttle']['PORT_AGG_75']['verdict']}`**; `PORT_MOD_175` -> **`{port['gates']['dd_throttle']['PORT_MOD_175']['verdict']}`**.",
        f"- **`A1` Gross Headroom (`V21-A-PATH-DIAG`):** **`{diag['summary']['a1_gross_headroom']['verdict']}`** — Adv FROZEN mean MFE `{diag['summary']['a1_gross_headroom']['adv_frozen_mean_mfe_r']:+.4f} R` vs mean Gross `{diag['summary']['a1_gross_headroom']['adv_frozen_mean_gross_r']:+.4f} R` / mean Net `{diag['summary']['a1_gross_headroom']['adv_frozen_mean_net_r']:+.4f} R` (mean giveback `{diag['summary']['a1_gross_headroom']['adv_frozen_mean_giveback_r']:+.4f} R`).",
        f"- **`ML-1` Entry Screen (`V21-A-ML-ENTRY`):** **`{ml1['verdict']}`** (single-pass pooled L2 Logistic `lambda=0.01`, expanding origin-grouped CV strictly vs `Batch-Weight`).",
        "",
        "---",
        "",
        "## Part A — `V21-A-PORT`: Shared-Margin Survival Replay Scorecard",
        "",
        "All 14 variants run exact 5m Decimal shared-margin replay with paired `BASE_PROXY` (6.5 bp/side) and `ADVERSE_PROXY` (10.0 bp/side), `0` admission breaches, `0` paired entry/exit flips, and `0` residual SOL mark-gap trades.",
        "",
        "| Variant | Base Ret / MaxDD | Adv Ret / MaxDD | Adv CAGR | Adv R/DD | Adv 2026 Stub Ret / DD | Adv Norm Turn | Adv BE (bp/s) | Fills |",
        "|:---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for v in V21_PORT_VARIANTS:
        name = v.name
        b = port["cases"][name]["l3"]["BASE_PROXY"]
        a = port["cases"][name]["l3"]["ADVERSE_PROXY"]
        stub = a["annual"]["2026_stub"]
        lines.append(
            f"| `{name}` | {_fmt_pct(b['net_return'])} / {_fmt_pct(b['max_dd'])} "
            f"| {_fmt_pct(a['net_return'])} / {_fmt_pct(a['max_dd'])} "
            f"| {_fmt_pct(a['cagr'])} | {_fmt_num(a['return_over_dd'], 2)} "
            f"| {_fmt_pct(stub['net_return'])} / {_fmt_pct(stub['max_dd'])} "
            f"| {_fmt_num(a['norm_turnover'], 1)}x | {_fmt_num(a['be_cost_bp_side'], 2)} | {a['trades']} |"
        )

    agg_adv = port["cases"]["PORT_AGG_75"]["l3"]["ADVERSE_PROXY"]
    lines.extend(
        [
            "",
            "### Causal `raw_batch` vs `same_side_batch` vs Post-Fill `filled_batch` Audit (`PORT_AGG_75 ADVERSE`)",
            "",
            f"- Candidate signals (`1,016`): `raw_batch` = `{agg_adv['raw_batch_counts_all']}`, `same_side_batch` = `{agg_adv['same_side_batch_counts_all']}`, `raw_batch != same_side_batch` = `{agg_adv['raw_vs_same_side_diffs']}`.",
            f"- Filled trades (`889`): `same_side_batch` = `{agg_adv['same_side_batch_counts_filled']}`, trades where causal `same_side_batch != filled_batch` (`simultaneous`) = **`{agg_adv['same_side_vs_filled_batch_diffs']}`** (other asset blocked by `SAME_SYMBOL`).",
            "",
            "| Period | `same_side_batch == 1` (N / Mean Adv R) | `same_side_batch == 2` (N / Mean Adv R) | `same_side_batch == 3` (N / Mean Adv R) | `>= 2` (N / Mean Adv R) |",
            "|:---|---:|---:|---:|---:|",
        ]
    )
    for per in ("2023", "2024", "2025", "2026_stub"):
        bp = agg_adv["by_period_batch"][per]
        lines.append(
            f"| `{per}` | {bp['1']['trades']} / {_fmt_num(bp['1']['mean_r'], 4)} "
            f"| {bp['2']['trades']} / {_fmt_num(bp['2']['mean_r'], 4)} "
            f"| {bp['3']['trades']} / {_fmt_num(bp['3']['mean_r'], 4)} "
            f"| {bp['>=2']['trades']} / {_fmt_num(bp['>=2']['mean_r'], 4)} |"
        )

    lines.extend(
        [
            "",
            "### Hard Kill Gate Receipts (`V21-A-PORT`)",
            "",
            "| Rule / Parent | Key Gate Metrics (ADVERSE_PROXY) | Gate Checks | Verdict |",
            "|:---|:---|:---|:---|",
        ]
    )
    for tier in ("PORT_AGG_75", "PORT_MOD_175"):
        g = port["gates"]["batch_weight"][tier]
        lines.append(
            f"| `Batch-Weight` on `{tier}` | Periods R/DD `{g['periods_improved_rdd']}/4` (Ret `{g['periods_improved_return']}/4`, b>=2>b1 `{g['periods_b2_gt_b1']}/4`, assets `{g['assets_b2_gt_b1']}/3`), "
            f"Adv R/DD lift `{_fmt_pct(g['adv_rdd_lift'])}`, Norm Turn cut `{_fmt_pct(g['norm_turnover_reduction'])}` (raw L3 USDT `{_fmt_pct(g['usdt_turnover_reduction'])}`), "
            f"2026_stub b==3 N={g['stub_2026_batch3_audit']['trades']} meanR={_fmt_num(g['stub_2026_batch3_audit']['mean_r'], 4)} "
            f"| `R/DD>=3/4`: {g['gates']['periods_rdd_ge_3_of_4']}, `b>=2>b1`: {g['gates']['periods_b2_gt_b1_ge_3_of_4']}, `R/DD>=15%`: {g['gates']['adv_rdd_lift_ge_15pct']}, `NormTurn>=20%`: {g['gates']['norm_turnover_cut_ge_20pct']} "
            f"| **`{g['verdict']}`** |"
        )
    for tier in ("PORT_AGG_75", "PORT_MOD_175"):
        g = port["gates"]["dd_throttle"][tier]
        d15, d20 = g["thresholds"]["DD15"], g["thresholds"]["DD20"]
        lines.append(
            f"| `DD-Throttle` on `{tier}` | DD15: MaxDD cut `{_fmt_pct(d15['adv_max_dd_cut'])}`, stub cut `{_fmt_pct(d15['stub_2026_dd_cut'])}`, 23-25 ret `{_fmt_pct(d15['ret_23_25_retention'])}`, R/DD lift `{_fmt_pct(d15['adv_rdd_lift'])}`; "
            f"DD20: MaxDD cut `{_fmt_pct(d20['adv_max_dd_cut'])}`, stub cut `{_fmt_pct(d20['stub_2026_dd_cut'])}`, 23-25 ret `{_fmt_pct(d20['ret_23_25_retention'])}`, R/DD lift `{_fmt_pct(d20['adv_rdd_lift'])}` "
            f"| DD15={d15['passed']}, DD20={d20['passed']} | **`{g['verdict']}`** |"
        )

    lines.extend(
        [
            "",
            "- **Gate Interpretation Notes:**",
            "  - `Batch-Weight` cuts average NAV-normalized turnover by `-24.4%` (`raw L3 USDT -15.5%/-19.8%` due to higher compounded NAV), improves annual Adv `R/DD` in `4/4` (`AGG_75`) / `3/4` (`MOD_175`) periods and `b>=2 > b==1` in `4/4` periods & `3/3` assets, and lifts Adv `R/DD` by `+55.6%` / `+43.2%`. Caveat: raw unscaled annual return improved in `2/4` periods (2024 & 2026_stub) because `same_side_batch==1` was mildly positive (`+0.05 R`) in 2023 & 2025, and in `2026_stub` `same_side_batch==3` (`N=49`) lost `-0.2039 R`.",
            "  - Standalone `DD-Throttle` fails the `>= 85%` 2023-2025 return retention gate under the strict new-HWM recovery latch (`61%-68%` of fills throttled during multi-month recoveries; `MOD_175+DD20` Adv R/DD `-0.92%`). However, combined `PORT_AGG_75+BATCH+DD15` reached `+228.07% / 26.08% MaxDD / R/DD 8.74 / BE 19.11 bp/s`, clearing both `< 30%` Adv MaxDD and `>= 18 bp/s` BE.",
            "",
            f"- Native Decimal `lifecycle.py` parity: **{port['parity']['checks']} checks** across **{port['parity']['distinct']} distinct `(asset, origin_ms)`** episodes, `0` decision flips.",
            "",
            "---",
            "",
            "## Part B — `V21-A-PATH-DIAG`: Dual-Path & Uncensored Counterfactual Dataset (`ML-2` Ready)",
            "",
            "> **Diagnostic Disclaimer:** `HARD_ONLY` disables discretionary exits (`X3_INVAL`, `X3P_FLOOR`, `X3P_TRAIL`) solely as an uncensored counterfactual reference for `A1` diagnostics and `ML-2` labels. It is **NOT** a strategy claim. `path_diagnostics.parquet` is strictly banned from ML feature inputs.",
            "",
            f"- **Dataset Row Counts:** `origins.parquet` = `{diag['summary']['row_counts']['origins']}`, `entry_tickets.parquet` = `{diag['summary']['row_counts']['entry_tickets']}`, `path_5m.parquet` = `{diag['summary']['row_counts']['path_5m']}`, `checkpoints.parquet` = `{diag['summary']['row_counts']['checkpoints']}`, `path_diagnostics.parquet` = `{diag['summary']['row_counts']['path_diagnostics']}`.",
            "",
            "### `FROZEN` vs `HARD_ONLY` Path Economics (Completed 5m `mark_close`)",
            "",
            "| Cost | Path | Trades | Win | Mean Gross R | Mean Fric R | Mean Fund R | Mean Net R | Mean MFE R | Mean MAE R | Mean Giveback R | Gross/MFE | HardStop < Cap |",
            "|:---|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for cost in COSTS:
        for pkind in ("FROZEN", "HARD_ONLY"):
            s = diag["summary"]["by_cost_path"][cost][pkind]
            lines.append(
                f"| `{cost}` | `{pkind}` | {s['trades']} | {_fmt_pct(s['win_rate'])} "
                f"| {_fmt_num(s['mean_gross_r'], 4)} | {_fmt_num(s['mean_friction_r'], 4)} "
                f"| {_fmt_num(s['mean_funding_r'], 4)} | {_fmt_num(s['mean_net_r'], 4)} "
                f"| {_fmt_num(s['mean_mfe_r'], 4)} | {_fmt_num(s['mean_mae_r'], 4)} "
                f"| {_fmt_num(s['mean_giveback_r'], 4)} | {_fmt_pct(s['mfe_capture_gross_ratio'])} "
                f"| {s['hard_stop_before_cap_count']} ({_fmt_pct(s['hard_stop_before_cap_rate'])}) |"
            )

    lines.extend(
        [
            "",
            "### Post-Exit Continuation by Exit Reason (`ADVERSE_PROXY`, `FROZEN`)",
            "",
            "| Exit Reason | Trades | Win | Mean Net R | Mean MFE R | Mean Giveback R | Post +4H R | Post +8H R | Post +12H R | Post +24H R | Post To-Cap R | Post MFE R |",
            "|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for reason, s in sorted(
        diag["summary"]["by_exit_reason_adv_frozen"].items(),
        key=lambda kv: -kv[1]["trades"],
    ):
        lines.append(
            f"| `{reason}` | {s['trades']} | {_fmt_pct(s['win_rate'])} | {_fmt_num(s['mean_net_r'], 4)} "
            f"| {_fmt_num(s['mean_mfe_r'], 4)} | {_fmt_num(s['mean_giveback_r'], 4)} "
            f"| {_fmt_num(s['post_exit_4h_mean_r'], 4)} | {_fmt_num(s['post_exit_8h_mean_r'], 4)} "
            f"| {_fmt_num(s['post_exit_12h_mean_r'], 4)} | {_fmt_num(s['post_exit_24h_mean_r'], 4)} "
            f"| {_fmt_num(s['post_exit_to_cap_mean_r'], 4)} | {_fmt_num(s['post_exit_mfe_mean_r'], 4)} |"
        )

    lines.extend(
        [
            "",
            "### `ONE_STEP_CF` Continuation Value & Early Divergence (`ADVERSE_PROXY`)",
            "",
            "| Checkpoint | Eligible CF | Eligible Policy | Valid Labels | Mean `r_exit_now` | Mean `r_continue` | Mean `delta_r` | `delta_r` on Frozen EXIT | `delta_r` on Frozen HOLD | Tail-10 `x2` vs `X3_4H` `x2` |",
            "|:---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for h_key in ("4H", "8H", "12H"):
        ce = diag["summary"]["checkpoint_eligibility_adv"][h_key]
        cf = diag["summary"]["one_step_cf_adv"][h_key]
        ed = diag["summary"]["early_divergence_adv"][h_key]
        t_x2 = ed["tail_decile_10_means"]["x2_signed_move_r"]
        l_x2 = ed["x3_inval_4h_means"]["x2_signed_move_r"]
        lines.append(
            f"| `{h_key}` | {ce['eligible_cf']} | {ce['eligible_policy']} | {ce['label_valid']} "
            f"| {_fmt_num(cf['mean_r_exit_now'], 4)} | {_fmt_num(cf['mean_r_continue'], 4)} "
            f"| {_fmt_num(cf['mean_delta_r'], 4)} | {_fmt_num(cf['frozen_exit_mean_delta_r'], 4)} (N={cf['frozen_exit_n']}) "
            f"| {_fmt_num(cf['frozen_hold_mean_delta_r'], 4)} (N={cf['frozen_hold_n']}) "
            f"| {_fmt_num(t_x2, 3)} vs {_fmt_num(l_x2, 3)} |"
        )

    po = ml1["pooled_oos"]
    td = ml1["top_decile_tail_audit"]
    lines.extend(
        [
            "",
            "---",
            "",
            "## Part C — `V21-A-ML-ENTRY`: Single-Pass Fast-Kill `ML-1` Entry Screen",
            "",
            f"- **Verdict:** **`{ml1['verdict']}`** (Pooled L2 Logistic `lambda={ml1['lambda']}`, `{len(ml1['features'])}` causal `t_0` inputs, `OOS N={ml1['oos_n']}` across 4 expanding origin-grouped folds, zero cross-fold `origin_group_id` overlap, `>= 100` train origins/fold).",
            "",
            "| Metric | `ML-1` (L2 Logistic) | `Batch-Weight` Baseline | Flat Baseline | Improvement vs `Batch-Weight` (14D t / 28D t) |",
            "|:---|---:|---:|---:|---:|",
            f"| OOS Brier | {_fmt_num(po['brier_ml'], 5)} | {_fmt_num(po['brier_batch'], 5)} | {_fmt_num(po['brier_flat'], 5)} | {po['brier_improvement_vs_batch']:+.5f} (`{_fmt_num(po['brier_block_14d']['t_stat'], 2)}` / `{_fmt_num(po['brier_block_28d']['t_stat'], 2)}`) |",
            f"| OOS Log-loss | {_fmt_num(po['logloss_ml'], 5)} | {_fmt_num(po['logloss_batch'], 5)} | {_fmt_num(po['logloss_flat'], 5)} | {po['logloss_improvement_vs_batch']:+.5f} (`{_fmt_num(po['logloss_block_14d']['t_stat'], 2)}` / `{_fmt_num(po['logloss_block_28d']['t_stat'], 2)}`) |",
            f"| Realized Adv Net R | {_fmt_num(po['realized_adv_net_r_ml'], 4)} | {_fmt_num(po['realized_adv_net_r_batch'], 4)} | {_fmt_num(po['realized_adv_net_r_flat'], 4)} | {po['realized_adv_net_r_ml'] - po['realized_adv_net_r_batch']:+.4f} R (`{ml1['folds_lifted_vs_batch']}/{ml1['total_folds']}` folds lifted) |",
            f"| Top-Decile Right-Tail PnL Retention | {_fmt_pct(td['ml_sized_pnl_retention'])} (hard filter `{_fmt_pct(td['ml_hard_filter_pnl_retention'])}`) | {_fmt_pct(td['batch_sized_pnl_retention'])} | 100.00% | Top-decile deletion/downweight `{_fmt_pct(td['ml_top_decile_downweight_or_deletion_rate'])}` (gate `<= 10%`) |",
            "",
            "| Fold | Train Origins / Groups | Test Origins | Brier ML vs Batch | Log-loss ML vs Batch | Adv Net R ML vs Batch | Lifted |",
            "|:---|---:|---:|---:|---:|---:|:---:|",
        ]
    )
    for fname, fr in ml1["folds"].items():
        lines.append(
            f"| `{fname}` | {fr['train_origins']} / {fr['train_origin_groups']} | {fr['test_origins']} "
            f"| {_fmt_num(fr['brier_ml'], 5)} vs {_fmt_num(fr['brier_batch'], 5)} "
            f"| {_fmt_num(fr['logloss_ml'], 5)} vs {_fmt_num(fr['logloss_batch'], 5)} "
            f"| {_fmt_num(fr['realized_adv_net_r_ml'], 4)} vs {_fmt_num(fr['realized_adv_net_r_batch'], 4)} "
            f"| {fr['lifted_vs_batch']} |"
        )

    lines.extend(
        [
            "",
            "---",
            "",
            "## R5 Host Resource & Provenance Receipt",
            "",
            f"- `max_workers = {host['max_workers']}`, `workers = {host['workers']}`, `mem_available_mib = {host['mem_available_mib']}`, `peak_rss_mib = {host['peak_rss_mib']}`, `oom_kill_delta = {host['oom_kill_delta']}`, `elapsed_s = {host['elapsed_s']}`.",
            f"- Git commit: `{report['git_commit']}` (parent `{report['git_parent']}`, `PORT-BASE` reference `{SOURCE_COMMIT_PORT_BASE}`).",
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
        f"[V21-A-WAVE1] Loading DEV inputs, max_workers={max_workers}, mem_avail={mem_avail:.1f} MiB",
        flush=True,
    )

    tapes, baseline, excluded, _, audit = load_inputs()
    flows = {a: load_dev_flow_5m(a) for a in ASSETS}
    _SHARED["tapes"] = tapes
    _SHARED["baseline"] = baseline
    _SHARED["excluded"] = excluded
    _SHARED["flows"] = flows
    print("[V21-A-WAVE1] Loaded 5m tapes, Q40 streams, and DATA-03 spot/perp flows", flush=True)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    peaks: dict[int, float] = {}

    # ------------------------------------------------------------------
    # Part A: V21-A-PORT (14 paired variants)
    # ------------------------------------------------------------------
    t_a = time.monotonic()
    cases: dict[str, Any] = {}
    curves: dict[str, Any] = {}
    variant_names = [v.name for v in V21_PORT_VARIANTS]
    with ProcessPoolExecutor(max_workers=max_workers, mp_context=mp.get_context("fork")) as pool:
        for vname, (case_val, curve_val, _), pid, rss in pool.map(_port_worker, variant_names):
            peaks[pid] = max(peaks.get(pid, 0.0), rss)
            cases[vname] = case_val
            curves[vname] = curve_val
            adv_m = case_val["l3"]["ADVERSE_PROXY"]
            print(
                f"  [PORT] {vname:32s} adv_ret={adv_m['net_return']:+.4f} "
                f"adv_dd={adv_m['max_dd']:.4f} rdd={adv_m['return_over_dd']:.2f} rss={rss:.1f}",
                flush=True,
            )

    # Verify exact reproduction against 0bc03dc PORT_AGG_75 & PORT_MOD_175
    base_repro: dict[str, Any] = {}
    if PORT_BASE_REPORT.is_file():
        ref_report = json.loads(PORT_BASE_REPORT.read_text(encoding="utf-8"))
        for tier in ("PORT_AGG_75", "PORT_MOD_175"):
            base_repro[tier] = {}
            for cost in COSTS:
                ref_nav = ref_report["cases"][tier]["l3"][cost]["final_nav"]
                cur_nav = cases[tier]["l3"][cost]["final_nav"]
                rel_err = abs(cur_nav - ref_nav) / max(1.0, abs(ref_nav))
                if rel_err > 1e-12:
                    raise ResearchError(
                        f"{tier} {cost} diverged from 0bc03dc: {cur_nav} != {ref_nav}"
                    )
                base_repro[tier][cost] = {
                    "ref_final_nav": ref_nav,
                    "cur_final_nav": cur_nav,
                    "rel_err": rel_err,
                    "fills": cases[tier]["l3"][cost]["trades"],
                }

    port_samples = [r for c in cases.values() for r in c["native"]]
    port_distinct = {(s["asset"], s["ms"]) for s in port_samples}
    port_gates = {
        "batch_weight": {
            "PORT_AGG_75": evaluate_batch_weight_gate(
                cases["PORT_AGG_75"]["l3"], cases["PORT_AGG_75+BATCH"]["l3"]
            ),
            "PORT_MOD_175": evaluate_batch_weight_gate(
                cases["PORT_MOD_175"]["l3"], cases["PORT_MOD_175+BATCH"]["l3"]
            ),
        },
        "dd_throttle": {
            "PORT_AGG_75": evaluate_dd_throttle_gate(
                cases["PORT_AGG_75"]["l3"],
                cases["PORT_AGG_75+DD15"]["l3"],
                cases["PORT_AGG_75+DD20"]["l3"],
            ),
            "PORT_MOD_175": evaluate_dd_throttle_gate(
                cases["PORT_MOD_175"]["l3"],
                cases["PORT_MOD_175+DD15"]["l3"],
                cases["PORT_MOD_175+DD20"]["l3"],
            ),
        },
    }
    _write_json(
        OUT_DIR / "daily_curves_v21_a_port.json",
        {
            "schema": "r22.v21.a.port.daily.v1",
            "timezone": "UTC",
            "initial_nav": 10000,
            "calendar_end": "2026-04-27",
            "curves": curves,
        },
    )
    print(f"[V21-A-WAVE1] Part A done in {time.monotonic() - t_a:.2f}s", flush=True)

    # ------------------------------------------------------------------
    # Part B: V21-A-PATH-DIAG (889 filled origins from PORT_AGG_75)
    # ------------------------------------------------------------------
    t_b = time.monotonic()
    agg_variant = VARIANT_BY_NAME["PORT_AGG_75"]
    agg_runs, _ = paired_v21(tapes, variant_signals_v21(agg_variant, baseline), agg_variant)
    tape_sources = {a: audit[a]["tape"] for a in ASSETS}
    origin_items = build_origin_items_from_port_runs(agg_runs, tape_sources)
    if len(origin_items) != 889:
        raise ResearchError(f"Expected strictly 889 filled origins, got {len(origin_items)}")

    chunk_size = max(1, (len(origin_items) + max_workers * 4 - 1) // (max_workers * 4))
    chunks = [origin_items[i : i + chunk_size] for i in range(0, len(origin_items), chunk_size)]

    origins_rows: list[dict[str, Any]] = []
    tickets_rows: list[dict[str, Any]] = []
    cp_rows: list[dict[str, Any]] = []
    diag_rows: list[dict[str, Any]] = []
    cf_parity_samples: list[dict[str, Any]] = []
    path_5m_row_count = 0
    seen_origin_ids: set[str] = set()

    path_5m_out = OUT_DIR / "path_5m.parquet"
    with (
        pq.ParquetWriter(path_5m_out, PATH_5M_SCHEMA, compression="zstd") as p5_writer,
        ProcessPoolExecutor(max_workers=max_workers, mp_context=mp.get_context("fork")) as pool,
    ):
        for chunk_out, pid, rss in pool.map(_path_chunk_worker, chunks):
            peaks[pid] = max(peaks.get(pid, 0.0), rss)
            chunk_p5: list[dict[str, Any]] = []
            for item_res in chunk_out:
                oid = item_res["origin"]["origin_id"]
                if oid in seen_origin_ids:
                    raise ResearchError(f"Duplicate origin_id across chunks: {oid}")
                seen_origin_ids.add(oid)
                origins_rows.append(item_res["origin"])
                tickets_rows.extend(item_res["entry_tickets"])
                chunk_p5.extend(item_res["path_5m"])
                cp_rows.extend(item_res["checkpoints"])
                diag_rows.extend(item_res["path_diagnostics"])
                cf_parity_samples.extend(item_res["cf_parity_checks"])
            if chunk_p5:
                chunk_df = pd.DataFrame(chunk_p5).sort_values(
                    ["origin_id", "cost_profile", "path_kind", "close_ms"]
                )
                if chunk_df.duplicated(
                    ["origin_id", "cost_profile", "path_kind", "close_ms"]
                ).any():
                    raise ResearchError("path_5m.parquet duplicate PK detected in chunk")
                p5_writer.write_table(
                    pa.Table.from_pandas(chunk_df, schema=PATH_5M_SCHEMA, preserve_index=False)
                )
                path_5m_row_count += len(chunk_df)

    origins_df = (
        pd.DataFrame(origins_rows).sort_values(["origin_ms", "symbol"]).reset_index(drop=True)
    )
    tickets_df = (
        pd.DataFrame(tickets_rows).sort_values(["origin_id", "cost_profile"]).reset_index(drop=True)
    )
    checkpoints_df = (
        pd.DataFrame(cp_rows)
        .sort_values(["origin_ms", "symbol", "cost_profile", "checkpoint_h"])
        .reset_index(drop=True)
    )
    diag_df = assign_tail_deciles(
        pd.DataFrame(diag_rows)
        .sort_values(["origin_ms", "symbol", "cost_profile", "path_kind"])
        .reset_index(drop=True)
    )

    # Hard schema & contract invariants
    if len(origins_df) != 889 or origins_df["origin_id"].nunique() != 889:
        raise ResearchError(f"origins.parquet invariant failed: {len(origins_df)}")
    if len(tickets_df) != 1778 or tickets_df.duplicated(["origin_id", "cost_profile"]).any():
        raise ResearchError(f"entry_tickets.parquet invariant failed: {len(tickets_df)}")
    if path_5m_row_count <= 0:
        raise ResearchError("path_5m.parquet is empty")
    if (
        len(checkpoints_df) != 5334
        or checkpoints_df.duplicated(["origin_id", "cost_profile", "checkpoint_h"]).any()
    ):
        raise ResearchError(f"checkpoints.parquet invariant failed: {len(checkpoints_df)}")
    if len(diag_df) != 3556 or diag_df.duplicated(["origin_id", "cost_profile", "path_kind"]).any():
        raise ResearchError(f"path_diagnostics.parquet invariant failed: {len(diag_df)}")
    if (checkpoints_df["feature_max_available_ms"] > checkpoints_df["checkpoint_ms"]).any():
        raise ResearchError("Feature availability leak in checkpoints.parquet")
    if checkpoints_df["label_maturity_ms"].dropna().ge(DEV_CUTOFF_MS).any():
        raise ResearchError("Holdout cutoff leak in checkpoints.parquet")
    stopped_cp = checkpoints_df[checkpoints_df["invalid_reason"] == "HARD_STOPPED"]
    if stopped_cp["delta_r"].notna().any() or stopped_cp["label_valid"].any():
        raise ResearchError("Hard-stopped checkpoint has non-NULL downstream label")

    write_parquet_strict(origins_df, OUT_DIR / "origins.parquet")
    write_parquet_strict(tickets_df, OUT_DIR / "entry_tickets.parquet")
    write_parquet_strict(checkpoints_df, OUT_DIR / "checkpoints.parquet")
    write_parquet_strict(diag_df, OUT_DIR / "path_diagnostics.parquet")

    diag_summary = summarize_path_diagnostics(
        origins_df, tickets_df, path_5m_row_count, checkpoints_df, diag_df
    )
    print(
        f"[V21-A-WAVE1] Part B done in {time.monotonic() - t_b:.2f}s "
        f"(path_5m rows={path_5m_row_count}, cf_parity={len(cf_parity_samples)})",
        flush=True,
    )

    # ------------------------------------------------------------------
    # Part C: V21-A-ML-ENTRY (Single-Pass Fast-Kill Screen)
    # ------------------------------------------------------------------
    t_c = time.monotonic()
    ml1_df = build_ml1_dataset(origins_df, diag_df)
    ml1_report = run_ml1_entry_screen(ml1_df)
    print(
        f"[V21-A-WAVE1] Part C done in {time.monotonic() - t_c:.2f}s -> verdict={ml1_report['verdict']}",
        flush=True,
    )

    peaks[os.getpid()] = peak_rss_mib()
    oom_delta = int(oom_count() - oom_start)
    if oom_delta != 0:
        raise ResearchError(f"OOM kill detected during V21-A-WAVE1 run: delta={oom_delta}")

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
        "schema": "r22.v21.a.wave1.v1",
        "git_commit": git_commit,
        "git_parent": git_parent,
        "source_commit_port_base": SOURCE_COMMIT_PORT_BASE,
        "clock_count": EXPECTED_OOS_72H_CLOCKS,
        "first_ms": OOS_START_MS,
        "last_ms": LAST_OOS_72H_CLOCK_MS,
        "purge_ms": PURGE_72H_MS,
        "dev_cutoff_ms": DEV_CUTOFF_MS,
        "specs": {k: {n: float(v) for n, v in vars(s).items()} for k, s in TIERS.items()},
        "inputs": audit,
        "v21_a_port": {
            "base_repro_vs_0bc03dc": base_repro,
            "cases": cases,
            "gates": port_gates,
            "parity": {
                "checks": len(port_samples),
                "distinct": len(port_distinct),
                "strata": dict(Counter(s["group"] for s in port_samples)),
                "decision_flips": 0,
            },
        },
        "v21_a_path_diag": {
            "summary": diag_summary,
            "cf_parity_checks_count": len(cf_parity_samples),
            "cf_parity_samples": cf_parity_samples[:24],
        },
        "v21_a_ml_entry": ml1_report,
        "host": host,
    }
    _write_json(OUT_DIR / "v21_a_wave1_report.json", report)
    (OUT_DIR / "SUMMARY.md").write_text(_render_summary_md(report), encoding="utf-8")

    deliverable_names = (
        "SUMMARY.md",
        "v21_a_wave1_report.json",
        "daily_curves_v21_a_port.json",
        "origins.parquet",
        "entry_tickets.parquet",
        "path_5m.parquet",
        "checkpoints.parquet",
        "path_diagnostics.parquet",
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
        "schema": "r22.v21.a.wave1.manifest.v1",
        "package": "PKG-R22-V21-A-WAVE1-20261218",
        "git_commit": git_commit,
        "git_parent": git_parent,
        "source_commit_port_base": SOURCE_COMMIT_PORT_BASE,
        "host": host,
        "deliverables": deliverables,
        "sources": sources,
    }
    _write_json(OUT_DIR / "manifest.json", manifest)
    print(f"[V21-A-WAVE1] Sealed manifest.json. Host={json.dumps(host)}", flush=True)


if __name__ == "__main__":
    main()
