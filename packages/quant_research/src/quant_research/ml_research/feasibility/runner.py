"""Bounded streaming runner for ML-02A outcome-blind feasibility scan over DATA04 R2 v2 store."""

from __future__ import annotations

import gc
import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd

from ..._common import ResearchError, digest, jsonable, local_path
from ...ml_data.feature_store.reader import FeatureStoreReader
from ...ml_data.feature_store.runtime import (
    R5ResourcePolicy,
    check_r5_resource_admission,
    sample_resource_snapshot,
    stream_file_sha256,
)
from .contracts import (
    CANONICAL_FOLDS,
    CV_START_MS,
    EXPECTED_REGISTRY_HASH,
    EXPECTED_SOURCE_MANIFEST_SHA256,
    EXPECTED_STORE_CONTENT_HASH,
    EXPECTED_STORE_MANIFEST_SHA256,
    HOLDOUT_CUTOFF_MS,
    PRIMARY_SYMBOLS,
    WARMUP_START_MS,
    CandidateRuleSpec,
    FeasibilityThresholds,
    FeatureAblationSpec,
    FoldSpec,
    StoreSealVerification,
    ms_to_iso_utc,
    theoretical_max_48h_blocks,
    verify_store_and_consumed_partitions,
)
from .metrics import (
    compute_block_and_effective_stats,
    compute_missingness_and_admission,
    evaluate_feasibility_verdict,
)
from .scanner import assign_fold_eligibility, generate_symbol_candidates


@dataclass(frozen=True, slots=True)
class BlindFeasibilityRunResult:
    """Complete deterministic output of an outcome-blind ML-02A feasibility scan."""

    events_df: pd.DataFrame
    manifest_summary: dict[str, Any]
    count_tables: dict[str, Any]
    coverage_and_admission: dict[str, Any]
    capacity_and_verdict: dict[str, Any]
    seal_verification: StoreSealVerification
    resource_telemetry: dict[str, Any]
    candidate_manifest_hash: str


def _compute_candidate_manifest_hash(events_df: pd.DataFrame) -> str:
    """Deterministic content hash over immutable feature-only candidate IDs, clocks, and eligibility."""
    if events_df.empty:
        return digest(jsonable({"event_count": 0, "events": []}))
    cols = [
        "event_id",
        "event_hash",
        "symbol",
        "side",
        "open_ms",
        "close_ms",
        "decision_ms",
        "actionable_ms",
        "next_eligible_5m_open_ms",
        "label_horizon_end_ms",
        "global_block_id",
        "global_eligible",
        "val_fold_assigned",
    ]
    present = [c for c in cols if c in events_df.columns]
    ordered = events_df.sort_values(["decision_ms", "symbol", "side"], kind="mergesort")
    records = [
        {c: (None if pd.isna(row[c]) else row[c]) for c in present}
        for row in ordered[present].to_dict(orient="records")
    ]
    return digest(jsonable({"event_count": len(records), "events": records}))


