"""Outcome-blind pre-cutoff feature feasibility scanner (R5-locked) and ML-03C contract builder.

Strictly enforces ML-03B boundaries:
- Reads ONLY pre-cutoff approved features and availability metadata from immutable v2 store.
- ZERO forward targets, ZERO labels, ZERO forward return construction, ZERO real model fits,
  ZERO empirical backtests, ZERO trial reservations, ZERO Holdout reads, ZERO ML-02B interaction.
- Serialized under verified R5 exclusive heavy lock /tmp/quant-wave-d-heavy.lock with live
  MemAvailable, SwapFree, PSI, group RSS, and OOM telemetry.
"""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .features import FoldLocalPreprocessor, OutcomeBlindFeatureLoader
from .gate2 import CANONICAL_MANIFEST_DIGEST, build_canonical_manifest_from_r1_1
from .models import probe_solver_dependencies
from .protocol import (
    A1_FEATURES,
    A2_ADD_FEATURES,
    A3_ADD_FEATURES,
    A4_CROSS_ASSET_4H_NON_BTC_GATED,
    A4_REGIME_1D_ASOF_FEATURES,
    A4_REGIME_4H_FEATURES,
    BAR_4H_MS,
    CANONICAL_DOMAIN_START_MS,
    CANONICAL_EXPECTED_FOLD_COUNTS,
    CANONICAL_EXPECTED_TOTAL,
    CANONICAL_FOLD_SPECS,
    CANONICAL_HOLDOUT_CUTOFF_MS,
    CORE_SYMBOLS,
    EVIDENCE_CLASSIFICATION,
    FEATURE_STORE_ROOT,
    FROZEN_SOURCE_PINS,
    PROTOCOL_ID,
    R1_1_JSON_PATH,
    SECONDARY_EXTENSION_SYMBOLS,
)
from .r5_lock import (
    DEFAULT_HEAVY_LOCK_PATH,
    acquire_verified_r5_heavy_lock,
    apply_thread_caps,
    read_kernel_oom_kill_count,
    sample_r5_telemetry,
)


def _feature_coverage_stats(df: pd.DataFrame, features: tuple[str, ...]) -> dict[str, dict[str, float]]:
    n = len(df)
    out: dict[str, dict[str, float]] = {}
    for col in features:
        arr = df[col].to_numpy(dtype=np.float64)
        finite = int(np.sum(np.isfinite(arr)))
        out[col] = {
            "finite_rows": finite,
            "total_rows": n,
            "coverage": (finite / n) if n else 0.0,
            "missing_rate": (1.0 - finite / n) if n else 1.0,
        }
    return out


