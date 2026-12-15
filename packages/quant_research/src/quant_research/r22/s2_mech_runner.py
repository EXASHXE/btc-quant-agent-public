"""Streaming runner and report/summary generator for R22 S2 mechanism screens.

Streams one asset at a time (ETHUSDT, BTCUSDT, SOLUSDT independently), persists feature and
outcome caches separately, verifies exact shared-48H vs direct lifecycle.replay parity on real
DEV origins, executes L1/L2/L3 evaluation, and writes:
  - ``mech_screens_report.json``
  - ``SUMMARY.md``
  - ``exploration_log.jsonl``
under ``/root/workspace/quant/evidence/PKG-R22-S2-MECH-SCREENS-20261216/``.
"""

from __future__ import annotations

import argparse
import gc
import json
import resource
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .._common import ResearchError
from . import s2_h12_perf as perf
from .replay_adapter import ADVERSE_PROXY_COST, BASE_PROXY_COST
from .s2_mech_contracts import (
    DATA03_INVENTORY_SHA256,
    DATA03_MANIFEST_PATH,
    DEFAULT_EVIDENCE_DIR,
    DEV_CUTOFF_MS,
    EVAL_START_MS,
    HORIZONS_HOURS,
    M1_FEATURE_NAMES,
    M2_FEATURE_NAMES,
    M2_UNSUPPORTED_MICROSTRUCTURE_FIELDS,
    M3_FEATURE_NAMES,
    MECH_CONTRACT_VERSION,
    SUPPORTED_ASSETS,
    MechExecutionConfig,
    make_mech_path,
)
from .s2_mech_eval import (
    ARM_BY_ID,
    PRIMARY_CANDIDATE_BY_MECH,
    build_disposition_matrix,
    evaluate_asset_mechanism_screens,
)
from .s2_mech_features import load_or_build_data03_features
from .s2_mech_pricing import (
    build_data03_replay_bundle,
    load_or_build_outcomes,
    prepare_tape_bar_summary,
    verify_shared_path_equivalence,
)


def _peak_rss_mib() -> float:
    # ru_maxrss is KiB on Linux
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 2)