def run_blind_feasibility_scan(
    store_root: Path | str,
    *,
    symbols: Sequence[str] = PRIMARY_SYMBOLS,
    venue: str = "binance",
    market_type: str = "perp",
    rule: CandidateRuleSpec | None = None,
    feature_spec: FeatureAblationSpec | None = None,
    folds: Sequence[FoldSpec] = CANONICAL_FOLDS,
    thresholds: FeasibilityThresholds | None = None,
    expected_manifest_sha256: str | None = EXPECTED_STORE_MANIFEST_SHA256,
    expected_content_hash: str | None = EXPECTED_STORE_CONTENT_HASH,
    expected_registry_hash: str | None = EXPECTED_REGISTRY_HASH,
    expected_source_manifest_sha256: str | None = EXPECTED_SOURCE_MANIFEST_SHA256,
    verify_partition_sha256: bool = True,
    enforce_r5_admission: bool = True,
) -> BlindFeasibilityRunResult:
    """Execute bounded streaming outcome-blind feasibility scan over the v2 feature store.

    Reads ONLY projected causal feature/clock columns from 1h/4h/1d partitions via
    FeatureStoreReader(enforce_research_boundary=True). Never reads 5m/15m execution
    prices, raw OHLCV files, holdout partitions, or forward returns.
    """
    r = rule or CandidateRuleSpec()
    fspec = feature_spec or FeatureAblationSpec()
    thr = thresholds or FeasibilityThresholds()
    norm_symbols = tuple(s.upper() for s in symbols)

    # Resource admission check (R5 Light bounded streaming).
    start_snap = (
        check_r5_resource_admission(R5ResourcePolicy())
        if enforce_r5_admission
        else sample_resource_snapshot()
    )

    seal = verify_store_and_consumed_partitions(
        store_root,
        symbols=norm_symbols,
        frames=("1h", "4h", "1d"),
        venue=venue,
        market_type=market_type,
        expected_manifest_sha256=expected_manifest_sha256,
        expected_content_hash=expected_content_hash,
        expected_registry_hash=expected_registry_hash,
        expected_source_manifest_sha256=expected_source_manifest_sha256,
        verify_consumed_partition_sha256=verify_partition_sha256,
    )

    reader = FeatureStoreReader(store_root, enforce_research_boundary=True)

    proj_1h = list(fspec.projected_1h_columns)
    proj_4h = list(dict.fromkeys(["close_ms", "available_ms", *fspec.a4_regime_4h_asof_raw]))
    proj_1d = list(
        dict.fromkeys(
            ["close_ms", "available_ms", "realized_vol_24h_equiv", *fspec.a4_regime_1d_asof_raw]
        )
    )

    symbol_events_list: list[pd.DataFrame] = []
    calendar_1h_slices: list[pd.DataFrame] = []
    daily_1d_audit_slices: list[pd.DataFrame] = []
    funnel_by_symbol: dict[str, Any] = {}
    clock_audit_by_symbol: dict[str, Any] = {}
    total_cv_1h_bars_by_symbol: dict[str, int] = {}

    for sym in norm_symbols:
        df_1h = reader.read(
            symbol=sym,
            frame="1h",
            venue=venue,
            market_type=market_type,
            start_ms=WARMUP_START_MS,
            end_ms=HOLDOUT_CUTOFF_MS,
            columns=proj_1h,
        )
        df_4h = reader.read(
            symbol=sym,
            frame="4h",
            venue=venue,
            market_type=market_type,
            start_ms=WARMUP_START_MS,
            end_ms=HOLDOUT_CUTOFF_MS,
            columns=proj_4h,
        )
        df_1d = reader.read(
            symbol=sym,
            frame="1d",
            venue=venue,
            market_type=market_type,
            start_ms=WARMUP_START_MS,
            end_ms=HOLDOUT_CUTOFF_MS,
            columns=proj_1d,
        )

        scan_res = generate_symbol_candidates(
            df_1h,
            symbol=sym,
            rule=r,
            feature_spec=fspec,
            ctx_4h=df_4h,
            ctx_1d=df_1d,
            cv_start_ms=CV_START_MS,
            holdout_cutoff_ms=HOLDOUT_CUTOFF_MS,
        )
        funnel_by_symbol[sym] = scan_res.funnel
        clock_audit_by_symbol[sym] = scan_res.clock_audit
        total_cv_1h_bars_by_symbol[sym] = int(scan_res.funnel.get("total_cv_1h_bars", 0))
        if not scan_res.events.empty:
            symbol_events_list.append(scan_res.events)

        # Retain minimal projected columns for calendar-bar missingness audit (1h + 1d structural check).
        cal_cols = [c for c in ("symbol", "available_ms", *fspec.all_1h_feature_columns) if c in df_1h.columns]
        calendar_1h_slices.append(df_1h.loc[:, cal_cols])
        if not df_1d.empty and "realized_vol_24h_equiv" in df_1d.columns:
            daily_1d_audit_slices.append(df_1d.loc[:, ["available_ms", "realized_vol_24h_equiv"]])

        del df_1h, df_4h, df_1d
        gc.collect()

    all_events_raw = (
        pd.concat(symbol_events_list, ignore_index=True)
        .sort_values(["decision_ms", "symbol", "side"], kind="mergesort")
        .reset_index(drop=True)
        if symbol_events_list
        else pd.DataFrame()
    )
    all_events, fold_audit = assign_fold_eligibility(all_events_raw, folds=folds)

    calendar_1h_df = (
        pd.concat(calendar_1h_slices, ignore_index=True)
        if calendar_1h_slices
        else pd.DataFrame()
    )
    daily_1d_df = (
        pd.concat(daily_1d_audit_slices, ignore_index=True)
        if daily_1d_audit_slices
        else pd.DataFrame()
    )

    eligible_all = (
        all_events.loc[all_events["global_eligible"]].copy()
        if (not all_events.empty and "global_eligible" in all_events.columns)
        else pd.DataFrame()
    )

    # Aggregate, per-symbol, per-side, and per-fold block/effective-size tables.
    total_cv_1h_bars = sum(total_cv_1h_bars_by_symbol.values())
    full_cv_max_blocks = theoretical_max_48h_blocks(CV_START_MS, HOLDOUT_CUTOFF_MS - r.max_hold_ms)
    agg_full_cv = compute_block_and_effective_stats(
        eligible_all,
        theoretical_max_blocks=full_cv_max_blocks,
        total_1h_bars=total_cv_1h_bars,
        rho_floor=thr.rho_overlap_floor,
        horizon_ms=r.max_hold_ms,
    )

    fold_train_stats: dict[str, dict[str, Any]] = {}
    fold_val_stats: dict[str, dict[str, Any]] = {}
    fold_val_by_symbol_side: dict[str, dict[str, Any]] = {}
    per_symbol_train_f1_stats: dict[str, dict[str, Any]] = {}

    for f in folds:
        t_df = (
            all_events.loc[all_events[f"train_{f.fold}"]]
            if (not all_events.empty and f"train_{f.fold}" in all_events.columns)
            else pd.DataFrame()
        )
        v_df = (
            all_events.loc[all_events[f"val_{f.fold}"]]
            if (not all_events.empty and f"val_{f.fold}" in all_events.columns)
            else pd.DataFrame()
        )
        fold_train_stats[f.fold] = compute_block_and_effective_stats(
            t_df,
            theoretical_max_blocks=f.train_theoretical_max_48h_blocks,
            rho_floor=thr.rho_overlap_floor,
            horizon_ms=r.max_hold_ms,
        )
        fold_val_stats[f.fold] = compute_block_and_effective_stats(
            v_df,
            theoretical_max_blocks=f.val_theoretical_max_48h_blocks,
            rho_floor=thr.rho_overlap_floor,
            horizon_ms=r.max_hold_ms,
        )
        if f.fold == "F1":
            for sym in norm_symbols:
                s_t = t_df.loc[t_df["symbol"] == sym] if not t_df.empty else pd.DataFrame()
                per_symbol_train_f1_stats[sym] = compute_block_and_effective_stats(
                    s_t,
                    theoretical_max_blocks=f.train_theoretical_max_48h_blocks,
                    rho_floor=thr.rho_overlap_floor,
                    horizon_ms=r.max_hold_ms,
                )

        # Per-symbol and per-side counts within each validation fold.
        sym_side_map: dict[str, Any] = {}
        for sym in norm_symbols:
            s_v = v_df.loc[v_df["symbol"] == sym] if not v_df.empty else pd.DataFrame()
            sym_side_map[sym] = {
                "total": len(s_v),
                "LONG": int((s_v["side"] == "LONG").sum()) if not s_v.empty else 0,
                "SHORT": int((s_v["side"] == "SHORT").sum()) if not s_v.empty else 0,
                "active_blocks": int(s_v["global_block_id"].nunique()) if not s_v.empty else 0,
            }
        fold_val_by_symbol_side[f.fold] = sym_side_map

    # Cross-fold union of validation events (strictly deduplicated by global_block_id — NO double counting!).
    val_union_df = (
        all_events.loc[all_events["val_fold_assigned"].notna()].copy()
        if (not all_events.empty and "val_fold_assigned" in all_events.columns)
        else pd.DataFrame()
    )
    agg_val_start = folds[0].val_start_ms
    agg_val_end = folds[-1].val_end_ms
    agg_val_max_blocks = theoretical_max_48h_blocks(agg_val_start, agg_val_end - r.max_hold_ms)
    agg_val_stats = compute_block_and_effective_stats(
        val_union_df,
        theoretical_max_blocks=agg_val_max_blocks,
        rho_floor=thr.rho_overlap_floor,
        horizon_ms=r.max_hold_ms,
    )
    sum_per_fold_val_blocks = sum(int(st["k_active_blocks"]) for st in fold_val_stats.values())
    straddling_blocks_dedup = sum_per_fold_val_blocks - int(agg_val_stats["k_active_blocks"])

    per_symbol_full_cv: dict[str, dict[str, Any]] = {}
    per_symbol_val_stats: dict[str, dict[str, Any]] = {}
    for sym in norm_symbols:
        s_all = eligible_all.loc[eligible_all["symbol"] == sym] if not eligible_all.empty else pd.DataFrame()
        s_val = val_union_df.loc[val_union_df["symbol"] == sym] if not val_union_df.empty else pd.DataFrame()
        per_symbol_full_cv[sym] = compute_block_and_effective_stats(
            s_all,
            theoretical_max_blocks=full_cv_max_blocks,
            total_1h_bars=total_cv_1h_bars_by_symbol[sym],
            rho_floor=thr.rho_overlap_floor,
            horizon_ms=r.max_hold_ms,
        )
        per_symbol_val_stats[sym] = compute_block_and_effective_stats(
            s_val,
            theoretical_max_blocks=agg_val_max_blocks,
            rho_floor=thr.rho_overlap_floor,
            horizon_ms=r.max_hold_ms,
        )

    per_side_full_cv: dict[str, dict[str, Any]] = {}
    per_side_val_stats: dict[str, dict[str, Any]] = {}
    for side in ("LONG", "SHORT"):
        sd_all = eligible_all.loc[eligible_all["side"] == side] if not eligible_all.empty else pd.DataFrame()
        sd_val = val_union_df.loc[val_union_df["side"] == side] if not val_union_df.empty else pd.DataFrame()
        per_side_full_cv[side] = compute_block_and_effective_stats(
            sd_all,
            theoretical_max_blocks=full_cv_max_blocks,
            rho_floor=thr.rho_overlap_floor,
            horizon_ms=r.max_hold_ms,
        )
        per_side_val_stats[side] = compute_block_and_effective_stats(
            sd_val,
            theoretical_max_blocks=agg_val_max_blocks,
            rho_floor=thr.rho_overlap_floor,
            horizon_ms=r.max_hold_ms,
        )

    # Missingness and training-only feature admission.
    coverage_report = compute_missingness_and_admission(
        all_events,
        calendar_1h_df,
        daily_1d_audit_df=daily_1d_df,
        folds=folds,
        spec=fspec,
        thresholds=thr,
    )

    total_clock_violations = sum(
        int(ca.get("holdout_violations", 0))
        + int(ca.get("entry_before_actionable_violations", 0))
        + int((ca.get("ctx_4h") or {}).get("clock_violations", 0))
        + int((ca.get("ctx_1d") or {}).get("clock_violations", 0))
        for ca in clock_audit_by_symbol.values()
    )
    clock_audit_summary = {
        "total_clock_or_holdout_violations": total_clock_violations,
        "by_symbol": clock_audit_by_symbol,
    }

    capacity_verdict = evaluate_feasibility_verdict(
        seal_verification=seal,
        clock_audit_summary=clock_audit_summary,
        missingness_report=coverage_report,
        fold_train_stats=fold_train_stats,
        fold_val_stats=fold_val_stats,
        agg_val_stats=agg_val_stats,
        per_symbol_val_stats=per_symbol_val_stats,
        per_symbol_train_f1_stats=per_symbol_train_f1_stats,
        thresholds=thr,
    )

    end_snap = sample_resource_snapshot()
    cand_hash = _compute_candidate_manifest_hash(all_events)

    # Strip large raw block_id arrays from serialized stats dicts for readable evidence JSON.
    def _compact(st: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in st.items() if k != "unique_block_ids"}

    count_tables = {
        "rule_spec": r.as_dict(),
        "rule_hash": r.rule_hash,
        "anti_row_inflation_note": (
            f"Store contains {seal.total_store_rows:,} total feature rows across 5 symbols x 5 frames; "
            f"core 1h CV window contains {total_cv_1h_bars:,} bars; "
            f"eligible candidates = {agg_full_cv['n_raw']:,} raw events / "
            f"{agg_full_cv['n_eff_blocks']} effective 48h blocks."
        ),
        "funnel_by_symbol": funnel_by_symbol,
        "fold_boundary_audit": fold_audit,
        "cross_fold_val_deduplication": {
            "sum_per_fold_val_active_blocks": sum_per_fold_val_blocks,
            "union_unique_val_active_blocks": int(agg_val_stats["k_active_blocks"]),
            "straddling_blocks_deduplicated": int(straddling_blocks_dedup),
        },
        "aggregate_full_cv": _compact(agg_full_cv),
        "aggregate_val_union": _compact(agg_val_stats),
        "train_folds": {fk: _compact(st) for fk, st in fold_train_stats.items()},
        "val_folds": {fk: _compact(st) for fk, st in fold_val_stats.items()},
        "val_folds_by_symbol_side": fold_val_by_symbol_side,
        "per_symbol_full_cv": {sym: _compact(st) for sym, st in per_symbol_full_cv.items()},
        "per_symbol_val_union": {sym: _compact(st) for sym, st in per_symbol_val_stats.items()},
        "per_symbol_train_f1": {sym: _compact(st) for sym, st in per_symbol_train_f1_stats.items()},
        "per_side_full_cv": {sd: _compact(st) for sd, st in per_side_full_cv.items()},
        "per_side_val_union": {sd: _compact(st) for sd, st in per_side_val_stats.items()},
    }

    manifest_summary = {
        "pool_id": r.pool_id,
        "rule_hash": r.rule_hash,
        "candidate_manifest_hash": cand_hash,
        "total_emitted_cv_candidates": len(all_events),
        "total_eligible_cv_candidates": len(eligible_all),
        "total_excluded_horizon_crosses_holdout": int(len(all_events) - len(eligible_all)),
        "total_val_union_eligible_candidates": len(val_union_df),
        "first_decision_utc": (
            ms_to_iso_utc(int(all_events["decision_ms"].min())) if not all_events.empty else None
        ),
        "last_decision_utc": (
            ms_to_iso_utc(int(all_events["decision_ms"].max())) if not all_events.empty else None
        ),
        "zero_outcomes_read": True,
        "zero_labels_computed": True,
        "zero_models_fit": True,
        "m_global_unchanged": 32,
        "clock_audit": clock_audit_summary,
    }

    resource_telemetry = {
        "resource_class": "R5_LIGHT_BOUNDED_STREAMING",
        "start_snapshot": start_snap.as_dict(),
        "end_snapshot": end_snap.as_dict(),
    }

    return BlindFeasibilityRunResult(
        events_df=all_events,
        manifest_summary=manifest_summary,
        count_tables=count_tables,
        coverage_and_admission=coverage_report,
        capacity_and_verdict=capacity_verdict,
        seal_verification=seal,
        resource_telemetry=resource_telemetry,
        candidate_manifest_hash=cand_hash,
    )