def run_outcome_blind_feasibility_scan(
    *,
    store_root: Path | str = FEATURE_STORE_ROOT,
    r1_1_json_path: Path | str = R1_1_JSON_PATH,
    lock_path: Path | str = DEFAULT_HEAVY_LOCK_PATH,
    include_secondary_link: bool = True,
    max_lock_wait_seconds: float = 180.0,
    require_root_owner: bool = True,
) -> dict[str, Any]:
    """Execute R5-locked, strictly outcome-blind pre-cutoff feasibility audit on v2 feature store."""
    t_start = time.monotonic()
    thread_caps = apply_thread_caps(1)
    solver_probe = probe_solver_dependencies()

    with acquire_verified_r5_heavy_lock(
        lock_path=lock_path,
        max_wait_seconds=max_lock_wait_seconds,
        require_root_owner=require_root_owner,
    ) as (lock_receipt, admission_start):
        batch_telemetry: list[dict[str, Any]] = [
            {"stage": "post_lock_admission", **admission_start}
        ]

        # 1. Independently verify canonical 15,300-event manifest from pinned R1.1 JSON
        canonical_manifest = build_canonical_manifest_from_r1_1(r1_1_json_path)

        # 2. Verify immutable v2 feature store integrity & pins
        loader = OutcomeBlindFeatureLoader(store_root, verify_source_pins=True)
        store_integrity = loader.verify_store_integrity()

        # 3. Stream-load approved pre-cutoff 4h + 1d features symbol-by-symbol (core + optional LINK diagnostic)
        core_frames: list[pd.DataFrame] = []
        symbol_load_meta: dict[str, dict[str, Any]] = {}
        symbols_to_scan = list(CORE_SYMBOLS) + (
            list(SECONDARY_EXTENSION_SYMBOLS) if include_secondary_link else []
        )

        link_meta: dict[str, Any] | None = None
        for sym in symbols_to_scan:
            batch_telemetry.append(
                {"stage": f"pre_load_{sym}", **sample_r5_telemetry(enforce_admission=True)}
            )
            df_sym, meta = loader.load_symbol_panel_blind(
                sym,
                start_ms=CANONICAL_DOMAIN_START_MS,
                end_ms=CANONICAL_HOLDOUT_CUTOFF_MS,
            )
            symbol_load_meta[sym] = meta
            if sym in CORE_SYMBOLS:
                core_frames.append(df_sym)
            else:
                link_meta = meta

        core_panel = (
            pd.concat(core_frames, ignore_index=True)
            .sort_values(["decision_ms", "symbol"], kind="mergesort")
            .reset_index(drop=True)
        )
        del core_frames  # Keep memory bounded

        batch_telemetry.append(
            {"stage": "post_core_panel_load", **sample_r5_telemetry(enforce_admission=True)}
        )

        # 4. Exact candidate grid alignment against canonical 15,300-event manifest
        observed_ids_by_fold: dict[str, set[str]] = {}
        fold_feasibility: dict[str, dict[str, Any]] = {}
        all_a4_features = (
            A1_FEATURES
            + A2_ADD_FEATURES
            + A3_ADD_FEATURES
            + A4_REGIME_4H_FEATURES
            + A4_REGIME_1D_ASOF_FEATURES
            + A4_CROSS_ASSET_4H_NON_BTC_GATED
        )

        for spec in CANONICAL_FOLD_SPECS:
            tr_df = core_panel.loc[
                (core_panel["decision_ms"] >= spec.train_start_ms)
                & (core_panel["decision_ms"] < spec.train_end_exclusive_ms)
            ]
            va_df = core_panel.loc[
                (core_panel["decision_ms"] >= spec.val_start_ms)
                & (core_panel["decision_ms"] < spec.val_evaluable_end_exclusive_ms)
            ]

            obs_ids = {
                f"{sym}|{int(t)}"
                for sym, t in zip(va_df["symbol"].tolist(), va_df["decision_ms"].tolist(), strict=True)
            }
            observed_ids_by_fold[spec.fold] = obs_ids
            exp_ids = canonical_manifest.expected_event_ids_by_fold[spec.fold]
            missing_ids = sorted(exp_ids - obs_ids)
            unexpected_ids = sorted(obs_ids - exp_ids)

            # Outcome-blind unsupervised fold-local preprocessing check (X-only; ZERO y, ZERO model fit!)
            prep = FoldLocalPreprocessor(rung="A4_CORE", pooling_mode="partial")
            prep.fit(tr_df, train_end_exclusive_ms=spec.train_end_exclusive_ms, y_train=None)
            x_tr = prep.transform(tr_df, is_validation=False)
            x_va = prep.transform(va_df, is_validation=True, expected_val_start_ms=spec.val_start_ms)

            # Coverage summaries by domain (non-BTC for cross-asset)
            va_non_btc = va_df.loc[va_df["symbol"] != "BTCUSDT"]
            va_btc = va_df.loc[va_df["symbol"] == "BTCUSDT"]
            tr_non_btc = tr_df.loc[tr_df["symbol"] != "BTCUSDT"]

            a1_cov_va = _feature_coverage_stats(va_df, A1_FEATURES)
            a2_cov_va = _feature_coverage_stats(va_df, A2_ADD_FEATURES)
            a3_ex_taker = tuple(f for f in A3_ADD_FEATURES if f != "taker_ls_vol_log_ratio")
            a3_cov_tr = _feature_coverage_stats(tr_df, a3_ex_taker)
            a3_cov_va = _feature_coverage_stats(va_df, a3_ex_taker)
            taker_cov_tr = _feature_coverage_stats(tr_df, ("taker_ls_vol_log_ratio",))
            taker_cov_va = _feature_coverage_stats(va_df, ("taker_ls_vol_log_ratio",))
            regime_cov_va = _feature_coverage_stats(
                va_df, A4_REGIME_4H_FEATURES + A4_REGIME_1D_ASOF_FEATURES
            )
            cross_non_btc_va = _feature_coverage_stats(va_non_btc, A4_CROSS_ASSET_4H_NON_BTC_GATED)
            cross_non_btc_tr = _feature_coverage_stats(tr_non_btc, A4_CROSS_ASSET_4H_NON_BTC_GATED)
            btc_cross_non_nulls = int(
                sum(va_btc[c].notna().sum() for c in A4_CROSS_ASSET_4H_NON_BTC_GATED)
            )

            # Cross-asset feature correlation snapshot on ema_slope_20_atr (outcome-blind X-only!)
            piv = va_df.pivot(index="decision_ms", columns="symbol", values="ema_slope_20_atr")
            xs_corr = piv.corr().to_dict() if len(piv) > 2 else {}

            fold_feasibility[spec.fold] = {
                "v15_wf_exposure": spec.v15_wf_exposure,
                "train_rows_observed": len(tr_df),
                "train_rows_expected": spec.train_bars_per_symbol * len(CORE_SYMBOLS),
                "train_count_exact_match": len(tr_df) == spec.train_bars_per_symbol * len(CORE_SYMBOLS),
                "val_rows_observed": len(va_df),
                "val_rows_expected": spec.expected_core_events,
                "val_event_set_exact_match": (len(missing_ids) == 0 and len(unexpected_ids) == 0),
                "missing_event_ids_count": len(missing_ids),
                "unexpected_event_ids_count": len(unexpected_ids),
                "f5_right_censored_bars_per_symbol": spec.right_censored_4h_bars,
                "train_max_decision_ms": int(tr_df["decision_ms"].max()),
                "val_min_decision_ms": int(va_df["decision_ms"].min()),
                "actual_purge_gap_hours": (
                    (int(va_df["decision_ms"].min()) - int(tr_df["decision_ms"].max()) - BAR_4H_MS)
                    / 3_600_000.0
                ),
                "unsupervised_preprocessor": {
                    "raw_feature_count": prep.summary.raw_feature_count,
                    "after_collinearity_count": prep.summary.after_collinearity_count,
                    "dropped_collinear_count": len(prep.summary.dropped_collinear_pairs),
                    "p_eff": len(prep.summary.selected_pooled_features),
                    "p_eff_le_14": len(prep.summary.selected_pooled_features) <= 14,
                    "selected_pooled_features": list(prep.summary.selected_pooled_features),
                    "partial_pooling_key_features": list(prep.summary.partial_pooling_key_features),
                    "design_matrix_cols": len(prep.summary.design_columns),
                    "condition_number_pooled": round(prep.summary.condition_number_pooled, 4)
                    if math.isfinite(prep.summary.condition_number_pooled)
                    else None,
                    "train_matrix_all_finite": bool(np.all(np.isfinite(x_tr))),
                    "val_matrix_all_finite": bool(np.all(np.isfinite(x_va))),
                },
                "coverage_floors": {
                    "a1_val_min_coverage": min(v["coverage"] for v in a1_cov_va.values()),
                    "a2_val_min_coverage": min(v["coverage"] for v in a2_cov_va.values()),
                    "a3_ex_taker_train_min_coverage": min(v["coverage"] for v in a3_cov_tr.values()),
                    "a3_ex_taker_val_min_coverage": min(v["coverage"] for v in a3_cov_va.values()),
                    "taker_ls_train_coverage": taker_cov_tr["taker_ls_vol_log_ratio"]["coverage"],
                    "taker_ls_val_coverage": taker_cov_va["taker_ls_vol_log_ratio"]["coverage"],
                    "crowding_4h_val_coverage": regime_cov_va["crowding_overlay_score"]["coverage"],
                    "d1_asof_val_min_coverage": min(
                        regime_cov_va[c]["coverage"] for c in A4_REGIME_1D_ASOF_FEATURES
                    ),
                    "cross_asset_non_btc_train_min_coverage": min(
                        v["coverage"] for v in cross_non_btc_tr.values()
                    ),
                    "cross_asset_non_btc_val_min_coverage": min(
                        v["coverage"] for v in cross_non_btc_va.values()
                    ),
                    "btc_cross_asset_structural_null_violations": btc_cross_non_nulls,
                },
                "cross_asset_ema_slope_corr_x_only": {
                    k: {k2: round(float(v2), 4) for k2, v2 in v.items()} for k, v in xs_corr.items()
                },
            }

            del x_tr, x_va
            batch_telemetry.append(
                {"stage": f"post_fold_{spec.fold}", **sample_r5_telemetry(enforce_admission=True)}
            )

        # Verify total 15,300 OOF event-ID parity across concatenated F1..F5
        all_obs_oof = set().union(*observed_ids_by_fold.values())
        exact_15300_parity = (
            all_obs_oof == canonical_manifest.expected_all_event_ids
            and len(all_obs_oof) == CANONICAL_EXPECTED_TOTAL
        )

        # Verify F5 right-censored 6 bars exist in store pre-cutoff (2026-04-30T00:00..20:00)
        # and are cleanly excluded from F5 evaluable set!
        f5_censored_ts = [1_777_507_200_000 + k * BAR_4H_MS for k in range(6)]
        f5_censored_present_in_store = int(
            core_panel.loc[core_panel["decision_ms"].isin(f5_censored_ts)].shape[0]
        )
        f5_censored_in_evaluable = sum(
            1
            for t in f5_censored_ts
            for sym in CORE_SYMBOLS
            if f"{sym}|{t}" in observed_ids_by_fold["F5"]
        )

        # Overall feature missingness table across full pre-cutoff domain
        overall_missingness = _feature_coverage_stats(core_panel, all_a4_features)
        oom_end = read_kernel_oom_kill_count()
        final_telemetry = sample_r5_telemetry(enforce_admission=False)
        batch_telemetry.append({"stage": "final_pre_unlock", **final_telemetry})

    elapsed_s = time.monotonic() - t_start
    all_folds_exact = all(
        f["train_count_exact_match"] and f["val_event_set_exact_match"]
        for f in fold_feasibility.values()
    )
    all_causal_zero = all(
        m["join_diagnostics"]["causal_violations"] == 0 and m["btc_structural_null_violations"] == 0
        for m in symbol_load_meta.values()
    )
    peak_rss = max(float(t["process_peak_rss_mib"]) for t in batch_telemetry)
    peak_group_rss = max(float(t["process_group_rss_mib"]) for t in batch_telemetry)
    min_mem_avail = min(float(t["mem_available_mib"]) for t in batch_telemetry)

    return {
        "schema_version": "QUANT_ML03B_OUTCOME_BLIND_FEASIBILITY_V1",
        "protocol_id": PROTOCOL_ID,
        "evidence_classification": EVIDENCE_CLASSIFICATION,
        "status": (
            "BLIND_FEASIBILITY_PASS"
            if (exact_15300_parity and all_folds_exact and all_causal_zero and solver_probe["status"] == "OK")
            else "HOLD_FIX_REQUIRED"
        ),
        "outcome_blind_attestation": {
            "trials_consumed": 0,
            "forward_targets_constructed": 0,
            "labels_computed": 0,
            "return_outcomes_read": 0,
            "real_models_fit": 0,
            "empirical_backtests_run": 0,
            "holdout_reads": 0,
            "holdout_cutoff_ms": CANONICAL_HOLDOUT_CUTOFF_MS,
            "max_observed_available_ms": int(core_panel["available_ms"].max()),
            "strictly_below_holdout_cutoff": int(core_panel["available_ms"].max()) < CANONICAL_HOLDOUT_CUTOFF_MS,
            "ml02b_files_or_ledger_touched": False,
        },
        "source_pins": {
            "frozen_pins": dict(FROZEN_SOURCE_PINS),
            "canonical_manifest_digest": CANONICAL_MANIFEST_DIGEST,
            "canonical_manifest_total_events": canonical_manifest.expected_total_events,
            "canonical_manifest_fold_counts": dict(CANONICAL_EXPECTED_FOLD_COUNTS),
            "store_integrity": store_integrity,
        },
        "solver_probe": solver_probe,
        "grid_and_causality_summary": {
            "exact_15300_oof_event_set_parity": exact_15300_parity,
            "all_folds_train_and_val_exact_match": all_folds_exact,
            "all_causal_join_and_btc_null_checks_zero_violations": all_causal_zero,
            "f5_right_censored_rows_present_in_store": f5_censored_present_in_store,
            "f5_right_censored_rows_in_evaluable_set": f5_censored_in_evaluable,
            "symbol_load_metadata": symbol_load_meta,
            "secondary_linkusdt_diagnostic_metadata": link_meta,
        },
        "fold_feasibility": fold_feasibility,
        "overall_core_feature_coverage_2022_2026_04": overall_missingness,
        "r5_resource_evidence": {
            "thread_caps": thread_caps,
            "lock_receipt": lock_receipt.as_dict(),
            "oom_kill_count_start": lock_receipt.oom_kill_count_start,
            "oom_kill_count_end": oom_end,
            "oom_kills_during_scan": (
                None
                if (lock_receipt.oom_kill_count_start is None or oom_end is None)
                else (oom_end - lock_receipt.oom_kill_count_start)
            ),
            "elapsed_seconds": round(elapsed_s, 3),
            "peak_process_rss_mib": round(peak_rss, 2),
            "peak_group_rss_mib": round(peak_group_rss, 2),
            "min_mem_available_mib": round(min_mem_avail, 2),
            "batch_telemetry": batch_telemetry,
        },
    }


