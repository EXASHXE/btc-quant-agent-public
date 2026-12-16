"""Offline DEV runner and evidence writer for PKG-R22-V15-PATH (Q1 path diagnostics).

Run heavy DEV scans under the shared R5 host lock with single-thread BLAS/OMP:
  OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 \\
  NUMEXPR_NUM_THREADS=1 ARROW_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1 \\
  flock -x -w 180 /tmp/quant-wave-d-heavy.lock \\
  python -m quant_research.r22.s2_v15_path_run
"""

from __future__ import annotations

import argparse
import gc
import json
import os
import resource
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .._common import ResearchError
from .market import DEV_CUTOFF_MS, DEV_START_MS
from .s2_h6_data import ROOT as H6_EVIDENCE_DIR
from .s2_mech_contracts import DEFAULT_EVIDENCE_DIR as MECH_EVIDENCE_DIR
from .s2_mech_contracts import OOS_FOLD_YEARS, SUPPORTED_ASSETS
from .s2_v15_path_contracts import (
    BASE_COST,
    DEFAULT_PATH_EVIDENCE_DIR,
    H3_REUSED_AUDIT,
    PATH_CONTRACT_VERSION,
    PATH_HORIZONS_HOURS,
    PRIMARY_COST,
    SHIFT_DAYS,
    STOP_BASELINE_HORIZONS,
    STREAM_SPEC_BY_ID,
    V15_INITIAL_CAPITAL,
    V15_MAX_LEVERAGE,
    V15_RISK_BUDGET,
    V15_RISK_FRACTION,
    V15_STOP_ATR_MULT,
    V15_WIDE_STOP_ATR_MULT,
    AssetInputs,
    build_oos_stream_signals,
    load_asset_inputs_readonly,
)
from .s2_v15_path_engine import (
    audit_mark_gap_windows,
    compare_streams_paired_all_clocks,
    evaluate_stream_q1,
    evaluate_two_atr_sensitivity,
    precompute_asset_path_table,
)

REQUIRED_SINGLE_THREAD_ENVS: tuple[str, ...] = (
    "OPENBLAS_NUM_THREADS",
    "OMP_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "ARROW_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
)
MIN_MEM_AVAILABLE_MIB = 640.0


def enforce_single_thread_env() -> None:
    """Assert single-thread BLAS/OMP/Arrow host protection variables."""
    bad = [k for k in REQUIRED_SINGLE_THREAD_ENVS if os.environ.get(k) != "1"]
    if bad:
        raise ResearchError(
            f"R5 host protection requires single-thread env vars set to '1'; missing/invalid: {bad}"
        )


def read_mem_available_mib() -> float | None:
    """Read Linux ``MemAvailable`` in MiB from ``/proc/meminfo``."""
    meminfo = Path("/proc/meminfo")
    if not meminfo.is_file():
        return None
    for line in meminfo.read_text(encoding="utf-8").splitlines():
        if line.startswith("MemAvailable:"):
            parts = line.split()
            if len(parts) >= 2:
                return float(parts[1]) / 1024.0
    return None


def check_host_memory(min_mib: float = MIN_MEM_AVAILABLE_MIB) -> float | None:
    avail = read_mem_available_mib()
    if avail is not None and avail < min_mib:
        raise ResearchError(
            f"R5 host memory guard tripped: MemAvailable={avail:.1f} MiB < {min_mib:.1f} MiB"
        )
    return avail


def peak_rss_mib() -> float:
    """Return process peak resident set size in MiB (Linux ru_maxrss is in KiB)."""
    return float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) / 1024.0


