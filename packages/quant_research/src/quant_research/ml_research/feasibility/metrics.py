"""Outcome-blind effective sample size, overlap, concentration, missingness, and verdict engine (M02 / M03)."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from statistics import NormalDist
from typing import Any

import numpy as np
import pandas as pd

from .contracts import (
    CANONICAL_FOLDS,
    CV_START_MS,
    HOLDOUT_CUTOFF_MS,
    MAX_HOLD_MS,
    PRIMARY_SYMBOLS,
    FeasibilityThresholds,
    FeatureAblationSpec,
    FoldSpec,
    StoreSealVerification,
)

# 1d vol_overlay_code needs 44 complete 1d bars; 2021-12 has 30 complete 1d bars -> warmup ends 2022-01-15T00:00Z.
DAILY_WARMUP_COMPLETE_MS: int = 1642204800000  # 2022-01-15T00:00:00Z


def _gini_coefficient(counts: np.ndarray) -> float:
    """Zero-safe Gini coefficient over non-negative block event counts."""
    n = len(counts)
    if n == 0:
        return 0.0
    total = float(counts.sum())
    if total <= 0.0:
        return 0.0
    sorted_vals = np.sort(counts.astype("float64"))
    idx = np.arange(1, n + 1, dtype="float64")
    return float((2.0 * np.sum(idx * sorted_vals)) / (n * total) - (n + 1.0) / n)


def _sweep_fixed_horizon_uniqueness(
    entries_ms: np.ndarray,
    ends_ms: np.ndarray,
    horizon_ms: int,
) -> dict[str, Any]:
    """Compute exact fixed-horizon concurrency and Lopez de Prado uniqueness sum via O(N log N) sweep."""
    n = len(entries_ms)
    if n == 0 or horizon_ms <= 0:
        return {
            "n_unique_24h": 0.0,
            "mean_event_uniqueness": 0.0,
            "max_concurrency_24h": 0,
            "mean_concurrency_active_time": 0.0,
            "covered_hours_union": 0.0,
        }

    # Build sweep deltas: (+1 at entry, -1 at end). Process ends before starts at identical timestamps.
    deltas: list[tuple[int, int]] = []
    for s, e in zip(entries_ms.tolist(), ends_ms.tolist(), strict=True):
        if e > s:
            deltas.append((int(s), 1))
            deltas.append((int(e), -1))
    deltas.sort(key=lambda item: (item[0], item[1]))

    active = 0
    max_active = 0
    covered_ms = 0
    weighted_active_ms = 0
    prev_t: int | None = None

    for t, d in deltas:
        if prev_t is not None and t > prev_t and active > 0:
            span = t - prev_t
            covered_ms += span
            weighted_active_ms += active * span
        active += d
        max_active = max(max_active, active)
        prev_t = t

    n_unique = float(covered_ms) / float(horizon_ms)
    mean_uniq = n_unique / float(n)
    mean_conc = float(weighted_active_ms) / float(covered_ms) if covered_ms > 0 else 0.0
    return {
        "n_unique_24h": round(n_unique, 4),
        "mean_event_uniqueness": round(mean_uniq, 6),
        "max_concurrency_24h": int(max_active),
        "mean_concurrency_active_time": round(mean_conc, 4),
        "covered_hours_union": round(float(covered_ms) / 3_600_000.0, 2),
    }


def compute_block_and_effective_stats(
    events_df: pd.DataFrame,
    *,
    theoretical_max_blocks: int,
    total_1h_bars: int | None = None,
    rho_floor: float = 0.50,
    horizon_ms: int = MAX_HOLD_MS,
) -> dict[str, Any]:
    """Compute strictly zero-count-safe effective block size, fixed-24h overlap, and concentration metrics (M03)."""
    n_raw = len(events_df)
    if n_raw == 0:
        return {
            "n_raw": 0,
            "k_active_blocks": 0,
            "theoretical_max_blocks": int(theoretical_max_blocks),
            "block_occupancy_rate": 0.0 if theoretical_max_blocks > 0 else None,
            "m_bar": 0.0,
            "within_block_pair_count": 0,
            "within_block_overlapping_pair_count": 0,
            "rho_bar_fixed_24h": 0.0,
            "mean_within_block_overlap_frac_24h": 0.0,
            "rho_floor": float(rho_floor),
            "rho_eff": float(rho_floor),
            "deff_blind": 1.0,
            "n_eff_blocks": 0.0,
            "n_unique_24h": 0.0,
            "mean_event_uniqueness": 0.0,
            "max_concurrency_24h": 0,
            "mean_concurrency_active_time": 0.0,
            "k_kish_blocks": 0.0,
            "hhi_blocks": 0.0,
            "gini_active_blocks": 0.0,
            "max_events_per_block": 0,
            "top_10pct_blocks_event_share": 0.0,
            "total_1h_bars": total_1h_bars,
            "event_rate_per_1h_bar": 0.0 if (total_1h_bars and total_1h_bars > 0) else None,
            "n_eff_per_1h_bar": 0.0 if (total_1h_bars and total_1h_bars > 0) else None,
            "unique_block_ids": [],
        }

    block_ids = events_df["global_block_id"].to_numpy(dtype="int64", copy=False)
    entries = events_df["next_eligible_5m_open_ms"].to_numpy(dtype="int64", copy=False)
    ends = events_df["label_horizon_end_ms"].to_numpy(dtype="int64", copy=False)

    unique_blocks, block_counts = np.unique(block_ids, return_counts=True)
    k_active = len(unique_blocks)
    m_bar = float(n_raw) / float(k_active)

    # Exact within-block pairwise fixed-24h overlap (purely from predeclared horizon timestamps).
    total_pairs = 0
    overlapping_pairs = 0
    overlap_frac_sum = 0.0

    # Group indices by block_id cleanly.
    order = np.argsort(block_ids, kind="mergesort")
    sorted_blocks = block_ids[order]
    sorted_entries = entries[order]
    sorted_ends = ends[order]
    split_pts = np.flatnonzero(np.diff(sorted_blocks)) + 1
    starts_idx = np.concatenate(([0], split_pts))
    ends_idx = np.concatenate((split_pts, [n_raw]))

    for s_i, e_i in zip(starts_idx.tolist(), ends_idx.tolist(), strict=True):
        cnt = e_i - s_i
        if cnt < 2:
            continue
        b_ent = sorted_entries[s_i:e_i]
        b_end = sorted_ends[s_i:e_i]
        for a in range(cnt):
            for b in range(a + 1, cnt):
                total_pairs += 1
                ov_ms = min(int(b_end[a]), int(b_end[b])) - max(int(b_ent[a]), int(b_ent[b]))
                if ov_ms > 0:
                    overlapping_pairs += 1
                    overlap_frac_sum += float(ov_ms) / float(horizon_ms)

    rho_bar = (float(overlapping_pairs) / float(total_pairs)) if total_pairs > 0 else 0.0
    mean_ov_frac = (overlap_frac_sum / float(total_pairs)) if total_pairs > 0 else 0.0
    rho_eff = max(rho_bar, float(rho_floor))
    deff = max(1.0, 1.0 + (m_bar - 1.0) * rho_eff)
    n_eff = min(float(n_raw) / deff, float(k_active))

    uniq_stats = _sweep_fixed_horizon_uniqueness(entries, ends, horizon_ms)

    # Empirical temporal concentration across active blocks.
    bc_f = block_counts.astype("float64")
    sum_sq = float(np.sum(bc_f**2))
    k_kish = (float(n_raw) ** 2) / sum_sq if sum_sq > 0.0 else 0.0
    hhi = sum_sq / (float(n_raw) ** 2)
    gini = _gini_coefficient(block_counts)
    max_per_blk = int(block_counts.max())
    top_k = max(1, math.ceil(0.10 * k_active))
    top_10_share = float(np.sort(bc_f)[-top_k:].sum()) / float(n_raw)

    return {
        "n_raw": n_raw,
        "k_active_blocks": k_active,
        "theoretical_max_blocks": int(theoretical_max_blocks),
        "block_occupancy_rate": (
            round(float(k_active) / float(theoretical_max_blocks), 6)
            if theoretical_max_blocks > 0
            else None
        ),
        "m_bar": round(m_bar, 4),
        "within_block_pair_count": int(total_pairs),
        "within_block_overlapping_pair_count": int(overlapping_pairs),
        "rho_bar_fixed_24h": round(rho_bar, 6),
        "mean_within_block_overlap_frac_24h": round(mean_ov_frac, 6),
        "rho_floor": float(rho_floor),
        "rho_eff": round(rho_eff, 6),
        "deff_blind": round(deff, 6),
        "n_eff_blocks": round(n_eff, 4),
        "n_unique_24h": uniq_stats["n_unique_24h"],
        "mean_event_uniqueness": uniq_stats["mean_event_uniqueness"],
        "max_concurrency_24h": uniq_stats["max_concurrency_24h"],
        "mean_concurrency_active_time": uniq_stats["mean_concurrency_active_time"],
        "k_kish_blocks": round(k_kish, 4),
        "hhi_blocks": round(hhi, 6),
        "gini_active_blocks": round(gini, 6),
        "max_events_per_block": max_per_blk,
        "top_10pct_blocks_event_share": round(top_10_share, 6),
        "total_1h_bars": total_1h_bars,
        "event_rate_per_1h_bar": (
            round(float(n_raw) / float(total_1h_bars), 6)
            if (total_1h_bars and total_1h_bars > 0)
            else None
        ),
        "n_eff_per_1h_bar": (
            round(float(n_eff) / float(total_1h_bars), 6)
            if (total_1h_bars and total_1h_bars > 0)
            else None
        ),
        "unique_block_ids": [int(x) for x in unique_blocks.tolist()],
    }


def compute_mde_sensitivity_table(
    n_eff_val: float,
    *,
    sd_grid: Sequence[float] = (0.8, 1.0, 1.2, 1.5),
    alphas: Sequence[float] = (0.05, 0.10),
    power: float = 0.80,
) -> list[dict[str, Any]]:
    """Compute honest analytical MDE sensitivity across assumed SDs (zero outcome estimates, M02)."""
    norm = NormalDist()
    z_power = norm.inv_cdf(power)
    rows: list[dict[str, Any]] = []
    for alpha in alphas:
        z_alpha = norm.inv_cdf(1.0 - alpha)
        z_sum = z_alpha + z_power
        for sigma in sd_grid:
            mde = (
                round((z_sum * float(sigma)) / math.sqrt(n_eff_val), 4)
                if n_eff_val > 0.0
                else None
            )
            rows.append(
                {
                    "n_eff_val": round(float(n_eff_val), 4),
                    "one_sided_alpha": float(alpha),
                    "power": float(power),
                    "assumed_sd_r": float(sigma),
                    "mde_delta_r": mde,
                }
            )
    return rows


def _non_null_rate(series: pd.Series) -> float | None:
    if len(series) == 0:
        return None
    return round(float(series.notna().mean()), 6)


def compute_missingness_and_admission(
    events_df: pd.DataFrame,
    calendar_1h_df: pd.DataFrame,
    *,
    daily_1d_audit_df: pd.DataFrame | None = None,
    folds: Sequence[FoldSpec] = CANONICAL_FOLDS,
    spec: FeatureAblationSpec | None = None,
    thresholds: FeasibilityThresholds | None = None,
) -> dict[str, Any]:
    """Audit calendar vs event-level coverage per fold/field and freeze training-only feature admission."""
    fspec = spec or FeatureAblationSpec()
    thr = thresholds or FeasibilityThresholds()

    eligible_events = (
        events_df.loc[events_df["global_eligible"]].copy()
        if (not events_df.empty and "global_eligible" in events_df.columns)
        else pd.DataFrame()
    )
    cal_cv = (
        calendar_1h_df.loc[
            (calendar_1h_df["available_ms"] >= CV_START_MS)
            & (calendar_1h_df["available_ms"] < HOLDOUT_CUTOFF_MS)
        ].copy()
        if not calendar_1h_df.empty
        else pd.DataFrame()
    )

    # Structural null audits (explicitly distinguished from genuine missingness).
    btc_events = (
        eligible_events.loc[eligible_events["symbol"] == "BTCUSDT"]
        if not eligible_events.empty
        else pd.DataFrame()
    )
    non_btc_events = (
        eligible_events.loc[eligible_events["symbol"] != "BTCUSDT"]
        if not eligible_events.empty
        else pd.DataFrame()
    )
    btc_xasset_non_null_violations = 0
    for col in fspec.a4_cross_asset_non_btc:
        if col in btc_events.columns:
            btc_xasset_non_null_violations += int(btc_events[col].notna().sum())

    daily_rv24_non_null_violations = 0
    daily_1d_rows_checked = 0
    if daily_1d_audit_df is not None and not daily_1d_audit_df.empty:
        daily_1d_rows_checked = len(daily_1d_audit_df)
        if "realized_vol_24h_equiv" in daily_1d_audit_df.columns:
            daily_rv24_non_null_violations = int(
                daily_1d_audit_df["realized_vol_24h_equiv"].notna().sum()
            )

    structural_null_audit = {
        "btc_self_benchmark_cross_asset": {
            "btc_eligible_events": len(btc_events),
            "expected_null_features": list(fspec.a4_cross_asset_non_btc),
            "unexpected_non_null_cells": int(btc_xasset_non_null_violations),
            "status": "VERIFIED_HONEST_NULL" if btc_xasset_non_null_violations == 0 else "CONTRACT_VIOLATION",
        },
        "daily_realized_vol_24h_equiv": {
            "daily_1d_rows_checked": daily_1d_rows_checked,
            "unexpected_non_null_cells": int(daily_rv24_non_null_violations),
            "excluded_from_1d_context_features": True,
            "status": "VERIFIED_HONEST_NULL" if daily_rv24_non_null_violations == 0 else "CONTRACT_VIOLATION",
        },
    }

    # Build ordered list of (rung, field, applicable_scope)
    rung_fields: list[tuple[str, str, str]] = []
    for c in fspec.a1_price_only:
        rung_fields.append(("A1", c, "ALL_CORE"))
    for c in fspec.a2_volume_liquidity:
        rung_fields.append(("A2", c, "ALL_CORE"))
    for c in fspec.a3a_core_derivatives:
        rung_fields.append(("A3a", c, "ALL_CORE"))
    for c in fspec.a3b_oi_ratios_conditional:
        rung_fields.append(("A3b", c, "ALL_CORE"))
    for c in fspec.a4_regime_1h:
        rung_fields.append(("A4_regime_1h", c, "ALL_CORE"))
    for c in fspec.a4_regime_4h_prefixed:
        rung_fields.append(("A4_regime_4h", c, "ALL_CORE"))
    for c in fspec.a4_regime_1d_prefixed:
        rung_fields.append(("A4_regime_1d", c, "ALL_CORE"))
    for c in fspec.a4_cross_asset_non_btc:
        rung_fields.append(("A4_cross_asset", c, "NON_BTC_ONLY"))

    field_reports: dict[str, dict[str, Any]] = {}
    a3b_decisions: dict[str, dict[str, Any]] = {}
    core_coverage_failures: list[str] = []

    for rung, field, scope in rung_fields:
        ev_scope = non_btc_events if scope == "NON_BTC_ONLY" else eligible_events
        cal_scope = (
            cal_cv.loc[cal_cv["symbol"] != "BTCUSDT"]
            if (scope == "NON_BTC_ONLY" and not cal_cv.empty)
            else cal_cv
        )

        # Event-level coverage per training fold (strictly training inputs only for admission!).
        train_fold_ev_cov: dict[str, float | None] = {}
        train_fold_ev_cov_post_1d_warmup: dict[str, float | None] = {}
        val_fold_ev_cov: dict[str, float | None] = {}
        train_fold_cal_cov: dict[str, float | None] = {}
        symbol_ev_cov: dict[str, float | None] = {}

        for f in folds:
            t_col = f"train_{f.fold}"
            v_col = f"val_{f.fold}"
            if not ev_scope.empty and t_col in ev_scope.columns and field in ev_scope.columns:
                t_df = ev_scope.loc[ev_scope[t_col]]
                train_fold_ev_cov[f.fold] = _non_null_rate(t_df[field])
                t_post = t_df.loc[t_df["decision_ms"] >= DAILY_WARMUP_COMPLETE_MS]
                train_fold_ev_cov_post_1d_warmup[f.fold] = _non_null_rate(t_post[field])
            else:
                train_fold_ev_cov[f.fold] = None
                train_fold_ev_cov_post_1d_warmup[f.fold] = None

            if not ev_scope.empty and v_col in ev_scope.columns and field in ev_scope.columns:
                v_df = ev_scope.loc[ev_scope[v_col]]
                val_fold_ev_cov[f.fold] = _non_null_rate(v_df[field])
            else:
                val_fold_ev_cov[f.fold] = None

            if not cal_scope.empty and field in cal_scope.columns:
                c_t = cal_scope.loc[
                    (cal_scope["available_ms"] >= f.train_start_ms)
                    & (cal_scope["available_ms"] < f.train_end_ms)
                ]
                train_fold_cal_cov[f.fold] = _non_null_rate(c_t[field])
            else:
                train_fold_cal_cov[f.fold] = None

        for sym in PRIMARY_SYMBOLS:
            if scope == "NON_BTC_ONLY" and sym == "BTCUSDT":
                symbol_ev_cov[sym] = None
                continue
            if not ev_scope.empty and field in ev_scope.columns:
                s_df = ev_scope.loc[ev_scope["symbol"] == sym]
                symbol_ev_cov[sym] = _non_null_rate(s_df[field])
            else:
                symbol_ev_cov[sym] = None

        all_ev_cov = (
            _non_null_rate(ev_scope[field])
            if (not ev_scope.empty and field in ev_scope.columns)
            else None
        )
        all_cal_cov = (
            _non_null_rate(cal_scope[field])
            if (not cal_scope.empty and field in cal_scope.columns)
            else None
        )
        valid_train_rates = [v for v in train_fold_ev_cov.values() if v is not None]
        min_train_ev_cov = min(valid_train_rates) if valid_train_rates else None
        max_train_miss = (
            round(1.0 - min_train_ev_cov, 6) if min_train_ev_cov is not None else None
        )

        # Warmup null count specifically for 1d context fields during early 2022-01.
        warmup_null_events = 0
        genuine_null_events = 0
        if not ev_scope.empty and field in ev_scope.columns:
            is_na = ev_scope[field].isna()
            if rung == "A4_regime_1d":
                warmup_null_events = int(
                    (is_na & (ev_scope["decision_ms"] < DAILY_WARMUP_COMPLETE_MS)).sum()
                )
                genuine_null_events = int(
                    (is_na & (ev_scope["decision_ms"] >= DAILY_WARMUP_COMPLETE_MS)).sum()
                )
            else:
                genuine_null_events = int(is_na.sum())

        # Admission logic (strictly from training-fold event coverage, zero validation peeking!).
        if rung in {"A1", "A2"}:
            floor = thr.min_event_coverage_a1_a2
            admitted = min_train_ev_cov is not None and min_train_ev_cov >= floor
            decision = "ADMITTED_CORE" if admitted else "FAILED_CORE_FLOOR"
            if not admitted:
                core_coverage_failures.append(
                    f"{rung}:{field}:min_train_ev_cov={min_train_ev_cov}<{floor}"
                )
        elif rung == "A3a":
            floor = thr.min_event_coverage_a3a
            admitted = min_train_ev_cov is not None and min_train_ev_cov >= floor
            decision = "ADMITTED_CORE" if admitted else "FAILED_CORE_FLOOR"
            if not admitted:
                core_coverage_failures.append(
                    f"{rung}:{field}:min_train_ev_cov={min_train_ev_cov}<{floor}"
                )
        elif rung == "A3b":
            floor = thr.min_event_coverage_a3b_per_train_fold
            admitted = min_train_ev_cov is not None and min_train_ev_cov >= floor
            decision = "ADMITTED_A3B" if admitted else "EXCLUDED_A3B_BELOW_75PCT_TRAIN_FOLD"
            a3b_decisions[field] = {
                "field": field,
                "decision": decision,
                "admitted": admitted,
                "threshold": floor,
                "calendar_f1_train_coverage": train_fold_cal_cov.get("F1"),
                "calendar_all_cv_coverage": all_cal_cov,
                "event_all_cv_coverage": all_ev_cov,
                "event_train_fold_coverage": train_fold_ev_cov,
                "event_min_train_fold_coverage": min_train_ev_cov,
                "failing_train_folds": [
                    fk for fk, rv in train_fold_ev_cov.items() if rv is None or rv < floor
                ],
                "isna_flag_required": bool(
                    admitted
                    and max_train_miss is not None
                    and thr.isna_flag_min_missingness < max_train_miss <= thr.isna_flag_max_missingness
                ),
                "cross_field_substitution": "PROHIBITED",
            }
        else:
            floor = thr.min_event_coverage_a4_applicable
            admitted = min_train_ev_cov is not None and min_train_ev_cov >= floor
            decision = "ADMITTED_CORE" if admitted else "FAILED_CORE_FLOOR"
            if not admitted:
                core_coverage_failures.append(
                    f"{rung}:{field}:min_train_ev_cov={min_train_ev_cov}<{floor}"
                )

        isna_flag = bool(
            admitted
            and max_train_miss is not None
            and thr.isna_flag_min_missingness < max_train_miss <= thr.isna_flag_max_missingness
        )

        field_reports[field] = {
            "rung": rung,
            "applicable_scope": scope,
            "admission_floor": floor,
            "admission_decision": decision,
            "admitted": admitted,
            "isna_flag_required": isna_flag,
            "calendar_all_cv_coverage": all_cal_cov,
            "calendar_train_fold_coverage": train_fold_cal_cov,
            "event_all_cv_coverage": all_ev_cov,
            "event_train_fold_coverage": train_fold_ev_cov,
            "event_train_fold_coverage_post_1d_warmup": (
                train_fold_ev_cov_post_1d_warmup if rung == "A4_regime_1d" else None
            ),
            "event_val_fold_coverage_audit_only": val_fold_ev_cov,
            "event_symbol_coverage": symbol_ev_cov,
            "event_min_train_fold_coverage": min_train_ev_cov,
            "warmup_null_events": warmup_null_events,
            "genuine_null_events": genuine_null_events,
        }

    admitted_a3b = [f for f, d in a3b_decisions.items() if d["admitted"]]
    excluded_a3b = [f for f, d in a3b_decisions.items() if not d["admitted"]]
    admitted_isna_flags = [
        f"isna_{field}"
        for field, rep in field_reports.items()
        if rep["admitted"] and rep["isna_flag_required"]
    ]

    return {
        "structural_null_audit": structural_null_audit,
        "core_coverage_passed": len(core_coverage_failures) == 0,
        "core_coverage_failures": core_coverage_failures,
        "a3b_ratio_admission_summary": {
            "admitted_fields": admitted_a3b,
            "excluded_fields": excluded_a3b,
            "per_field": a3b_decisions,
        },
        "admitted_missingness_flags_train_only": admitted_isna_flags,
        "per_field_coverage": field_reports,
    }


def evaluate_feasibility_verdict(
    *,
    seal_verification: StoreSealVerification,
    clock_audit_summary: Mapping[str, Any],
    missingness_report: Mapping[str, Any],
    fold_train_stats: Mapping[str, Mapping[str, Any]],
    fold_val_stats: Mapping[str, Mapping[str, Any]],
    agg_val_stats: Mapping[str, Any],
    per_symbol_val_stats: Mapping[str, Mapping[str, Any]],
    per_symbol_train_f1_stats: Mapping[str, Mapping[str, Any]],
    thresholds: FeasibilityThresholds | None = None,
) -> dict[str, Any]:
    """Compute final outcome-blind ML-02A readiness verdict, capacity tier, and arm-by-arm summary (M02 / M03)."""
    thr = thresholds or FeasibilityThresholds()

    # 1. Data contract integrity checks.
    contract_blockers: list[str] = []
    if not seal_verification.passed:
        contract_blockers.extend(
            [f"store_seal:{r}" for r in seal_verification.failure_reasons]
        )
    if int(clock_audit_summary.get("total_clock_or_holdout_violations", 0)) > 0:
        contract_blockers.append(
            f"clock_or_holdout_violations:{clock_audit_summary['total_clock_or_holdout_violations']}"
        )
    struct = missingness_report["structural_null_audit"]
    if struct["btc_self_benchmark_cross_asset"]["unexpected_non_null_cells"] > 0:
        contract_blockers.append("btc_self_benchmark_non_null_violation")
    if struct["daily_realized_vol_24h_equiv"]["unexpected_non_null_cells"] > 0:
        contract_blockers.append("daily_realized_vol_24h_equiv_non_null_violation")
    if not missingness_report["core_coverage_passed"]:
        contract_blockers.extend(missingness_report["core_coverage_failures"])

    # 2. Capacity & breadth measurements (purely outcome-blind).
    f1_train = fold_train_stats["F1"]
    n_eff_train_f1 = float(f1_train["n_eff_blocks"])
    n_raw_train_f1 = int(f1_train["n_raw"])
    n_eff_val_agg = float(agg_val_stats["n_eff_blocks"])

    val_fold_active_blocks = {
        fk: int(st["k_active_blocks"]) for fk, st in fold_val_stats.items()
    }
    strong_val_folds = sum(
        1 for k in val_fold_active_blocks.values() if k >= thr.min_active_blocks_for_strong_fold
    )
    min_val_fold_blocks = min(val_fold_active_blocks.values()) if val_fold_active_blocks else 0

    # Per-symbol active-block contribution share over aggregate validation (sum of per-symbol active blocks).
    sym_active_blocks = {
        sym: int(st["k_active_blocks"]) for sym, st in per_symbol_val_stats.items()
    }
    total_sym_block_instances = sum(sym_active_blocks.values())
    sym_shares = {
        sym: (
            round(float(cnt) / float(total_sym_block_instances), 6)
            if total_sym_block_instances > 0
            else 0.0
        )
        for sym, cnt in sym_active_blocks.items()
    }
    symbols_ge_15pct = sum(
        1 for share in sym_shares.values() if share >= thr.min_symbol_active_block_share
    )

    # Limiting factors & block checks.
    block_failures: list[str] = []
    if n_eff_train_f1 < thr.min_n_eff_train_f1_t1s_conditional:
        block_failures.append(
            f"n_eff_train_f1={n_eff_train_f1:.2f}<{thr.min_n_eff_train_f1_t1s_conditional:.1f}"
        )
    if n_eff_val_agg < thr.min_n_eff_val_aggregate:
        block_failures.append(
            f"n_eff_val_aggregate={n_eff_val_agg:.2f}<{thr.min_n_eff_val_aggregate:.1f}"
        )
    if strong_val_folds < thr.min_active_val_folds_ge_15_blocks:
        block_failures.append(
            f"active_val_folds_ge_15={strong_val_folds}<{thr.min_active_val_folds_ge_15_blocks}"
        )
    if min_val_fold_blocks < thr.min_active_blocks_every_val_fold:
        block_failures.append(
            f"min_val_fold_blocks={min_val_fold_blocks}<{thr.min_active_blocks_every_val_fold}"
        )
    if symbols_ge_15pct < thr.min_symbols_ge_15pct_active_blocks:
        block_failures.append(
            f"pooled_symbols_ge_15pct={symbols_ge_15pct}<{thr.min_symbols_ge_15pct_active_blocks}"
        )

    # Model tier resolution.
    if contract_blockers:
        verdict = "DATA_CONTRACT_BLOCKED"
        selected_tier = "NONE"
    elif block_failures:
        verdict = "INCONCLUSIVE_INSUFFICIENT_BLOCKS"
        selected_tier = "NONE"
    elif (
        n_eff_train_f1 >= thr.min_n_eff_train_f1_t1b
        and n_raw_train_f1 >= thr.min_n_raw_train_f1_t1b
    ):
        verdict = "READY_FOR_OWNER_REVIEW"
        selected_tier = "T1_B_PARTIAL_POOL_SLOPES"
    elif (
        n_eff_train_f1 >= thr.min_n_eff_train_f1_t1a
        and n_raw_train_f1 >= thr.min_n_raw_train_f1_t1a
    ):
        verdict = "READY_FOR_OWNER_REVIEW"
        selected_tier = "T1_A_ADDITIVE_INTERCEPT_POOL"
    elif (
        n_eff_train_f1 >= thr.min_n_eff_train_f1_t1s_conditional
        and n_raw_train_f1 >= thr.min_n_raw_train_f1_t1s_conditional
    ):
        verdict = "READY_FOR_OWNER_REVIEW_CONDITIONAL_T1S_PARSIMONIOUS"
        selected_tier = "T1_S_ULTRA_PARSIMONIOUS_FALLBACK"
    else:
        verdict = "INCONCLUSIVE_INSUFFICIENT_BLOCKS"
        selected_tier = "NONE"
        block_failures.append(
            f"n_raw_train_f1={n_raw_train_f1}<{thr.min_n_raw_train_f1_t1s_conditional}"
        )

    # Distinct prospective asset-specialist feasibility diagnostics (never post-hoc promoted).
    specialist_candidates: dict[str, dict[str, Any]] = {}
    for sym in PRIMARY_SYMBOLS:
        s_tr = per_symbol_train_f1_stats.get(sym, {})
        s_va = per_symbol_val_stats.get(sym, {})
        s_n_eff_tr = float(s_tr.get("n_eff_blocks", 0.0))
        s_n_eff_va = float(s_va.get("n_eff_blocks", 0.0))
        qualifies = (
            len(contract_blockers) == 0
            and s_n_eff_tr >= thr.specialist_min_n_eff_train_f1
            and s_n_eff_va >= thr.specialist_min_n_eff_val
        )
        specialist_candidates[sym] = {
            "symbol": sym,
            "n_raw_train_f1": int(s_tr.get("n_raw", 0)),
            "n_eff_train_f1": round(s_n_eff_tr, 4),
            "n_raw_val_agg": int(s_va.get("n_raw", 0)),
            "n_eff_val_agg": round(s_n_eff_va, 4),
            "meets_prospective_specialist_capacity": qualifies,
            "governance_note": "DISTINCT_PROSPECTIVE_HYPOTHESIS_ONLY_NO_POST_HOC_PROMOTION",
        }

    # Arm-by-arm outcome-blind readiness matrix.
    admitted_a3b = missingness_report["a3b_ratio_admission_summary"]["admitted_fields"]
    excluded_a3b = missingness_report["a3b_ratio_admission_summary"]["excluded_fields"]
    primary_arm_id = (
        "A4_PRIMARY_WITH_PARTIAL_A3B" if admitted_a3b else "A4_PRIMARY_CORE_NO_A3B"
    )
    if admitted_a3b and not excluded_a3b:
        primary_arm_id = "A4_PRIMARY_FULL_WITH_A3B"

    arm_feasibility = {
        "C0_UNFILTERED_POOL": {
            "role": "NON_SELECTABLE_CONTROL",
            "status": "READY" if verdict.startswith("READY") else verdict,
            "trial_slots": 0,
        },
        "C1_SIMPLE_RANK": {
            "role": "NON_SELECTABLE_CONTROL",
            "status": "READY" if verdict.startswith("READY") else verdict,
            "trial_slots": 0,
        },
        "A1_price_only": {
            "role": "DIAGNOSTIC_ABLATION",
            "status": "READY" if verdict.startswith("READY") else verdict,
            "trial_slots": 0,
        },
        "A2_plus_vol_flow": {
            "role": "DIAGNOSTIC_ABLATION",
            "status": "READY" if verdict.startswith("READY") else verdict,
            "trial_slots": 0,
        },
        "A3a_plus_core_derivatives": {
            "role": "DIAGNOSTIC_ABLATION",
            "status": "READY" if verdict.startswith("READY") else verdict,
            "trial_slots": 0,
        },
        "A3b_oi_ratios_conditional": {
            "role": "CONDITIONAL_SUB_BLOCK_FROZEN_BY_ML02A",
            "admitted_fields": admitted_a3b,
            "excluded_fields": excluded_a3b,
            "status": (
                "FULL_ADMITTED"
                if (admitted_a3b and not excluded_a3b)
                else ("PARTIAL_ADMITTED_PER_FIELD" if admitted_a3b else "ALL_EXCLUDED_BELOW_75PCT")
            ),
        },
        primary_arm_id: {
            "role": "SOLE_SELECTABLE_PRIMARY_ARM_FOR_PROPOSED_ML02B",
            "selected_model_tier": selected_tier,
            "status": verdict,
            "projected_ml02b_trial_slots": 1 if verdict.startswith("READY") else 0,
        },
        "T3_SHALLOW_LIGHTGBM": {
            "role": "DEFERRED_FROM_PILOT_01",
            "status": "DEFERRED_OUT_OF_SCOPE_AND_RUNTIME_ABSENT",
            "corrected_phase2_f1_floor_check": (
                f"n_eff_train_f1={n_eff_train_f1:.2f} vs 250.0, n_raw_train_f1={n_raw_train_f1} vs 600"
            ),
        },
    }

    return {
        "verdict": verdict,
        "selected_model_tier": selected_tier,
        "primary_arm_id": primary_arm_id,
        "data_contract_blockers": contract_blockers,
        "capacity_block_failures": block_failures,
        "limiting_numbers": {
            "n_raw_train_f1": n_raw_train_f1,
            "n_eff_train_f1": round(n_eff_train_f1, 4),
            "f1_train_theoretical_max_48h_blocks": int(f1_train["theoretical_max_blocks"]),
            "n_eff_val_aggregate": round(n_eff_val_agg, 4),
            "agg_val_theoretical_max_48h_blocks": int(agg_val_stats["theoretical_max_blocks"]),
            "val_fold_active_blocks": val_fold_active_blocks,
            "active_val_folds_ge_15_blocks": int(strong_val_folds),
            "min_val_fold_active_blocks": int(min_val_fold_blocks),
            "symbol_val_active_blocks": sym_active_blocks,
            "symbol_val_active_block_shares": sym_shares,
            "pooled_symbols_ge_15pct_share": int(symbols_ge_15pct),
        },
        "mde_sensitivity_at_observed_n_eff_val": compute_mde_sensitivity_table(n_eff_val_agg),
        "prospective_asset_specialist_diagnostics": specialist_candidates,
        "arm_feasibility": arm_feasibility,
    }