def build_future_ml03c_contract(
    *,
    ml03b_commit_sha: str,
    venv_python_path: str,
    requirements_lock_sha256: str,
    feasibility_report_sha256: str,
) -> dict[str, Any]:
    """Build executable future ML-03C contract specification (NOT AUTHORIZED / NOT RUN)."""
    return {
        "schema_version": "QUANT_ML03C_FUTURE_EXECUTION_CONTRACT_V1",
        "contract_id": "CONTRACT-V15-ML03C-QNET-4H-24H-V1-PENDING-OWNER-AUTH",
        "status": "PROPOSED_NOT_AUTHORIZED_NOT_RUN",
        "evidence_classification": EVIDENCE_CLASSIFICATION,
        "protocol_id": PROTOCOL_ID,
        "independent_of_ml02b": True,
        "ml03b_implementation_pin": {
            "branch": "feat/v1.5-ml03b-native-implementation-20261209",
            "base_commit": FROZEN_SOURCE_PINS["local_base_commit"],
            "ml03b_head_commit": ml03b_commit_sha,
            "authoritative_runner_entry": (
                "quant_research.ml_research.native.evaluation:NativePilotRunner.run_empirical"
            ),
            "synthetic_only_test_entry": (
                "quant_research.ml_research.native.evaluation:NativePilotRunner.run_synthetic_fixture"
            ),
            "authoritative_gate2_entry": (
                "quant_research.ml_research.native.gate2:compute_canonical_gate2_quintile_spread"
            ),
            "isolated_python_executable": venv_python_path,
            "requirements_lock_sha256": requirements_lock_sha256,
            "ml03b_feasibility_report_sha256": feasibility_report_sha256,
        },
        "frozen_source_pins": dict(FROZEN_SOURCE_PINS),
        "canonical_manifest_pin": {
            "manifest_digest": CANONICAL_MANIFEST_DIGEST,
            "expected_fold_counts": dict(CANONICAL_EXPECTED_FOLD_COUNTS),
            "expected_total_events": CANONICAL_EXPECTED_TOTAL,
            "tail_fraction_fixed": 0.20,
            "f01_deep_immutable_enforced": True,
            "f02_tail_fraction_override_blocked": True,
        },
        "mandatory_prerequisites_before_execution": [
            "Independent opposite-family Sol WEB QA acceptance of PKG-V15-ML03B-NATIVE-IMPLEMENTATION-BLIND-FEASIBILITY-20261209",
            "Explicit separate Owner authorization naming exact ML-03C scope and pinned ML-03B HEAD commit",
            "Atomic reservation of +1 primary trial slot in QUANT_RESEARCH_GLOBAL_TRIAL_LEDGER_V2 at dispatch time (no pre-assigned trial number)",
            "R5 Ordinary exclusive heavy lock (/tmp/quant-wave-d-heavy.lock) and live memory admission verified before execution",
        ],
        "required_runtime_inputs": {
            "feature_store_root": str(FEATURE_STORE_ROOT),
            "feature_store_manifest_sha256": FROZEN_SOURCE_PINS["feature_store_manifest_sha256"],
            "feature_registry_manifest_sha256": FROZEN_SOURCE_PINS["feature_registry_manifest_sha256"],
            "execution_5m_klines_and_mark_funding_source": (
                "/root/workspace/quant/data/active/hybrid_ml/v1/manifests/inventory_v1.json"
            ),
            "source_inventory_sha256": FROZEN_SOURCE_PINS["source_inventory_sha256"],
            "r1_1_prereg_json": str(R1_1_JSON_PATH),
            "r1_1_prereg_json_sha256": FROZEN_SOURCE_PINS["r1_1_prereg_json_sha256"],
            "holdout_cutoff_ms": CANONICAL_HOLDOUT_CUTOFF_MS,
            "authorization_contract": {
                "default_state": "SYNTHETIC_ONLY / FAIL_CLOSED",
                "empirical_verifier_integration_enabled": False,
                "required_capability_type": (
                    "quant_research.ml_research.native.authorization:VerifiedEmpiricalCapability"
                ),
                "required_verifier_contract": (
                    "quant_research.ml_research.native.authorization:EmpiricalAuthorizationVerifier"
                ),
                "raw_string_or_boolean_bypass_prohibited": True,
                "required_ledger_schema": "QUANT_RESEARCH_GLOBAL_TRIAL_LEDGER_V2",
                "required_ledger_trial_state": "ACCESS_GRANTED",
                "required_ledger_triggers_count": 17,
            },
        },
        "budgeted_selection_scope": {
            "sole_selection_arm": "QNET_4H_24H_V1 (A4_CORE partial pooling, Ridge + HiGHS QuantileRegressor)",
            "budgeted_trial_slots": 1,
            "non_selectable_diagnostics": [
                "Ablation rungs A1, A2, A3",
                "Pooling comparisons (universal, unpooled)",
                "Baselines B0_NO_TRADE, B1_NAIVE_DIST, B2_SIMPLE_DRIFT_MOM, B3_EQUAL_RISK_DET_SCORE, B4_FROZEN_B2_PORTFOLIO",
                "Diagnostic exit EXIT_ML3_TIME_24H_DIAG",
                "Diagnostic stress scenarios S3, S4, S6, S7",
                "Secondary symbol diagnostic LINKUSDT (never pooled into core training)",
            ],
            "mandatory_alpha_gates_count": 6,
            "max_positive_disposition_ceiling": "PASS_TO_STAGE2B_PROPOSAL (prospective SHADOW_ONLY proposal; NOT fresh OOS or production)",
        },
        "governance_invariants": {
            "holdout_locked": True,
            "b2_frozen": True,
            "s9_default_off": True,
            "trade_mode": "DISABLED",
            "production_unchanged": True,
            "trials_consumed_by_contract_creation": 0,
        },
    }