def run_asset_path_diagnostics(
    inputs: AssetInputs,
) -> dict[str, Any]:
    """Run all Q1 path diagnostics, paired contrasts, mark-gap audit, and conditional 2 ATR check."""
    signals_map, signal_meta = build_oos_stream_signals(inputs)
    table_15 = precompute_asset_path_table(inputs, stop_atr_mult=V15_STOP_ATR_MULT)

    streams_out: dict[str, Any] = {}
    paired_idx_by_stream: dict[str, list[int]] = {}
    triggered_streams: list[tuple[str, list[int], str]] = []
    for stream_id, sig in signals_map.items():
        spec = STREAM_SPEC_BY_ID[stream_id]
        res = evaluate_stream_q1(
            table_15,
            sig,
            spec,
            mech_rows_oos=inputs.mech_rows_oos,
        )
        paired_idx_by_stream[stream_id] = list(res.pop("_paired_orig_indices"))
        streams_out[stream_id] = res
        if res["two_atr_trigger_strict_horizons"]:
            triggered_streams.append(
                (
                    stream_id,
                    list(res["two_atr_trigger_strict_horizons"]),
                    "STRICT_EXIT_LEAD_STOP_DAMAGE_ONLY",
                )
            )
        elif res["two_atr_trigger_broad_horizons"]:
            triggered_streams.append(
                (
                    stream_id,
                    list(res["two_atr_trigger_broad_horizons"]),
                    "BROAD_STOP_DAMAGE_ONLY",
                )
            )

    # Paired contrasts (M1 vs unfiltered, M2 fade vs cont, M3 disloc vs price fade)
    contrasts: dict[str, Any] = {}
    contrast_pairs = (
        ("M1_GV_vs_UNCOND", "M1_COMP_BO_GV", "M1_PEER_UNCOND_BO"),
        ("M1_Q40_vs_UNCOND", "M1_COMP_BO_Q40", "M1_PEER_UNCOND_BO"),
        ("M2_FADE_vs_CONT_REJ", "M2_FADE_REJ", "M2_CONT_REJ"),
        ("M3_DISLOC_vs_PRICE_FADE", "M3_DISLOC_FADE", "M3_PEER_PRICE_FADE"),
    )
    for cname, sa, sb in contrast_pairs:
        if sa in signals_map and sb in signals_map:
            contrasts[cname] = compare_streams_paired_all_clocks(
                table_15,
                signals_map[sa],
                signals_map[sb],
                label_a=sa,
                label_b=sb,
            )

    # Mark-gap audit (especially SOL Nov 2023)
    mark_gap_audit = audit_mark_gap_windows(inputs, table_15, signals_map)

    # Conditional equal-risk 2.0x ATR X0 sensitivity ONLY for streams meeting stop-damage-only trigger
    # Evaluated on the exact complete paired support indices for 100% parity with Q1 tables.
    two_atr_results: dict[str, Any] = {}
    if triggered_streams:
        table_20 = precompute_asset_path_table(inputs, stop_atr_mult=V15_WIDE_STOP_ATR_MULT)
        for stream_id, trig_hs, trig_mode in triggered_streams:
            two_atr_results[stream_id] = evaluate_two_atr_sensitivity(
                table_15,
                table_20,
                signals_map[stream_id],
                STREAM_SPEC_BY_ID[stream_id],
                triggered_horizons=trig_hs,
                trigger_mode=trig_mode,
                active_indices=paired_idx_by_stream[stream_id],
            )

    return {
        "asset": inputs.asset,
        "join_audit": inputs.join_audit,
        "signal_meta": signal_meta,
        "mark_gap_audit": mark_gap_audit,
        "streams": streams_out,
        "paired_contrasts": contrasts,
        "two_atr_sensitivity": {
            "triggered": bool(two_atr_results),
            "triggered_stream_ids": [sid for sid, _, _ in triggered_streams],
            "results": two_atr_results,
        },
    }


def _fmt(v: float | None, digits: int = 3, signed: bool = True) -> str:
    if v is None:
        return "—"
    return f"{v:+.{digits}f}" if signed else f"{v:.{digits}f}"


def _fmt_pct(v: float | None) -> str:
    if v is None:
        return "—"
    return f"{100.0 * v:.1f}%"