def write_feasibility_evidence_bundle(
    result: BlindFeasibilityRunResult,
    *,
    output_dir: Path | str,
    precount_json_path: Path | str,
) -> dict[str, str]:
    """Write feature-only candidate manifest, count/coverage/capacity reports, and frozen admission JSON."""
    out = local_path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    pre_path = local_path(precount_json_path)
    if not pre_path.is_file():
        raise ResearchError(f"Pre-count preregistration JSON not found: {pre_path}")

    precount_sha, _ = stream_file_sha256(pre_path)
    precount_payload = json.loads(pre_path.read_text(encoding="utf-8"))

    # 1. Feature-only candidate event manifest CSV (strictly zero future prices/outcomes).
    manifest_cols = [
        "event_id",
        "event_hash",
        "pool_id",
        "symbol",
        "side",
        "direction",
        "open_ms",
        "close_ms",
        "decision_ms",
        "availability_delay_ms",
        "actionable_ms",
        "next_eligible_5m_open_ms",
        "label_horizon_end_ms",
        "global_block_id",
        "global_eligible",
        "global_exclusion_reason",
        "val_fold_assigned",
        "train_F1",
        "train_F2",
        "train_F3",
        "train_F4",
        "train_F5",
        "val_F1",
        "val_F2",
        "val_F3",
        "val_F4",
        "val_F5",
        "prev_bb_width_pct_rank_60",
        "prev_vol_compression_ratio_6_60",
        "donchian_pos_20",
        "log_return_1",
        "atr_pct_14",
        "ctx_4h_available_ms",
        "ctx_4h_age_ms",
        "ctx_1d_available_ms",
        "ctx_1d_age_ms",
    ]
    present_cols = [c for c in manifest_cols if c in result.events_df.columns]
    csv_path = out / "candidate_event_manifest.csv"
    result.events_df.loc[:, present_cols].to_csv(csv_path, index=False)

    # 2. Candidate manifest & count tables JSON.
    counts_path = out / "candidate_counts_and_blocks.json"
    counts_path.write_text(
        json.dumps(
            {
                "precount_preregistration_sha256": precount_sha,
                "seal_verification": result.seal_verification.as_dict(),
                "manifest_summary": result.manifest_summary,
                "count_tables": result.count_tables,
                "resource_telemetry": result.resource_telemetry,
            },
            indent=2,
            sort_keys=False,
        )
        + "\n",
        encoding="utf-8",
    )

    # 3. Coverage, missingness, and capacity verdict JSON.
    cov_path = out / "coverage_capacity_report.json"
    cov_path.write_text(
        json.dumps(
            {
                "precount_preregistration_sha256": precount_sha,
                "seal_verification": result.seal_verification.as_dict(),
                "coverage_and_admission": result.coverage_and_admission,
                "capacity_and_verdict": result.capacity_and_verdict,
                "resource_telemetry": result.resource_telemetry,
            },
            indent=2,
            sort_keys=False,
        )
        + "\n",
        encoding="utf-8",
    )

    # 4. After-scan frozen admission preregistration JSON (references immutable pre-count pin!).
    frozen = json.loads(json.dumps(precount_payload))
    frozen["schema_version"] = "QUANT_HYBRID_ML_PREREG_V2_FROZEN_ADMISSION"
    frozen["phase"] = "AFTER_SCAN_ADMISSION_FREEZE_ZERO_OUTCOMES"
    frozen["status"] = f"FROZEN_AFTER_ML02A_{result.capacity_and_verdict['verdict']}"
    frozen["precount_seal_pin"] = {
        "precount_file": pre_path.name,
        "precount_sha256": precount_sha,
        "precount_thresholds_modified": False,
    }
    frozen["ablation_ladder"]["rungs"]["A3b_add_oi_ratios_conditional"]["frozen_admission_status"] = (
        result.capacity_and_verdict["arm_feasibility"]["A3b_oi_ratios_conditional"]["status"]
    )
    frozen["ablation_ladder"]["rungs"]["A3b_add_oi_ratios_conditional"]["admitted_features_frozen"] = (
        result.coverage_and_admission["a3b_ratio_admission_summary"]["admitted_fields"]
    )
    frozen["ablation_ladder"]["rungs"]["A3b_add_oi_ratios_conditional"]["excluded_features_frozen"] = (
        result.coverage_and_admission["a3b_ratio_admission_summary"]["excluded_fields"]
    )
    frozen["ml02a_after_scan_freeze"] = {
        "candidate_manifest_hash": result.candidate_manifest_hash,
        "verdict": result.capacity_and_verdict["verdict"],
        "selected_model_tier": result.capacity_and_verdict["selected_model_tier"],
        "primary_arm_id": result.capacity_and_verdict["primary_arm_id"],
        "admitted_missingness_flags_train_only": result.coverage_and_admission[
            "admitted_missingness_flags_train_only"
        ],
        "limiting_numbers": result.capacity_and_verdict["limiting_numbers"],
        "mde_sensitivity_at_observed_n_eff_val": result.capacity_and_verdict[
            "mde_sensitivity_at_observed_n_eff_val"
        ],
        "owner_authorization_required_before_ml02b": True,
        "m_global_unchanged": 32,
        "trial_33_assigned": False,
    }
    frozen_path = out / "pilot_preregistration_v2_frozen_admission.json"
    frozen_path.write_text(json.dumps(frozen, indent=2, sort_keys=False) + "\n", encoding="utf-8")

    return {
        "candidate_event_manifest_csv": str(csv_path),
        "candidate_counts_and_blocks_json": str(counts_path),
        "coverage_capacity_report_json": str(cov_path),
        "pilot_preregistration_v2_frozen_admission_json": str(frozen_path),
    }