def run_asset_screen(
    asset: str,
    *,
    evidence_dir: Path = DEFAULT_EVIDENCE_DIR,
    manifest_path: Path = DATA03_MANIFEST_PATH,
    expected_manifest_sha256: str = DATA03_INVENTORY_SHA256,
    label_workers: int = 2,
    equiv_samples: int = 20,
    force_rebuild_features: bool = False,
    force_rebuild_outcomes: bool = False,
    config: MechExecutionConfig | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run the complete streaming screen for ONE asset independently."""
    if asset not in SUPPORTED_ASSETS:
        raise ResearchError(f"Unsupported asset: {asset!r}")
    if not 1 <= label_workers <= 4:
        raise ResearchError("label_workers must be in 1..4")

    t0 = time.monotonic()
    cache_dir = evidence_dir / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cfg = config or MechExecutionConfig()

    # 1) Causal features (persisted separately from outcomes)
    t_feat0 = time.monotonic()
    rows, feat_meta, feat_hit = load_or_build_data03_features(
        asset,
        cache_dir,
        force_rebuild=force_rebuild_features,
        manifest_path=manifest_path,
        expected_manifest_sha256=expected_manifest_sha256,
    )
    t_feat = round(time.monotonic() - t_feat0, 2)

    # 2) Build shared replay tape + TapeIndex + bar summaries ONCE for this asset
    t_tape0 = time.monotonic()
    path_base = make_mech_path(asset, cost=BASE_PROXY_COST, config=cfg)
    path_adv = make_mech_path(asset, cost=ADVERSE_PROXY_COST, config=cfg)
    paths_by_cost = {"BASE_PROXY": path_base, "ADVERSE_PROXY": path_adv}

    bundle = build_data03_replay_bundle(
        path_base,
        manifest_path=manifest_path,
        expected_manifest_sha256=expected_manifest_sha256,
    )
    tape_index = perf.prepare_tape_index(bundle, terms=path_base.terms)
    bar_summary = prepare_tape_bar_summary(tape_index)
    t_tape = round(time.monotonic() - t_tape0, 2)

    # 3) Equivalence verification against direct single-plan lifecycle.replay
    t_eq0 = time.monotonic()
    equiv_checks: dict[str, Any] = {}
    for cost_name, path in paths_by_cost.items():
        eq = verify_shared_path_equivalence(bar_summary, rows, path, sample_count=equiv_samples)
        if not eq["passed"]:
            raise ResearchError(
                f"Shared-48H equivalence FAILED for {asset}/{cost_name}: {eq['mismatch_samples']}"
            )
        equiv_checks[cost_name] = eq
    t_eq = round(time.monotonic() - t_eq0, 2)

    # 4) Outcomes (shared-48H pricing, cached separately from features)
    t_out0 = time.monotonic()
    outcomes_by_cost: dict[str, Any] = {}
    outcome_hits: dict[str, bool] = {}
    for cost_name, path in paths_by_cost.items():
        outs, _ometa, hit = load_or_build_outcomes(
            bar_summary,
            rows,
            path,
            cache_dir,
            workers=label_workers,
            force_rebuild=force_rebuild_outcomes,
        )
        outcomes_by_cost[cost_name] = outs
        outcome_hits[cost_name] = hit
    t_out = round(time.monotonic() - t_out0, 2)

    # 5) L1 / L2 / L3 Evaluation (account_workers=1, strictly sequential per account)
    t_eval0 = time.monotonic()
    asset_report = evaluate_asset_mechanism_screens(
        asset,
        rows,
        outcomes_by_cost,
        paths_by_cost,
        tape_index=tape_index,
        equivalence_checks=equiv_checks,
        feature_meta=feat_meta,
    )
    t_eval = round(time.monotonic() - t_eval0, 2)

    # Add tape diagnostics
    asset_report["tape_diagnostics"] = {
        "records_count": len(bundle.records),
        "funding_events_count": len(bundle.funding_times),
        "mark_gap_windows": [list(w) for w in bundle.mark_gap_windows],
        "spot_missing_5m_bars": len(bundle.spot_missing_bar_close_ms),
        "unpriceable_funding_times": list(bundle.unpriceable_funding_times),
        "off_grid_funding_collisions": len(bundle.off_grid_funding_collision_times),
    }

    timings = {
        "asset": asset,
        "feature_cache_hit": feat_hit,
        "outcome_cache_hits": outcome_hits,
        "seconds_features": t_feat,
        "seconds_tape": t_tape,
        "seconds_equivalence": t_eq,
        "seconds_outcomes": t_out,
        "seconds_eval_l1_l2_l3": t_eval,
        "seconds_total": round(time.monotonic() - t0, 2),
        "peak_rss_mib": _peak_rss_mib(),
    }
    asset_report["runtime"] = timings

    # Release large per-asset objects cleanly before next asset
    del bar_summary, tape_index, bundle, outcomes_by_cost, rows
    gc.collect()
    return asset_report, timings


def _fmt_num(val: float | None, fmt: str = "+.2f") -> str:
    if val is None:
        return "—"
    return format(val, fmt)


def _fmt_pct(val: float | None) -> str:
    if val is None:
        return "—"
    return f"{val * 100.0:+.2f}%"


def render_summary_markdown(report: Mapping[str, Any]) -> str:
    """Render concise, scientifically precise SUMMARY.md with disposition matrix."""
    lines: list[str] = [
        "# PKG-R22-S2-MECH-SCREENS — Offline DEV Mechanism Screens Summary",
        "",
        f"- **Contract Version**: `{report['contract_version']}`",
        f"- **Generated (UTC)**: `{report['generated_at_utc']}`",
        "- **Clock & Window**: Regular 4H UTC (`00/04/08/12/16/20 UTC`), `2021-12` warm-up, DEV `2022-01`–`2026-04` (strictly `< 2026-05-01 UTC`, expanding yearly OOS splits `2023 / 2024 / 2025 / 2026-stub` for calibrated quantiles).",
        "- **Execution Contract**: Common ex-ante risk budget (`1%` of `$10,000` = `$100`), `1.5x ATR_4H(14)` volatility-scaled protective stop, `3x` max leverage, `1s` activation, `PROTECTIVE_FIRST`, `LOW_THEN_HIGH`, exact WP1 Decimal postings, `BASE_PROXY` + paired `ADVERSE_PROXY` repricing of identical BASE decisions.",
        f"- **DATA-03 Manifest**: `{report['manifest_sha256']}` (5m perp/spot/mark/premium + settlement funding only; zero OI, zero aggTrades, Holdout strictly unread).",
        f"- **Scientific Precision Guardrail**: M2 uses OHLC bar-level excursion + close rejection ONLY (post-extreme reversal). Unsupported microstructure fields (`{', '.join(M2_UNSUPPORTED_MICROSTRUCTURE_FIELDS)}`) are explicitly kept `None` / `missing=True`.",
        "",
        "## 1. Shared-48H vs Direct `lifecycle.replay` Equivalence Verification",
        "",
        "| Asset | Cost Profile | Pairs Checked | Outcomes Checked | Mismatches | Status |",
        "| --- | --- | ---: | ---: | ---: | --- |",
    ]
    for asset in report["assets_order"]:
        ar = report["assets"][asset]
        for cost_name in ("BASE_PROXY", "ADVERSE_PROXY"):
            eq = ar["equivalence_verification"][cost_name]
            status = "PASS (exact Decimal parity)" if eq["passed"] else "FAIL"
            lines.append(
                f"| {asset} | {cost_name} | {eq['checked_pairs']} | {eq['checked_outcomes']} | {eq['mismatches']} | {status} |"
            )

    lines.extend(
        [
            "",
            "## 2. Disposition Matrix (Mechanism × Asset × Horizon)",
            "",
            "| Asset | Mech | Primary Arm | Horizon | N (Sup) | Mean Net $ | Mean Net R | t vs CASH | t vs Peer | t vs ActMatch | Adv Lift $ (CASH / Peer) | Rank IC | Pos Yrs | L3 Ret (Base / Adv) | Verdict |",
            "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | ---: | ---: | --- | --- |",
        ]
    )
    for row in report["disposition_matrix"]:
        m = row["metrics"]
        adv_pair = f"{_fmt_num(m['lift_vs_cash_adverse'], '+.3f')} / {_fmt_num(m['lift_vs_peer_adverse'], '+.3f')}"
        l3_pair = f"{_fmt_pct(m['l3_base_net_return'])} / {_fmt_pct(m['l3_adverse_net_return'])}"
        lines.append(
            f"| {row['asset']} | {row['mechanism']} | `{row['primary_arm']}` | {row['horizon']} | "
            f"{m['active_supported']} | {_fmt_num(m['mean_net_usdt'])} | {_fmt_num(m['mean_net_r'], '+.4f')} | "
            f"{_fmt_num(m['t_vs_cash_base'])} | {_fmt_num(m['t_vs_peer_base'])} | "
            f"{_fmt_num(m['t_vs_activity_matched_base'])} | {adv_pair} | "
            f"{_fmt_num(m['spearman_ic'], '+.4f')} | {_fmt_pct(m['positive_year_share'])} | "
            f"{l3_pair} | **{row['verdict']}** |"
        )

    # Detailed per-asset sections
    for asset in report["assets_order"]:
        ar = report["assets"][asset]
        lines.extend(
            [
                "",
                f"## 3. {asset} — Detailed L1 / L2 / L3 Evidence",
                "",
                f"- **Clocks**: `{ar['feature_meta']['clock_rows_4h']}` 4H DEV clocks (`2022-01`..`2026-04`), funding settlements `{ar['feature_meta']['funding_settlements_read']}` (late-ms: `{ar['feature_meta']['funding_late_ms_count']}`, cadence schedule: `{ar['feature_meta']['funding_cadence_changes']}`), mark gaps: `{len(ar['tape_diagnostics']['mark_gap_windows'])}`, spot missing 5m bars: `{ar['tape_diagnostics']['spot_missing_5m_bars']}`.",
                "",
                "### L1 · Horizon Extension Attribution (`dV_{4->12}`, `dV_{12->24}`, `dV_{24->48}`, BASE_PROXY)",
                "",
                "| Arm | Window | dV 4→12 ($) [t] | dV 12→24 ($) [t] | dV 24→48 ($) [t] | Surv 4H / 12H / 24H | Profile |",
                "| --- | --- | ---: | ---: | ---: | --- | --- |",
            ]
        )
        key_arms = (
            "M1_COMP_BO_GV",
            "M1_PEER_UNCOND_BO",
            "M1_COMP_BO_Q40",
            "M2_FADE_REJ",
            "M2_CONT_REJ",
            "M2_CONT_ALL_EXC",
            "M2_FADE_REJ_Q85",
            "M3_DISLOC_FADE",
            "M3_PEER_PRICE_FADE",
            "M3_PRICE_PLUS_BASIS",
            "M3_DISLOC_CONT",
            "M3_DISLOC_FADE_Q85",
        )
        for arm_id in key_arms:
            a_l1 = ar["L1"]["by_arm"][arm_id]
            ha = a_l1["horizon_attribution"]
            d1, d2, d3 = ha["dV_4to12"], ha["dV_12to24"], ha["dV_24to48"]
            surv = (
                f"{_fmt_pct(d1['survived_at_start_rate'])} / "
                f"{_fmt_pct(d2['survived_at_start_rate'])} / "
                f"{_fmt_pct(d3['survived_at_start_rate'])}"
            )
            lines.append(
                f"| `{arm_id}` | {a_l1['window']} | "
                f"{_fmt_num(d1['mean_dv_usdt'])} [{_fmt_num(d1['t_stat_block'])}] | "
                f"{_fmt_num(d2['mean_dv_usdt'])} [{_fmt_num(d2['t_stat_block'])}] | "
                f"{_fmt_num(d3['mean_dv_usdt'])} [{_fmt_num(d3['t_stat_block'])}] | "
                f"{surv} | `{ha['horizon_profile']}` |"
            )

        # M3 UTC settlement-cycle & carry vs price breakdown
        lines.extend(
            [
                "",
                "### M3 · UTC Settlement-Cycle Sensitivity & Price vs Funding Decomposition (`M3_DISLOC_FADE`, BASE_PROXY)",
                "",
                "| Horizon | Settle Clocks (00/08/16): N / Net $ / Price $ / Fund $ | Mid-Cycle Clocks (04/12/20): N / Net $ / Price $ / Fund $ | Non-8h Cadence N |",
                "| ---: | --- | --- | ---: |",
            ]
        )
        for h in HORIZONS_HOURS:
            m3d = ar["L1"]["mechanism_diagnostics"]["M3"][f"{h}H"]
            sc = m3d["settlement_clock_00_08_16"]
            mc = m3d["mid_cycle_clock_04_12_20"]
            lines.append(
                f"| {h}H | {sc['n']} / {_fmt_num(sc['mean_net_usdt'])} / {_fmt_num(sc['mean_price_after_cost_usdt'])} / {_fmt_num(sc['mean_funding_usdt'])} | "
                f"{mc['n']} / {_fmt_num(mc['mean_net_usdt'])} / {_fmt_num(mc['mean_price_after_cost_usdt'])} / {_fmt_num(mc['mean_funding_usdt'])} | "
                f"{m3d['non_8h_cadence_active_count']} |"
            )

        # L2 highlight table (secondary / calibrated arms too)
        lines.extend(
            [
                "",
                "### L2 · Key Alternate & Expanding-OOS Variants (BASE_PROXY / ADVERSE_PROXY, 7d Block SE)",
                "",
                "| Arm | Window | Horizon | vs Primary Peer ($/clk, t) | vs CASH ($/clk, t) | vs ActMatch ($/clk, t) | Adv vs Peer ($/clk) |",
                "| --- | --- | ---: | --- | --- | --- | ---: |",
            ]
        )
        alt_arms = (
            "M1_COMP_BO_Q40",
            "M1_COMP_BO_GV_24",
            "M2_FADE_ALL_EXC",
            "M2_FADE_REJ_Q85",
            "M3_PRICE_PLUS_BASIS",
            "M3_DISLOC_CONT",
            "M3_DISLOC_FADE_Q85",
        )
        for arm_id in alt_arms:
            a_l2 = ar["L2"][arm_id]
            # Show best horizon by t_vs_peer (and 24H)
            best_h = max(
                HORIZONS_HOURS,
                key=lambda h: (
                    a_l2["by_cost"]["BASE_PROXY"][f"{h}H"]["vs_primary_peer"]["t_stat_block"]
                    if a_l2["by_cost"]["BASE_PROXY"][f"{h}H"]["vs_primary_peer"]["t_stat_block"]
                    is not None
                    else -999.0
                ),
            )
            b = a_l2["by_cost"]["BASE_PROXY"][f"{best_h}H"]
            a = a_l2["by_cost"]["ADVERSE_PROXY"][f"{best_h}H"]
            lines.append(
                f"| `{arm_id}` (vs `{a_l2['primary_peer']}`) | {a_l2['window']} | {best_h}H | "
                f"{_fmt_num(b['vs_primary_peer']['lift_usdt_per_clock'], '+.3f')} (t={_fmt_num(b['vs_primary_peer']['t_stat_block'])}) | "
                f"{_fmt_num(b['vs_cash']['lift_usdt_per_clock'], '+.3f')} (t={_fmt_num(b['vs_cash']['t_stat_block'])}) | "
                f"{_fmt_num(b['vs_activity_matched']['lift_usdt_per_clock'], '+.3f')} (t={_fmt_num(b['vs_activity_matched']['t_stat_block'])}) | "
                f"{_fmt_num(a['vs_primary_peer']['lift_usdt_per_clock'], '+.3f')} |"
            )

        # L3 Single-Slot Chronological Account table
        lines.extend(
            [
                "",
                "### L3 · Executable Single-Slot Chronological Accounts (BASE_PROXY & ADVERSE_PROXY)",
                "",
                "| Account | Window | Base Ret | Adv Ret | Max DD | Recov Days (Unrec?) | Cap Days | Inc BE bps | Intended / Filled / Displaced | Gap Exp |",
                "| --- | --- | ---: | ---: | ---: | --- | ---: | ---: | --- | ---: |",
            ]
        )
        for run_key, acc_pair in ar["L3"].items():
            ba = acc_pair["BASE_PROXY"]
            aa = acc_pair["ADVERSE_PROXY"]
            act = ba["activity"]
            rec_str = f"{ba['longest_completed_recovery_days']}d / curr {ba['current_underwater_days']}d ({'Y' if ba['unrecovered'] else 'N'})"
            act_str = f"{act['intended_signals']} / {act['filled_trades'] + act['partial_fills']} / {act['displaced_signals']}"
            lines.append(
                f"| `{run_key}` | {acc_pair['window']} | {_fmt_pct(ba['net_return'])} | "
                f"{_fmt_pct(aa['net_return'])} | {ba['max_drawdown'] * 100.0:.2f}% | "
                f"{rec_str} | {ba['capital_days']:.1f} | "
                f"{_fmt_num(ba['incremental_break_even_bps'])} | {act_str} | "
                f"{ba['mark_gap_exposed_episodes']} |"
            )

    lines.extend(
        [
            "",
            "## 4. Reusable Causal Features Exportable to H6",
            "",
            f"- **M1 Features ({len(M1_FEATURE_NAMES)})**: `{', '.join(M1_FEATURE_NAMES)}`",
            f"- **M2 Features ({len(M2_FEATURE_NAMES)})**: `{', '.join(M2_FEATURE_NAMES)}`",
            f"- **M2 Explicitly Missing Microstructure Fields ({len(M2_UNSUPPORTED_MICROSTRUCTURE_FIELDS)})**: `{', '.join(M2_UNSUPPORTED_MICROSTRUCTURE_FIELDS)}`",
            f"- **M3 Features ({len(M3_FEATURE_NAMES)})**: `{', '.join(M3_FEATURE_NAMES)}`",
            "- Plus all 17 verified causal H5-A G-T/G-V features cached identically at each 4H clock.",
            "",
        ]
    )
    return "\n".join(lines)


def assemble_combined_report(
    assets: Sequence[str],
    asset_reports: Mapping[str, Mapping[str, Any]],
    *,
    evidence_dir: Path,
    expected_manifest_sha256: str = DATA03_INVENTORY_SHA256,
    config: MechExecutionConfig | None = None,
    total_runtime_seconds: float | None = None,
) -> dict[str, Any]:
    """Assemble and write ``mech_screens_report.json`` and ``SUMMARY.md`` from per-asset reports."""
    cfg = config or MechExecutionConfig()
    all_dispositions: list[dict[str, Any]] = []
    for asset in assets:
        all_dispositions.extend(asset_reports[asset]["disposition_matrix"])
    tot_sec = (
        total_runtime_seconds
        if total_runtime_seconds is not None
        else round(
            sum(float(asset_reports[a].get("runtime", {}).get("seconds_total", 0.0)) for a in assets),
            2,
        )
    )
    peak_rss = max(
        [
            _peak_rss_mib(),
            *(float(asset_reports[a].get("runtime", {}).get("peak_rss_mib", 0.0)) for a in assets),
        ]
    )
    report = {
        "package": "PKG-R22-S2-MECH-SCREENS",
        "contract_version": MECH_CONTRACT_VERSION,
        "generated_at_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "manifest_sha256": expected_manifest_sha256,
        "eval_start_ms": EVAL_START_MS,
        "dev_cutoff_ms": DEV_CUTOFF_MS,
        "horizons_hours": list(HORIZONS_HOURS),
        "execution_config": {
            "initial_cash": str(cfg.initial_cash),
            "risk_fraction": str(cfg.risk_fraction),
            "max_leverage": str(cfg.max_leverage),
            "stop_atr_mult": str(cfg.stop_atr_mult),
            "activation_ms": cfg.activation_ms,
            "cancel_ms": cfg.cancel_ms,
            "ttl_bars": cfg.ttl_bars,
            "residual_bars": cfg.residual_bars,
            "priority": cfg.priority,
            "probes": cfg.probes,
            "cost_profiles": ["BASE_PROXY", "ADVERSE_PROXY"],
        },
        "arms_catalog": {
            arm_id: {
                "mechanism": spec.mechanism,
                "role": spec.role,
                "primary_peer": spec.primary_peer,
                "secondary_peer": spec.secondary_peer,
                "calibrated_oos_only": spec.calibrated_oos_only,
                "description": spec.description,
            }
            for arm_id, spec in ARM_BY_ID.items()
        },
        "primary_candidate_by_mechanism": dict(PRIMARY_CANDIDATE_BY_MECH),
        "assets_order": list(assets),
        "assets": {a: asset_reports[a] for a in assets},
        "disposition_matrix": all_dispositions,
        "total_runtime_seconds": tot_sec,
        "peak_rss_mib": round(peak_rss, 2),
    }
    report_path = evidence_dir / "mech_screens_report.json"
    report_path.write_text(
        json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    summary_path = evidence_dir / "SUMMARY.md"
    summary_path.write_text(render_summary_markdown(report), encoding="utf-8")
    return report


def run_all_mechanism_screens(
    assets: Sequence[str] = SUPPORTED_ASSETS,
    *,
    evidence_dir: Path = DEFAULT_EVIDENCE_DIR,
    manifest_path: Path = DATA03_MANIFEST_PATH,
    expected_manifest_sha256: str = DATA03_INVENTORY_SHA256,
    label_workers: int = 2,
    equiv_samples: int = 20,
    force_rebuild_features: bool = False,
    force_rebuild_outcomes: bool = False,
    config: MechExecutionConfig | None = None,
) -> dict[str, Any]:
    """Execute independent screens across requested assets and write all evidence artifacts."""
    evidence_dir.mkdir(parents=True, exist_ok=True)
    per_asset_dir = evidence_dir / "asset_reports"
    per_asset_dir.mkdir(parents=True, exist_ok=True)
    log_path = evidence_dir / "exploration_log.jsonl"
    cfg = config or MechExecutionConfig()

    t_all = time.monotonic()
    asset_reports: dict[str, Any] = {}

    for asset in assets:
        ar, timings = run_asset_screen(
            asset,
            evidence_dir=evidence_dir,
            manifest_path=manifest_path,
            expected_manifest_sha256=expected_manifest_sha256,
            label_workers=label_workers,
            equiv_samples=equiv_samples,
            force_rebuild_features=force_rebuild_features,
            force_rebuild_outcomes=force_rebuild_outcomes,
            config=cfg,
        )
        asset_reports[asset] = ar
        (per_asset_dir / f"{asset}.json").write_text(
            json.dumps(ar, indent=2, sort_keys=True, allow_nan=False) + "\n",
            encoding="utf-8",
        )

        verdict_counts: dict[str, int] = {}
        for drow in ar["disposition_matrix"]:
            v = drow["verdict"]
            verdict_counts[v] = verdict_counts.get(v, 0) + 1
        log_rec = {
            "ts_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "package": "PKG-R22-S2-MECH-SCREENS",
            "contract_version": MECH_CONTRACT_VERSION,
            "asset": asset,
            "timings": timings,
            "equivalence_passed": all(
                v["passed"] for v in ar["equivalence_verification"].values()
            ),
            "verdict_counts": verdict_counts,
            "l3_accounts_run": len(ar["L3"]),
        }
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(log_rec, sort_keys=True, allow_nan=False) + "\n")

    return assemble_combined_report(
        assets,
        asset_reports,
        evidence_dir=evidence_dir,
        expected_manifest_sha256=expected_manifest_sha256,
        config=cfg,
        total_runtime_seconds=round(time.monotonic() - t_all, 2),
    )


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Run R22 S2 local-information mechanism screens.")
    p.add_argument(
        "--assets",
        nargs="+",
        default=list(SUPPORTED_ASSETS),
        choices=list(SUPPORTED_ASSETS),
        help="Assets to screen independently (default: ETHUSDT BTCUSDT SOLUSDT).",
    )
    p.add_argument(
        "--evidence-dir",
        type=Path,
        default=DEFAULT_EVIDENCE_DIR,
        help="Output directory for caches, report, summary, and exploration log.",
    )
    p.add_argument(
        "--label-workers",
        type=int,
        default=2,
        help="Bounded COW worker count (1..4) for shared-48H pricing.",
    )
    p.add_argument(
        "--equiv-samples",
        type=int,
        default=20,
        help="Number of real-DEV origins per asset/cost to verify against direct lifecycle.replay.",
    )
    p.add_argument("--force-rebuild-features", action="store_true")
    p.add_argument("--force-rebuild-outcomes", action="store_true")
    p.add_argument(
        "--assemble-only",
        action="store_true",
        help="Assemble combined report and SUMMARY.md from persisted per-asset JSON reports.",
    )
    return p.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.assemble_only:
        per_asset_dir = args.evidence_dir / "asset_reports"
        loaded: dict[str, Any] = {}
        for a in args.assets:
            ar = json.loads((per_asset_dir / f"{a}.json").read_text(encoding="utf-8"))
            ar["disposition_matrix"] = build_disposition_matrix(a, ar["L1"], ar["L2"], ar["L3"])
            (per_asset_dir / f"{a}.json").write_text(
                json.dumps(ar, indent=2, sort_keys=True, allow_nan=False) + "\n",
                encoding="utf-8",
            )
            loaded[a] = ar
        report = assemble_combined_report(args.assets, loaded, evidence_dir=args.evidence_dir)
        log_path = args.evidence_dir / "exploration_log.jsonl"
        verdict_summary: dict[str, int] = {}
        for drow in report["disposition_matrix"]:
            v = drow["verdict"]
            verdict_summary[v] = verdict_summary.get(v, 0) + 1
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "ts_utc": report["generated_at_utc"],
                        "package": "PKG-R22-S2-MECH-SCREENS",
                        "contract_version": MECH_CONTRACT_VERSION,
                        "action": "assemble_combined_3asset_report",
                        "assets": list(args.assets),
                        "verdict_counts": verdict_summary,
                        "total_runtime_seconds": report["total_runtime_seconds"],
                        "peak_rss_mib": report["peak_rss_mib"],
                    },
                    sort_keys=True,
                    allow_nan=False,
                )
                + "\n"
            )
    else:
        report = run_all_mechanism_screens(
            assets=args.assets,
            evidence_dir=args.evidence_dir,
            label_workers=args.label_workers,
            equiv_samples=args.equiv_samples,
            force_rebuild_features=args.force_rebuild_features,
            force_rebuild_outcomes=args.force_rebuild_outcomes,
        )
    print(
        f"Completed PKG-R22-S2-MECH-SCREENS across {report['assets_order']} "
        f"in {report['total_runtime_seconds']}s (peak RSS {report['peak_rss_mib']} MiB)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