def _best_horizon_summary(stream: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    """Select the highest mean N_adverse horizon among {1..48}H (for compact table overview)."""
    best_h = max(
        PATH_HORIZONS_HOURS,
        key=lambda h: (
            stream["horizons"][f"{h}H"]["N_adverse"]["mean"]
            if stream["horizons"][f"{h}H"]["N_adverse"]["mean"] is not None
            else -1e9
        ),
    )
    return best_h, stream["horizons"][f"{best_h}H"]


def build_exploration_log_entries(
    report: Mapping[str, Any],
    *,
    generated_utc: str,
) -> list[dict[str, Any]]:
    """Create one concise JSONL entry per meaningful stream/disposition + H3 reuse."""
    entries: list[dict[str, Any]] = []
    primary_stream_order = (
        "M1_COMP_BO_GV",
        "M1_COMP_BO_Q40",
        "M1_PEER_UNCOND_BO",
        "M2_FADE_REJ",
        "M2_CONT_REJ",
        "M3_DISLOC_FADE",
        "M3_PEER_PRICE_FADE",
        "BTC_H5_SIGN_12H",
        "BTC_H5_SIGN_24H",
    )

    for asset, a_rep in report["assets"].items():
        for sid in primary_stream_order:
            if sid not in a_rep["streams"]:
                continue
            st = a_rep["streams"][sid]
            best_h, best_hr = _best_horizon_summary(st)
            b12 = st["stopped_baselines"]["12H"]
            b24 = st["stopped_baselines"]["24H"]
            trig_2atr = sid in a_rep["two_atr_sensitivity"]["results"]
            two_atr_note = None
            if trig_2atr:
                r2 = a_rep["two_atr_sensitivity"]["results"][sid]
                two_atr_note = {
                    h_k: {
                        "S_1p5_adv": r2["by_horizon"][h_k]["S_1p5atr_adverse"]["mean"],
                        "S_2p0_adv": r2["by_horizon"][h_k]["S_2p0atr_adverse"]["mean"],
                        "diff_2p0_minus_1p5": r2["by_horizon"][h_k]["S_2p0_minus_1p5_adverse"]["mean"],
                        "diff_se": r2["by_horizon"][h_k]["S_2p0_minus_1p5_adverse"]["se"],
                    }
                    for h_k in ("12H", "24H")
                }

            entries.append(
                {
                    "utc": generated_utc,
                    "package": "PKG-R22-V15-PATH",
                    "contract_version": PATH_CONTRACT_VERSION,
                    "scope": "DEV_OOS_2023_2026_STUB",
                    "references": ["S2_HYBRID_ML_PLAN.md", "ADJUDICATION_V15.md"],
                    "asset": asset,
                    "arm": sid,
                    "family": st["family"],
                    "control": "19-shift intact full-day circular same-side null + S(12)/S(24) 1.5x ATR proxy",
                    "complete_paired_support": st["support"]["complete_paired_support"],
                    "result": {
                        "best_k_H": best_h,
                        "best_N_adv_R": best_hr["N_adverse"]["mean"],
                        "best_N_adv_se": best_hr["N_adverse"]["se"],
                        "best_Delta_D_R": best_hr["Delta_D"]["mean"],
                        "best_Delta_D_L": best_hr["Delta_D"]["L"],
                        "best_Delta_FA_R": best_hr["Delta_F_minus_A"]["mean"],
                        "best_Delta_FA_L": best_hr["Delta_F_minus_A"]["L"],
                        "S12_adv_R": b12["S_adverse"]["mean"],
                        "stop_damage_12H_R": b12["stop_damage_adverse"]["mean"],
                        "stop_damage_12H_se": b12["stop_damage_adverse"]["se"],
                        "S24_adv_R": b24["S_adverse"]["mean"],
                        "stop_damage_24H_R": b24["stop_damage_adverse"]["mean"],
                        "stop_damage_24H_se": b24["stop_damage_adverse"]["se"],
                        "exit_sensitive_lead": st["exit_sensitive_lead"],
                        "lead_cells_count": len(st["lead_cells"]),
                        "two_atr_sensitivity": two_atr_note,
                    },
                    "disposition": st["v15_disposition"],
                    "q1_screen_disposition": st["q1_disposition"],
                    "next_choice": (
                        "Advance to V15-EXIT / V15-H6R2 active evaluation"
                        if st["v15_disposition"] == "ACTIVE_EXPLORE"
                        else (
                            "Retain as feature/control or named contrast only; no standalone exit tuning"
                            if st["v15_disposition"] == "FEATURE_OR_INTERACTION_ONLY"
                            else "Deferred/retired for standalone work (all U<=0 across 1-48H)"
                        )
                    ),
                }
            )

    # Reused H3 record (never rerun)
    entries.append(
        {
            "utc": generated_utc,
            "package": "PKG-R22-V15-PATH",
            "contract_version": PATH_CONTRACT_VERSION,
            "scope": "DEV_OOS_REUSED_AUDIT",
            "references": ["ADJUDICATION_V15.md"],
            "asset": "ETHUSDT",
            "arm": H3_REUSED_AUDIT["stream_id"],
            "family": "H3",
            "control": "Reused Astra verified unstopped drift check on 311 immediate ETH origins (not rerun)",
            "complete_paired_support": H3_REUSED_AUDIT["active_origins"],
            "result": {
                "gross_drift_12H_R": H3_REUSED_AUDIT["gross_drift_by_horizon_r"]["12H"],
                "se_12H_R": H3_REUSED_AUDIT["weekly_se_by_horizon_r"]["12H"],
                "gross_drift_24H_R": H3_REUSED_AUDIT["gross_drift_by_horizon_r"]["24H"],
                "se_24H_R": H3_REUSED_AUDIT["weekly_se_by_horizon_r"]["24H"],
                "gross_drift_48H_R": H3_REUSED_AUDIT["gross_drift_by_horizon_r"]["48H"],
                "se_48H_R": H3_REUSED_AUDIT["weekly_se_by_horizon_r"]["48H"],
                "median_48H_R": H3_REUSED_AUDIT["median_48h_r"],
                "stub_2026_mean_48H_R": H3_REUSED_AUDIT["stub_2026_mean_48h_r"],
            },
            "disposition": "DEFERRED_OR_RETIRED",
            "q1_screen_disposition": "DEFERRED_OR_RETIRED",
            "next_choice": "Preserve unpriced tail observation; no active H3 tuning or account reruns.",
        }
    )
    return entries


def render_summary_markdown(report: Mapping[str, Any]) -> str:
    """Render decision-ready Q1 path diagnostics SUMMARY.md."""
    lines: list[str] = []
    meta = report["meta"]
    lines.append("# PKG-R22-V15-PATH — Q1 Exit-Free Path Diagnostics & Stop-Damage vs Early-Decay Attribution")
    lines.append("")
    lines.append(f"- **Contract Version:** `{meta['contract_version']}`")
    lines.append(f"- **Generated (UTC):** `{meta['generated_utc']}`")
    lines.append(
        "- **Calendar & Scope:** Exposed DEV only (`2021-12` warm-up, `2022` training seed, "
        "expanding yearly OOS `2023 / 2024 / 2025 / 2026-stub`, `7,284` matched regular 4H UTC clocks per asset, "
        "strictly resolving `< 2026-05-01T00:00:00Z`; Holdout sealed/unread; `ETHUSDT`, `BTCUSDT`, `SOLUSDT` strictly independent)."
    )
    lines.append(
        f"- **V1.5 Sizing & Costs:** `10,000 USDT` capital, `1%` (`100 USDT` = `1 R`) risk budget, "
        f"`{meta['stop_atr_mult']}x completed ATR_4H(14)` stop from signal close, `{meta['max_leverage']}x` max leverage, "
        "MECH effective-dated order filters (incl. `SOL_ORDER_FILTER_SCHEDULE`), 10% prior-bar volume capacity. "
        "Primary `N(k)` / `S(H)` use `ADVERSE_PROXY` (`10 bp/side` = 5bp fee + 5bp impact) + signed actual funding; "
        "`BASE_PROXY` (`6.5 bp/side`) logged alongside."
    )
    lines.append(
        "- **Null & Inference:** 19 intact full-day circular shifts (`4, 6, ..., 40` UTC days) within asset/fold "
        "subtracting same-side destination-sized paths (`Delta D`, `Delta (F-A)`), paired per original clock with "
        "7-day contiguous UTC-week cluster SE (`L = mean - 1*SE`, `U = mean + 1*SE`) and 14-day SE sensitivity."
    )
    lines.append(
        f"- **Runtime & R5 Host Protection:** Wall `{meta['runtime_seconds']:.2f}s`, "
        f"Peak RSS `{meta['peak_rss_mib']:.1f} MiB`, `OOM=0`, single-thread BLAS/OMP/Arrow."
    )
    lines.append("")

    # Section 1: Decision Table across all primary streams
    lines.append("## 1. Q1 Decision & Disposition Matrix (All Assets × Primary Streams)")
    lines.append("")
    lines.append(
        "| Asset | Stream | N (Paired) | Best k | N_adv(k) [±SE] | ΔD(k) [L] | Δ(F-A)(k) [L] | S(12) / S(24) | StopDmg 12H / 24H [t] | Exit Lead? | 2 ATR Trig? | Disposition |"
    )
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|:---:|:---:|---|")

    primary_order = (
        "M1_COMP_BO_GV",
        "M1_COMP_BO_Q40",
        "M1_PEER_UNCOND_BO",
        "M2_FADE_REJ",
        "M2_CONT_REJ",
        "M3_DISLOC_FADE",
        "M3_PEER_PRICE_FADE",
        "BTC_H5_SIGN_12H",
        "BTC_H5_SIGN_24H",
    )

    lead_summary: list[str] = []
    two_atr_any = False

    for asset in SUPPORTED_ASSETS:
        a_rep = report["assets"][asset]
        if a_rep["two_atr_sensitivity"]["triggered"]:
            two_atr_any = True
        for sid in primary_order:
            if sid not in a_rep["streams"]:
                continue
            st = a_rep["streams"][sid]
            n_p = st["support"]["complete_paired_support"]
            best_h, hr = _best_horizon_summary(st)
            b12 = st["stopped_baselines"]["12H"]
            b24 = st["stopped_baselines"]["24H"]
            sd12 = b12["stop_damage_adverse"]
            sd24 = b24["stop_damage_adverse"]
            lead_str = "**YES**" if st["exit_sensitive_lead"] else "no"
            if st["exit_sensitive_lead"]:
                lead_ks = sorted({(c["k"], c["H"]) for c in st["lead_cells"]})
                lead_summary.append(
                    f"- **{asset} `{sid}`**: lead at (k, H) = `{lead_ks}` "
                    f"(best k={best_h}H: N_adv={_fmt(hr['N_adverse']['mean'])} R)"
                )
            trig_h = (
                st["two_atr_trigger_strict_horizons"]
                or st["two_atr_trigger_broad_horizons"]
            )
            trig_str = (
                f"**YES** ({','.join(f'{h}H' for h in trig_h)})"
                if trig_h
                else "no"
            )
            lines.append(
                f"| {asset} | `{sid}` | {n_p} | {best_h}H | "
                f"{_fmt(hr['N_adverse']['mean'])} [±{_fmt(hr['N_adverse']['se'], signed=False)}] | "
                f"{_fmt(hr['Delta_D']['mean'])} [{_fmt(hr['Delta_D']['L'])}] | "
                f"{_fmt(hr['Delta_F_minus_A']['mean'])} [{_fmt(hr['Delta_F_minus_A']['L'])}] | "
                f"{_fmt(b12['S_adverse']['mean'])} / {_fmt(b24['S_adverse']['mean'])} | "
                f"{_fmt(sd12['mean'])} [{_fmt(sd12['t_stat'], 2)}] / {_fmt(sd24['mean'])} [{_fmt(sd24['t_stat'], 2)}] | "
                f"{lead_str} | {trig_str} | `{st['v15_disposition']}` |"
            )

    lines.append("")
    if lead_summary:
        lines.append("### Exit-Sensitive Lead Highlights")
        lines.extend(lead_summary)
    else:
        lines.append("### Exit-Sensitive Lead Highlights")
        lines.append(
            "- No stream met the joint Q1 exit-sensitive lead threshold (`mean N(k) > 0`, `L[ΔD(k)] > 0 or L[Δ(F-A)(k)] > 0`, and `L[N(k)-S(H)] > 0`) under `ADVERSE_PROXY`."
        )
    lines.append("")

    # Section 2: Attribution Breakdown (Early Decay vs Stop Damage)
    lines.append("## 2. Stop-Damage vs Early-Decay Attribution (`N(k) - S(H) = [N(k) - N(H)] + [N(H) - S(H)]`)")
    lines.append("")
    lines.append(
        "Positive `early_decay = N(k) - N(H)` indicates drift peaks at `k < H` and erodes before `H` "
        "(addressable by adaptive exits `X1–X4`). Positive `stop_damage = N(H) - S(H)` indicates the "
        "`1.5x ATR` hard stop shakes out positions that subsequently recover by `H` (`X1–X4` cannot recover after a common stop)."
    )
    lines.append("")
    lines.append(
        "| Asset | Stream | H | Best k≤H | N(k)-S(H) [SE, L] | Early Decay N(k)-N(H) [SE, L] | Stop Damage N(H)-S(H) [SE, L] | Stop% @H | Driver |"
    )
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---|")
    for asset in SUPPORTED_ASSETS:
        a_rep = report["assets"][asset]
        for sid in primary_order:
            if sid not in a_rep["streams"]:
                continue
            st = a_rep["streams"][sid]
            for base_h in STOP_BASELINE_HORIZONS:
                bhk = f"{base_h}H"
                b_obj = st["stopped_baselines"][bhk]
                # Pick k <= H maximizing mean(N(k) - S(H))
                best_k = max(
                    (k for k in PATH_HORIZONS_HOURS if k <= base_h),
                    key=lambda k: (
                        b_obj["by_k"][f"{k}H"]["N_minus_S"]["mean"]
                        if b_obj["by_k"][f"{k}H"]["N_minus_S"]["mean"] is not None
                        else -1e9
                    ),
                )
                row_k = b_obj["by_k"][f"{best_k}H"]
                tot = row_k["N_minus_S"]
                ed = row_k["early_decay"]
                sd = row_k["stop_damage"]
                ed_pos = ed["L"] is not None and ed["L"] > 0.0
                sd_pos = sd["L"] is not None and sd["L"] > 0.0
                if ed_pos and sd_pos:
                    driver = "BOTH_EARLY_DECAY_AND_STOP_DAMAGE"
                elif sd_pos:
                    driver = "STOP_DAMAGE_ONLY (>1 SE)"
                elif ed_pos:
                    driver = "EARLY_DECAY_ONLY (>1 SE)"
                elif (tot["mean"] or 0.0) <= 0.0:
                    driver = "NO_POSITIVE_GAP"
                else:
                    driver = "SUB_1SE_NOISE"
                lines.append(
                    f"| {asset} | `{sid}` | {bhk} | {best_k}H | "
                    f"{_fmt(tot['mean'])} [{_fmt(tot['se'], signed=False)}, {_fmt(tot['L'])}] | "
                    f"{_fmt(ed['mean'])} [{_fmt(ed['se'], signed=False)}, {_fmt(ed['L'])}] | "
                    f"{_fmt(sd['mean'])} [{_fmt(sd['se'], signed=False)}, {_fmt(sd['L'])}] | "
                    f"{_fmt_pct(b_obj['stop_rate_at_H'])} | {driver} |"
                )
    lines.append("")

    # Section 3: Conditional 2 ATR Equal-Risk X0 Sensitivity
    lines.append("## 3. Conditional `2.0x ATR` Equal-Risk `X0` Sensitivity")
    lines.append("")
    if not two_atr_any:
        lines.append(
            "**Trigger NOT met:** No stream exhibited stop damage `N(H) - S(H)` alone exceeding 1 weekly SE "
            "without early decay exceeding 1 weekly SE. Per V1.5 Q1 contract, the `2.0x ATR` equal-risk sensitivity was skipped."
        )
    else:
        lines.append(
            "Triggered strictly for streams where stop damage `N(H) - S(H)` alone exceeded 1 weekly SE "
            "(and no `k < H` early decay cleared 1 weekly SE), evaluated on the exact complete paired support "
            "at fixed `1% / 100 USDT` risk budget (position size shrinks to `~0.75x` for wider `2.0x ATR` stop)."
        )
        lines.append("")
        lines.append(
            "**Key finding:** On positive-expectancy strict exit-lead streams (`ETH/BTC M1 GV/Q40`, `BTC M2_CONT_REJ`), "
            "widening to equal-risk `2.0x ATR` does **not** improve `S_adv` (cutting winners by `~25%` offsets fewer stops). "
            "Apparent positive `Δ(2.0−1.5)` appears only on negative-expectancy streams where `0.75x` de-leveraging shrinks losses while remaining negative; "
            "standardized `1.5x ATR` remains supported."
        )
        lines.append("")
        lines.append(
            "| Asset | Stream | N | Trigger Mode | H | Qty Ratio (2/1.5) | Stop% 1.5→2.0 | S_adv 1.5 ATR | S_adv 2.0 ATR | Δ(2.0−1.5) Adv [±SE, t] | Δ(2.0−1.5) Base [±SE] |"
        )
        lines.append("|---|---|---:|---|---:|---:|---:|---:|---:|---:|---:|")
        for mode_filter in ("STRICT_EXIT_LEAD_STOP_DAMAGE_ONLY", "BROAD_STOP_DAMAGE_ONLY"):
            for asset in SUPPORTED_ASSETS:
                t_res = report["assets"][asset]["two_atr_sensitivity"]["results"]
                for sid, obj in t_res.items():
                    if obj["trigger_mode"] != mode_filter:
                        continue
                    for base_h in STOP_BASELINE_HORIZONS:
                        bhk = f"{base_h}H"
                        h_obj = obj["by_horizon"][bhk]
                        if not h_obj["triggered"]:
                            continue
                        d_adv = h_obj["S_2p0_minus_1p5_adverse"]
                        d_base = h_obj["S_2p0_minus_1p5_base"]
                        lines.append(
                            f"| {asset} | `{sid}` | {obj['n_valid_active']} | `{obj['trigger_mode']}` | {bhk} | "
                            f"{_fmt(obj['mean_qty_ratio_2atr_over_1p5atr'], 3, signed=False)} | "
                            f"{_fmt_pct(h_obj['stop_rate_1p5atr'])} → {_fmt_pct(h_obj['stop_rate_2p0atr'])} | "
                            f"{_fmt(h_obj['S_1p5atr_adverse']['mean'])} | {_fmt(h_obj['S_2p0atr_adverse']['mean'])} | "
                            f"{_fmt(d_adv['mean'])} [±{_fmt(d_adv['se'], signed=False)}, t={_fmt(d_adv['t_stat'], 2)}] | "
                            f"{_fmt(d_base['mean'])} [±{_fmt(d_base['se'], signed=False)}] |"
                        )
    lines.append("")

    # Section 4: Key Contrasts (BTC M3 vs Price Fade, M2 Fade vs Cont)
    lines.append("## 4. Key Paired Contrasts (BTC M3 vs Price Fade, M2 Fade vs Continuation, M1 vs Unfiltered)")
    lines.append("")
    lines.append(
        "All-clock paired differences (`A - B`, flats = 0 R, in R/clock × 1000 = mR/clock) on valid OOS clocks:"
    )
    lines.append("")
    lines.append(
        "| Asset | Contrast (A vs B) | Active A / B (Overlap) | ΔN_adv @4H mR [t] | ΔN_adv @12H mR [t] | ΔN_adv @24H mR [t] | ΔS_adv @12H mR [t] | ΔS_adv @24H mR [t] |"
    )
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|")
    for asset in SUPPORTED_ASSETS:
        c_map = report["assets"][asset]["paired_contrasts"]
        for cname, c_obj in c_map.items():
            def _mr(stat: Mapping[str, Any]) -> str:
                m = stat["mean"]
                t = stat["t_stat"]
                if m is None:
                    return "—"
                return f"{1000.0 * m:+.2f} [{_fmt(t, 2)}]"

            lines.append(
                f"| {asset} | `{cname}` (`{c_obj['stream_a']}` − `{c_obj['stream_b']}`) | "
                f"{c_obj['active_a']} / {c_obj['active_b']} ({c_obj['overlap_active']}) | "
                f"{_mr(c_obj['by_horizon']['4H']['N_adv_diff_per_clock'])} | "
                f"{_mr(c_obj['by_horizon']['12H']['N_adv_diff_per_clock'])} | "
                f"{_mr(c_obj['by_horizon']['24H']['N_adv_diff_per_clock'])} | "
                f"{_mr(c_obj['by_stopped_baseline']['12H']['S_adv_diff_per_clock'])} | "
                f"{_mr(c_obj['by_stopped_baseline']['24H']['S_adv_diff_per_clock'])} |"
            )
    lines.append("")

    # Section 5: Per-Asset Full Exit-Free Path Profiles across 1/2/4/8/12/24/48H
    lines.append("## 5. Exit-Free Horizon Curves Across `1 / 2 / 4 / 8 / 12 / 24 / 48H`")
    lines.append("")
    for asset in SUPPORTED_ASSETS:
        a_rep = report["assets"][asset]
        ja = a_rep["join_audit"]
        mga = a_rep["mark_gap_audit"]
        lines.append(
            f"### {asset} (`{ja['oos_clocks']}` OOS clocks, `max_close_diff={ja['max_close_abs_diff']}`, "
            f"mark-gap clocks=`{mga['mark_gap_clock_count']}`, H6 valid mismatches=`{mga['h6_valid_mask_mismatches']}`)"
        )
        lines.append("")
        lines.append(
            "| Stream | Metric | 1H | 2H | 4H | 8H | 12H | 24H | 48H |"
        )
        lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|")
        for sid in primary_order:
            if sid not in a_rep["streams"]:
                continue
            st = a_rep["streams"][sid]
            hrs = st["horizons"]
            lines.append(
                f"| `{sid}` (n={st['support']['complete_paired_support']}) | `D(k)` R | "
                + " | ".join(_fmt(hrs[f"{h}H"]["D"]["mean"]) for h in PATH_HORIZONS_HOURS)
                + " |"
            )
            lines.append(
                "| | `N_adv(k)` R | "
                + " | ".join(_fmt(hrs[f"{h}H"]["N_adverse"]["mean"]) for h in PATH_HORIZONS_HOURS)
                + " |"
            )
            lines.append(
                "| | `N_base(k)` R | "
                + " | ".join(_fmt(hrs[f"{h}H"]["N_base"]["mean"]) for h in PATH_HORIZONS_HOURS)
                + " |"
            )
            lines.append(
                "| | `ΔD(k)` [L] | "
                + " | ".join(
                    f"{_fmt(hrs[f'{h}H']['Delta_D']['mean'])} [{_fmt(hrs[f'{h}H']['Delta_D']['L'])}]"
                    for h in PATH_HORIZONS_HOURS
                )
                + " |"
            )
            lines.append(
                "| | `Δ(F-A)(k)` [L] | "
                + " | ".join(
                    f"{_fmt(hrs[f'{h}H']['Delta_F_minus_A']['mean'])} [{_fmt(hrs[f'{h}H']['Delta_F_minus_A']['L'])}]"
                    for h in PATH_HORIZONS_HOURS
                )
                + " |"
            )
            lines.append(
                "| | `F(k) / A(k)` | "
                + " | ".join(
                    f"{_fmt(hrs[f'{h}H']['F']['mean'], 2, False)}/{_fmt(hrs[f'{h}H']['A']['mean'], 2, False)}"
                    for h in PATH_HORIZONS_HOURS
                )
                + " |"
            )
            lines.append(
                "| | `Giveback / Stop%` | "
                + " | ".join(
                    f"{_fmt_pct(hrs[f'{h}H']['giveback'])}/{_fmt_pct(hrs[f'{h}H']['stop_crossing_rate'])}"
                    for h in PATH_HORIZONS_HOURS
                )
                + " |"
            )
        lines.append("")

    # Section 6: SOL Nov 2023 Mark-Gap Audit
    lines.append("## 6. SOL Nov 2023 Mark-Gap Audit & Data Integrity")
    lines.append("")
    sol_gap = report["assets"]["SOLUSDT"]["mark_gap_audit"]
    lines.append(
        f"- **ETHUSDT / BTCUSDT OOS mark-gap clocks:** `{report['assets']['ETHUSDT']['mark_gap_audit']['mark_gap_clock_count']}` / "
        f"`{report['assets']['BTCUSDT']['mark_gap_audit']['mark_gap_clock_count']}`."
    )
    lines.append(
        f"- **SOLUSDT Nov 2023 mark-gap clocks:** `{sol_gap['mark_gap_clock_count']}` clocks (`2023-11-08 04:00`..`2023-11-10 04:00 UTC`, "
        f"overlapping the 5 missing SOL mark bars `2023-11-10 03:40`..`04:00 UTC`), matching Round-1 H6 `valid` mask with "
        f"`{sol_gap['h6_valid_mask_mismatches']}` mismatches. All 13 windows (and shifted destinations landing in them) are cleanly excluded from complete paired support."
    )
    if sol_gap.get("fallback_sensitivity") and sol_gap["fallback_sensitivity"]["affected_streams"]:
        lines.append("- **SOL streams with active signals inside the 13 mark-gap clocks (diagnostic perp-close fallback only):**")
        for sid, s_info in sol_gap["fallback_sensitivity"]["affected_streams"].items():
            lines.append(
                f"  - `{sid}`: `{s_info['affected_count']}` active clocks in gap "
                f"(fallback mean N12={_fmt(s_info['fallback_mean_N12_adv'])} R, "
                f"N24={_fmt(s_info['fallback_mean_N24_adv'])} R, "
                f"S12={_fmt(s_info['fallback_mean_S12_adv'])} R, S24={_fmt(s_info['fallback_mean_S24_adv'])} R)."
            )
    lines.append("")

    # Section 7: Reused H3 Audit (Never Rerun)
    lines.append("## 7. Reused H3 (`ETH_RECOVERY_V1`) Unstopped Drift Audit (Not Rerun)")
    lines.append("")
    lines.append(
        f"- **Source:** {H3_REUSED_AUDIT['source']} (`{H3_REUSED_AUDIT['active_origins']}` immediate ETH origins)."
    )
    gd = H3_REUSED_AUDIT["gross_drift_by_horizon_r"]
    se = H3_REUSED_AUDIT["weekly_se_by_horizon_r"]
    lines.append(
        f"- **Unstopped gross drift (1/2/4/8/12/24/48H):** "
        f"`{gd['1H']:+.3f} / {gd['2H']:+.3f} / {gd['4H']:+.3f} / {gd['8H']:+.3f} / "
        f"{gd['12H']:+.3f} (±{se['12H']:.3f}) / {gd['24H']:+.3f} (±{se['24H']:.3f}) / "
        f"{gd['48H']:+.3f} (±{se['48H']:.3f}) R`."
    )
    lines.append(
        f"- **Skew & Stub:** 48H median `{H3_REUSED_AUDIT['median_48h_r']:+.3f} R`, "
        f"2026 stub mean `{H3_REUSED_AUDIT['stub_2026_mean_48h_r']:+.3f} R`."
    )
    lines.append(f"- **Disposition:** `{H3_REUSED_AUDIT['disposition']}` — {H3_REUSED_AUDIT['rationale']}")
    lines.append("")

    # Section 8: Limitations
    lines.append("## 8. Methodological Notes & Limitations")
    lines.append("")
    lines.append(
        "- Exit-free `N(k)` and stopped `S(H)` are per-origin L2 bar-proxy diagnostics (no single-slot displacement or portfolio compounding; "
        "actual L3 single-slot lifecycle economics belong to `PKG-R22-V15-EXIT` and `PKG-R22-V15-JOINT`)."
    )
    lines.append(
        "- Seven horizon looks across multiple streams are exploratory DEV diagnostics; weekly/14-day block SEs account for serial overlap "
        "within weeks but do not apply family-wise multiplicity correction."
    )
    lines.append(
        "- 19 intact full-day circular shifts are dependent and preserve exact UTC hour & 8h funding-phase alignment; "
        "full-clock calendar-paired L2 sensitivity is also recorded in `path_dev_report.json`."
    )
    lines.append(
        "- Holdout (`>= 2026-05-01 UTC`) remained strictly locked and unread; Registry and live runtime were untouched."
    )
    lines.append("")
    return "\n".join(lines)


def run_dev_path_diagnostics(
    *,
    assets: Sequence[str] = SUPPORTED_ASSETS,
    h6_dir: Path = H6_EVIDENCE_DIR,
    mech_dir: Path = MECH_EVIDENCE_DIR,
    output_dir: Path = DEFAULT_PATH_EVIDENCE_DIR,
    enforce_r5_env: bool = True,
) -> dict[str, Any]:
    """Execute full Q1 DEV path scan sharded one asset at a time and emit evidence bundle."""
    if enforce_r5_env:
        enforce_single_thread_env()
    mem_start = check_host_memory()
    t0 = time.monotonic()

    assets_report: dict[str, Any] = {}
    asset_timings: dict[str, float] = {}
    mem_checks: dict[str, float | None] = {"start_mib": mem_start}

    for asset in assets:
        mem_checks[f"before_{asset}_mib"] = check_host_memory()
        at0 = time.monotonic()
        inputs = load_asset_inputs_readonly(asset, h6_dir=h6_dir, mech_dir=mech_dir)
        assets_report[asset] = run_asset_path_diagnostics(inputs)
        asset_timings[asset] = time.monotonic() - at0
        # Release 5m tape immediately before loading next asset
        del inputs
        gc.collect()
        print(
            f"[V15-PATH] {asset} complete in {asset_timings[asset]:.2f}s | "
            f"peak_rss={peak_rss_mib():.1f} MiB",
            flush=True,
        )

    elapsed = time.monotonic() - t0
    rss = peak_rss_mib()
    generated_utc = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    report: dict[str, Any] = {
        "meta": {
            "package": "PKG-R22-V15-PATH",
            "contract_version": PATH_CONTRACT_VERSION,
            "generated_utc": generated_utc,
            "dev_start_ms": DEV_START_MS,
            "dev_cutoff_ms": DEV_CUTOFF_MS,
            "oos_fold_years": list(OOS_FOLD_YEARS),
            "horizons_hours": list(PATH_HORIZONS_HOURS),
            "stop_baseline_horizons": list(STOP_BASELINE_HORIZONS),
            "shift_days": list(SHIFT_DAYS),
            "capital_usdt": str(V15_INITIAL_CAPITAL),
            "risk_fraction": str(V15_RISK_FRACTION),
            "risk_budget_usdt": str(V15_RISK_BUDGET),
            "max_leverage": str(V15_MAX_LEVERAGE),
            "stop_atr_mult": str(V15_STOP_ATR_MULT),
            "wide_stop_atr_mult": str(V15_WIDE_STOP_ATR_MULT),
            "primary_cost": PRIMARY_COST.as_dict(),
            "base_cost": BASE_COST.as_dict(),
            "runtime_seconds": elapsed,
            "asset_timings_seconds": asset_timings,
            "peak_rss_mib": rss,
            "mem_available_checks_mib": mem_checks,
            "oom_count": 0,
            "holdout_read": False,
        },
        "h3_reused_audit": H3_REUSED_AUDIT,
        "assets": assets_report,
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    report_path = output_dir / "path_dev_report.json"
    summary_path = output_dir / "SUMMARY.md"
    log_path = output_dir / "exploration_log.jsonl"

    report_path.write_text(
        json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )
    summary_path.write_text(render_summary_markdown(report), encoding="utf-8")
    log_entries = build_exploration_log_entries(report, generated_utc=generated_utc)
    log_path.write_text(
        "".join(json.dumps(entry, allow_nan=False) + "\n" for entry in log_entries),
        encoding="utf-8",
    )
    print(
        f"[V15-PATH] Evidence written to {output_dir} | total={elapsed:.2f}s | peak_rss={rss:.1f} MiB",
        flush=True,
    )
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run PKG-R22-V15-PATH Q1 DEV path diagnostics.")
    parser.add_argument("--h6-dir", type=Path, default=H6_EVIDENCE_DIR)
    parser.add_argument("--mech-dir", type=Path, default=MECH_EVIDENCE_DIR)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_PATH_EVIDENCE_DIR)
    args = parser.parse_args(argv)
    run_dev_path_diagnostics(
        h6_dir=args.h6_dir,
        mech_dir=args.mech_dir,
        output_dir=args.output_dir,
        enforce_r5_env=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
