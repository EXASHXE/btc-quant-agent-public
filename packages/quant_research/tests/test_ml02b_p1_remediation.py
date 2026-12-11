"""Adversarial remediation & negative-bypass tests for PKG-V15-ML02B-P1-REPAIR-R3-20261209.

Covers:
- P1-01: True fold-local inner-CV preprocessing & feature selection for ENet and Ridge
  (relabeling invariance, imputer/scaler isolation, OOF coverage/uniqueness, zero in-fold fallback,
  outer-validation zero leakage, and explicit regression against old global-prefit leakage).
- P1-02: Ledger-capability-gated empirical execution & isolated synthetic boundary
  (unexported execute_frozen_pilot_on_frames, fabricated/forged capabilities, caller booleans/strings,
  stale ledger snapshots, mismatched protocol pins, missing grants, COMPLETED/RESERVED/ABORTED states,
  dropped triggers, and synthetic path rejecting real-source objects).
- P1-03: Exact full-schema selectable_slot_policy identity enforcement
  (all 9 schema columns, zero prefix/wildcard/partial/legacy fallback, duplicate/ambiguous/consumed/
  mismatch/missing slot fail-closed, all 17 authoritative triggers preserved).
"""

from __future__ import annotations

import copy
import pickle
import shutil
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pytest

import quant_research.ml_research.empirical as empirical_pkg
from quant_research._common import DAY, HOUR, MINUTE, ResearchError
from quant_research.ml_research.empirical import (
    CANONICAL_ML_PILOT01_SLOT_IDENTITY,
    ML02B_OWNER_AUTH_REF,
    OWNER_GRANT_VERIFIER_PROVISIONED,
    PRODUCTION_TRUST_ANCHOR_BLOCKER_CODE,
    REQUIRED_LEDGER_TRIGGERS,
    ExpectedSlotPolicyIdentity,
    IndexedMarketSeries,
    LedgerAccessCapability,
    LedgerAccessCapabilityError,
    LedgerSlotPolicyBlockerError,
    OwnerGrantVerificationError,
    SyntheticEventFrame,
    SyntheticLedgerAccessCapability,
    SyntheticMarketSeries,
    SyntheticOwnerGrantTrustAnchor,
    abort_reserved_no_access,
    abort_synthetic_reserved_no_access_for_tests,
    build_daily_mtm_panel,
    build_pilot_identity_digests,
    build_synthetic_daily_mtm_panel,
    build_synthetic_event_frame,
    build_synthetic_market_series,
    execute_frozen_pilot_with_capability,
    execute_synthetic_pilot_for_tests,
    finalize_synthetic_trial_completed_for_tests,
    finalize_trial_completed,
    find_eligible_ml_pilot01_slot,
    fit_enet_fold_model,
    fit_fold_transformer,
    fit_ridge_fold_model,
    read_ledger_state,
    replay_single_candidate,
    replay_synthetic_candidate,
    reserve_and_grant_access,
    reserve_and_mint_access_capability,
    reserve_and_mint_synthetic_test_capability,
    reserve_synthetic_ledger_transition_for_tests,
    validate_authoritative_ledger,
    verify_access_capability,
    verify_synthetic_test_capability,
)
from quant_research.ml_research.empirical import replay as empirical_replay
from quant_research.ml_research.empirical import runner as empirical_runner
from quant_research.ml_research.empirical.contracts import (
    ENET_C_GRID,
    ENET_L1_RATIO_GRID,
    MAX_HOLD_MS,
    PURGE_ENTRY_MS,
    RIDGE_ALPHA_GRID,
)
from quant_research.ml_research.empirical.models import (
    _build_fold_local_inner_splits,
    _inner_expanding_purged_splits,
    _score_inner_cv_enet_config,
    _score_inner_cv_ridge_config,
    compute_inverse_concurrency_weights,
)
from quant_research.ml_research.feasibility.contracts import FoldSpec

BASE_MS = 1704067200000  # 2024-01-01T00:00:00Z


# ---------------------------------------------------------------------------
# Helpers (Strictly Synthetic In-Memory / Temporary SQLite Only)
# ---------------------------------------------------------------------------


def _make_adversarial_outer_train(n: int = 160, seed: int = 20261209) -> tuple[pd.DataFrame, np.ndarray, list[str]]:
    """Build synthetic outer-train data with 15 features (> T1-B cap of 10) + decoy leakage feature."""
    rng = np.random.default_rng(seed)
    entries = BASE_MS + np.arange(n, dtype="int64") * 12 * HOUR
    ends = entries + DAY
    symbols = np.array(["BTCUSDT", "ETHUSDT", "SOLUSDT"] * (n // 3 + 1))[:n]

    data: dict[str, Any] = {
        "symbol": symbols,
        "next_eligible_5m_open_ms": entries,
        "label_horizon_end_ms": ends,
    }
    feat_names: list[str] = []
    # 14 normal candidate features (some signal, some noise, plus missingness in global_ls_log_ratio)
    signal_base = rng.normal(0.0, 1.0, n)
    y_cont = 0.8 * signal_base + rng.normal(0.0, 0.9, n)
    for j in range(13):
        fname = f"feat_{j:02d}"
        feat_names.append(fname)
        strength = max(0.0, 0.55 - 0.04 * j)
        data[fname] = strength * signal_base + rng.normal(0.0, 1.0, n)

    # Admitted missingness-flag candidate (~10% NaNs in train)
    g_ls = 0.2 * signal_base + rng.normal(0.0, 1.0, n)
    g_ls[::10] = np.nan
    data["global_ls_log_ratio"] = g_ls
    feat_names.append("global_ls_log_ratio")

    # Decoy feature: pure noise on first 75% of rows (chunks 0..2), exact label mirror on last 25% (chunk 3)!
    # Under the old global-prefit bug, this decoy gets ranked #1 globally and leaks chunk 3 labels into chunk 3 OOF.
    decoy = rng.normal(0.0, 0.05, n)
    last_quarter_start = (3 * n) // 4
    decoy[last_quarter_start:] = 5.0 * np.sign(y_cont[last_quarter_start:])
    data["decoy_val_leak_feat"] = decoy
    feat_names.append("decoy_val_leak_feat")

    return pd.DataFrame(data), y_cont, feat_names


def _create_custom_synthetic_ledger(
    path: Path,
    *,
    policy_rows: list[tuple[str, str, str, str, str, str, int, str | None, int | None]],
    drop_trigger: str | None = None,
) -> None:
    """Create a synthetic SQLite ledger with all 17 authoritative triggers and custom slot policy rows."""
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE selectable_slot_policy (
            slot TEXT NOT NULL,
            study_id TEXT NOT NULL,
            experiment_id TEXT NOT NULL,
            stage TEXT NOT NULL,
            scope TEXT NOT NULL,
            arm_prefix TEXT NOT NULL,
            max_hold_ms INTEGER NOT NULL,
            envelope_id TEXT,
            risk_hold_ms INTEGER,
            PRIMARY KEY (slot, stage, arm_prefix)
        ) WITHOUT ROWID;

        CREATE TABLE global_trials (
            trial_id TEXT PRIMARY KEY,
            initial_run_id TEXT NOT NULL UNIQUE,
            study_id TEXT NOT NULL,
            experiment_id TEXT NOT NULL,
            arm_id TEXT NOT NULL,
            slot TEXT NOT NULL,
            stage TEXT NOT NULL CHECK (
                stage IN ('HISTORICAL_BASELINE','STAGE_1_PROSPECTIVE','STAGE_2A_DEV_WF','STAGE_2B_PROSPECTIVE')
            ),
            scope TEXT NOT NULL,
            envelope_id,
            max_hold_ms,
            risk_hold_ms,
            admission_sha256 TEXT NOT NULL,
            dataset_manifest_sha256 TEXT NOT NULL,
            partition_plan_sha256 TEXT NOT NULL,
            spec_sha256 TEXT NOT NULL,
            wrapper_sha256 TEXT NOT NULL,
            exit_sha256 TEXT NOT NULL,
            scenario_sha256 TEXT NOT NULL,
            code_sha256 TEXT NOT NULL,
            owner_auth_ref TEXT NOT NULL,
            counts_toward_dsr INTEGER NOT NULL CHECK (counts_toward_dsr IN (0, 1)),
            is_historical_baseline INTEGER NOT NULL CHECK (is_historical_baseline IN (0, 1)),
            state TEXT NOT NULL CHECK (
                state IN ('RESERVED','ACCESS_GRANTED','COMPLETED','ABORTED_NO_ACCESS')
            ),
            result_sha256 TEXT,
            metrics_summary TEXT NOT NULL,
            created_at_ms INTEGER NOT NULL,
            access_granted_at_ms INTEGER,
            access_principal TEXT,
            completed_at_ms INTEGER,
            aborted_at_ms INTEGER,
            abort_reason TEXT
        ) WITHOUT ROWID;

        CREATE TABLE global_trial_runs (
            run_id TEXT PRIMARY KEY,
            trial_id TEXT NOT NULL REFERENCES global_trials(trial_id),
            study_id TEXT NOT NULL,
            experiment_id TEXT NOT NULL,
            arm_id TEXT NOT NULL,
            slot TEXT NOT NULL,
            stage TEXT NOT NULL,
            scope TEXT NOT NULL,
            envelope_id,
            max_hold_ms,
            risk_hold_ms,
            admission_sha256 TEXT NOT NULL,
            dataset_manifest_sha256 TEXT NOT NULL,
            partition_plan_sha256 TEXT NOT NULL,
            spec_sha256 TEXT NOT NULL,
            wrapper_sha256 TEXT NOT NULL,
            exit_sha256 TEXT NOT NULL,
            scenario_sha256 TEXT NOT NULL,
            code_sha256 TEXT NOT NULL,
            owner_auth_ref TEXT NOT NULL,
            is_continuation INTEGER NOT NULL CHECK (is_continuation IN (0, 1)),
            state TEXT NOT NULL CHECK (
                state IN ('RESERVED','ACCESS_GRANTED','COMPLETED','ABORTED_NO_ACCESS')
            ),
            result_sha256 TEXT,
            metrics_summary TEXT NOT NULL,
            created_at_ms INTEGER NOT NULL,
            access_granted_at_ms INTEGER,
            access_principal TEXT,
            completed_at_ms INTEGER,
            aborted_at_ms INTEGER,
            abort_reason TEXT
        ) WITHOUT ROWID;

        CREATE TABLE access_audit_log (
            event_id TEXT PRIMARY KEY,
            event_type TEXT NOT NULL,
            scope TEXT NOT NULL,
            principal TEXT NOT NULL,
            owner_auth_ref TEXT NOT NULL,
            admission_sha256 TEXT NOT NULL,
            dataset_manifest_sha256 TEXT NOT NULL,
            partition_plan_sha256 TEXT NOT NULL,
            code_sha256 TEXT NOT NULL,
            artifact_sha256 TEXT,
            counts_toward_dsr INTEGER NOT NULL CHECK (counts_toward_dsr = 0),
            outcome_prices_read INTEGER NOT NULL CHECK (outcome_prices_read = 0),
            summary TEXT NOT NULL,
            recorded_at_ms INTEGER NOT NULL
        ) WITHOUT ROWID;

        CREATE TABLE stage2a_receipts (
            receipt_id TEXT PRIMARY KEY,
            summary TEXT NOT NULL
        ) WITHOUT ROWID;
        """
    )

    for row in policy_rows:
        conn.execute(
            "INSERT INTO selectable_slot_policy VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            row,
        )

    conn.executescript(
        """
        CREATE TRIGGER selectable_slot_policy_no_insert BEFORE INSERT ON selectable_slot_policy
        BEGIN SELECT RAISE(ABORT, 'selectable_slot_policy is immutable'); END;
        CREATE TRIGGER selectable_slot_policy_no_update BEFORE UPDATE ON selectable_slot_policy
        BEGIN SELECT RAISE(ABORT, 'selectable_slot_policy is immutable'); END;
        CREATE TRIGGER selectable_slot_policy_no_delete BEFORE DELETE ON selectable_slot_policy
        BEGIN SELECT RAISE(ABORT, 'selectable_slot_policy is immutable'); END;
        CREATE TRIGGER stage2a_receipts_no_INSERT BEFORE INSERT ON stage2a_receipts
        BEGIN SELECT RAISE(ABORT, 'stage2a_receipts is immutable'); END;
        CREATE TRIGGER stage2a_receipts_no_UPDATE BEFORE UPDATE ON stage2a_receipts
        BEGIN SELECT RAISE(ABORT, 'stage2a_receipts is immutable'); END;
        CREATE TRIGGER stage2a_receipts_no_DELETE BEFORE DELETE ON stage2a_receipts
        BEGIN SELECT RAISE(ABORT, 'stage2a_receipts is immutable'); END;
        CREATE TRIGGER global_trials_no_delete BEFORE DELETE ON global_trials
        BEGIN SELECT RAISE(ABORT, 'global_trials is append-only'); END;
        CREATE TRIGGER global_trial_runs_no_delete BEFORE DELETE ON global_trial_runs
        BEGIN SELECT RAISE(ABORT, 'global_trial_runs is append-only'); END;
        CREATE TRIGGER access_audit_log_insert_guard BEFORE INSERT ON access_audit_log
        WHEN EXISTS (SELECT 1 FROM access_audit_log WHERE event_id = NEW.event_id)
        BEGIN SELECT RAISE(ABORT, 'access_audit_log event_id already exists'); END;
        CREATE TRIGGER access_audit_log_no_update BEFORE UPDATE ON access_audit_log
        BEGIN SELECT RAISE(ABORT, 'access_audit_log is append-only'); END;
        CREATE TRIGGER access_audit_log_no_delete BEFORE DELETE ON access_audit_log
        BEGIN SELECT RAISE(ABORT, 'access_audit_log is append-only'); END;

        CREATE TRIGGER global_trials_insert_guard BEFORE INSERT ON global_trials
        BEGIN
            SELECT RAISE(ABORT, 'invalid selectable slot, arm, stage, scope, or envelope binding')
            WHERE NOT EXISTS (
                SELECT 1 FROM selectable_slot_policy AS p
                WHERE p.slot = NEW.slot AND p.study_id = NEW.study_id
                  AND p.experiment_id = NEW.experiment_id
                  AND p.stage = NEW.stage AND p.scope = NEW.scope
                  AND (NEW.arm_id = p.arm_prefix OR NEW.arm_id LIKE p.arm_prefix || '@%')
                  AND NEW.max_hold_ms = p.max_hold_ms
                  AND (p.envelope_id IS NULL OR NEW.envelope_id = p.envelope_id)
                  AND (p.risk_hold_ms IS NULL OR NEW.risk_hold_ms = p.risk_hold_ms)
            );
        END;

        CREATE TRIGGER global_trial_runs_insert_guard BEFORE INSERT ON global_trial_runs
        BEGIN
            SELECT RAISE(ABORT, 'invalid run') WHERE NEW.state != 'RESERVED';
        END;

        CREATE TRIGGER global_trials_create_initial_run AFTER INSERT ON global_trials
        BEGIN
            INSERT INTO global_trial_runs (
                run_id, trial_id, is_continuation,
                study_id, experiment_id, arm_id, slot, envelope_id, max_hold_ms, risk_hold_ms,
                spec_sha256, wrapper_sha256, exit_sha256, stage, scope, admission_sha256,
                dataset_manifest_sha256, partition_plan_sha256, scenario_sha256, code_sha256,
                owner_auth_ref, created_at_ms, state, result_sha256, metrics_summary,
                access_granted_at_ms, access_principal, completed_at_ms, aborted_at_ms, abort_reason
            ) VALUES (
                NEW.initial_run_id, NEW.trial_id, 0,
                NEW.study_id, NEW.experiment_id, NEW.arm_id, NEW.slot, NEW.envelope_id,
                NEW.max_hold_ms, NEW.risk_hold_ms, NEW.spec_sha256, NEW.wrapper_sha256,
                NEW.exit_sha256, NEW.stage, NEW.scope, NEW.admission_sha256,
                NEW.dataset_manifest_sha256, NEW.partition_plan_sha256, NEW.scenario_sha256,
                NEW.code_sha256, NEW.owner_auth_ref, NEW.created_at_ms, NEW.state,
                NEW.result_sha256, NEW.metrics_summary, NEW.access_granted_at_ms,
                NEW.access_principal, NEW.completed_at_ms, NEW.aborted_at_ms, NEW.abort_reason
            );
        END;

        CREATE TRIGGER global_trial_runs_immutable_update BEFORE UPDATE ON global_trial_runs
        WHEN OLD.state IN ('COMPLETED','ABORTED_NO_ACCESS')
        BEGIN SELECT RAISE(ABORT, 'immutable terminal run'); END;

        CREATE TRIGGER global_trials_immutable_update BEFORE UPDATE ON global_trials
        WHEN OLD.state IN ('COMPLETED','ABORTED_NO_ACCESS')
        BEGIN SELECT RAISE(ABORT, 'immutable terminal trial'); END;

        CREATE TRIGGER global_trial_runs_sync_trial AFTER UPDATE ON global_trial_runs
        WHEN NEW.is_continuation = 0
        BEGIN
            UPDATE global_trials
            SET state = NEW.state, result_sha256 = NEW.result_sha256,
                metrics_summary = NEW.metrics_summary,
                access_granted_at_ms = NEW.access_granted_at_ms,
                access_principal = NEW.access_principal,
                completed_at_ms = NEW.completed_at_ms,
                aborted_at_ms = NEW.aborted_at_ms,
                abort_reason = NEW.abort_reason
            WHERE trial_id = NEW.trial_id AND initial_run_id = NEW.run_id;
        END;
        """
    )
    if drop_trigger is not None:
        conn.execute(f"DROP TRIGGER {drop_trigger}")
    conn.commit()
    conn.close()


def _canonical_policy_tuple() -> tuple[str, str, str, str, str, str, int, str, int]:
    c = CANONICAL_ML_PILOT01_SLOT_IDENTITY
    return (
        c.slot,
        c.study_id,
        c.experiment_id,
        c.stage,
        c.scope,
        c.arm_prefix,
        c.max_hold_ms,
        c.envelope_id,
        c.risk_hold_ms,
    )


def _make_5m_df(start_ms: int, n_bars: int, base_price: float = 100.0) -> pd.DataFrame:
    step = 5 * MINUTE
    open_ms = np.arange(n_bars, dtype="int64") * step + start_ms
    close_ms = open_ms + step
    return pd.DataFrame(
        {
            "open_ms": open_ms,
            "close_ms": close_ms,
            "available_ms": close_ms,
            "open": np.full(n_bars, base_price, dtype="float64"),
            "high": np.full(n_bars, base_price * 1.002, dtype="float64"),
            "low": np.full(n_bars, base_price * 0.998, dtype="float64"),
            "close": np.full(n_bars, base_price, dtype="float64"),
        }
    )


# ---------------------------------------------------------------------------
# P1-01 — Adversarial Inner-CV Preprocessing & Feature-Selection Isolation Tests
# ---------------------------------------------------------------------------


def test_p1_01_inner_cv_enet_relabeling_invariance_and_regression_against_global_prefit() -> None:
    df, y_cont, feat_names = _make_adversarial_outer_train(n=160)
    y_bin = (y_cont > 0.0).astype("float64")
    entries = df["next_eligible_5m_open_ms"].to_numpy(dtype="int64")
    ends = df["label_horizon_end_ms"].to_numpy(dtype="int64")
    weights = compute_inverse_concurrency_weights(entries, ends)

    # 1. Explicit regression check proving the OLD global-prefit bug WOULD leak chunk-3 labels!
    splits_raw = _inner_expanding_purged_splits(entries, ends, n_splits=3)
    assert len(splits_raw) == 3
    last_va = splits_raw[-1][1]

    y_cont_flipped_last = y_cont.copy()
    y_cont_flipped_last[last_va] = -y_cont_flipped_last[last_va]
    y_bin_flipped_last = (y_cont_flipped_last > 0.0).astype("float64")

    global_tf_orig = fit_fold_transformer(df, y_bin, weights, feat_names)
    global_tf_flip = fit_fold_transformer(df, y_bin_flipped_last, weights, feat_names)
    # Global prefit leaks inner-val labels into feature ranking/selection!
    assert global_tf_orig.selected_base_features != global_tf_flip.selected_base_features

    # 2. Fold-local inner CV: for EVERY split k, perturbing va_k labels AND va_k features
    #    cannot alter split k's transformer (feature ranking, medians, means, stds, missingness flags)!
    arts_orig = _build_fold_local_inner_splits(df, y_bin, entries, ends, feat_names, n_splits=3)
    for k, art_orig in enumerate(arts_orig):
        va_idx = np.asarray(art_orig.val_indices, dtype="int64")

        # Perturb ONLY labels in va_k (keeping features fixed) -> transformed X_val AND OOF logits MUST be identical
        y_bin_pert = y_bin.copy()
        y_bin_pert[va_idx] = 1.0 - y_bin_pert[va_idx]
        arts_label_pert = _build_fold_local_inner_splits(
            df, y_bin_pert, entries, ends, feat_names, n_splits=3
        )
        art_lp = arts_label_pert[k]
        assert art_lp.transformer == art_orig.transformer
        assert np.array_equal(art_lp.X_train, art_orig.X_train)
        assert np.array_equal(art_lp.X_val, art_orig.X_val)

        # Verify bit-for-bit identical OOF logits on va_k for every (l1_ratio, C) in frozen grid
        for l1_ratio in ENET_L1_RATIO_GRID:
            for c_reg in ENET_C_GRID:
                logits_orig, mask_orig, _, _ = _score_inner_cv_enet_config(
                    len(df), y_bin, weights, arts_orig, l1_ratio=l1_ratio, c_reg=c_reg
                )
                logits_pert, mask_pert, _, _ = _score_inner_cv_enet_config(
                    len(df), y_bin_pert, weights, arts_label_pert, l1_ratio=l1_ratio, c_reg=c_reg
                )
                assert np.array_equal(mask_orig, mask_pert)
                assert np.array_equal(logits_orig[va_idx], logits_pert[va_idx])

        # Perturb BOTH labels AND extreme feature/NaN values in va_k -> split k's fitted transformer MUST be identical
        df_feat_pert = df.copy()
        for f in feat_names:
            df_feat_pert.loc[va_idx, f] = 9999.0
        df_feat_pert.loc[va_idx[:5], "global_ls_log_ratio"] = np.nan
        arts_both_pert = _build_fold_local_inner_splits(
            df_feat_pert, y_bin_pert, entries, ends, feat_names, n_splits=3
        )
        assert arts_both_pert[k].transformer == art_orig.transformer

    # 3. End-to-end fit_enet_fold_model: flipping last inner-val fold labels leaves ALL 3 inner transformers identical
    m_orig = fit_enet_fold_model(df, y_cont, feat_names)
    m_flip = fit_enet_fold_model(df, y_cont_flipped_last, feat_names)
    assert m_orig.inner_cv_split_count == 3
    assert m_orig.inner_cv_fold_transformers == m_flip.inner_cv_fold_transformers
    # Final outer transformer is fit strictly on full outer-train (which DOES change when outer-train labels change)
    assert m_orig.transformer == global_tf_orig
    assert m_flip.transformer == global_tf_flip


def test_p1_01_inner_cv_ridge_relabeling_invariance_and_regression_against_global_prefit() -> None:
    df, y_cont, feat_names = _make_adversarial_outer_train(n=160, seed=99)
    entries = df["next_eligible_5m_open_ms"].to_numpy(dtype="int64")
    ends = df["label_horizon_end_ms"].to_numpy(dtype="int64")
    weights = compute_inverse_concurrency_weights(entries, ends)

    splits_raw = _inner_expanding_purged_splits(entries, ends, n_splits=3)
    assert len(splits_raw) == 3
    last_va = splits_raw[-1][1]

    y_cont_flipped_last = y_cont.copy()
    y_cont_flipped_last[last_va] = -10.0 * y_cont_flipped_last[last_va]

    # Regression proof: global prefit on full outer train WOULD change feature ranking when last_va labels flip
    global_tf_orig = fit_fold_transformer(df, y_cont, weights, feat_names)
    global_tf_flip = fit_fold_transformer(df, y_cont_flipped_last, weights, feat_names)
    assert global_tf_orig.selected_base_features != global_tf_flip.selected_base_features

    # Split-by-split isolation for Ridge across ALL splits and ALL alphas
    arts_orig = _build_fold_local_inner_splits(df, y_cont, entries, ends, feat_names, n_splits=3)
    for k, art_orig in enumerate(arts_orig):
        va_idx = np.asarray(art_orig.val_indices, dtype="int64")

        y_pert = y_cont.copy()
        y_pert[va_idx] = -25.0 * y_pert[va_idx] + 3.0
        arts_pert = _build_fold_local_inner_splits(df, y_pert, entries, ends, feat_names, n_splits=3)
        assert arts_pert[k].transformer == art_orig.transformer
        assert np.array_equal(arts_pert[k].X_val, art_orig.X_val)

        for alpha in RIDGE_ALPHA_GRID:
            ev_orig, mask_orig, _, _ = _score_inner_cv_ridge_config(
                len(df), y_cont, weights, arts_orig, alpha=alpha
            )
            ev_pert, mask_pert, _, _ = _score_inner_cv_ridge_config(
                len(df), y_pert, weights, arts_pert, alpha=alpha
            )
            assert np.array_equal(mask_orig, mask_pert)
            assert np.array_equal(ev_orig[va_idx], ev_pert[va_idx])

        # Also corrupt features & missingness in va_k -> split k's fitted transformer MUST stay identical
        df_pert = df.copy()
        for f in feat_names:
            df_pert.loc[va_idx, f] = -5000.0
        arts_feat_pert = _build_fold_local_inner_splits(
            df_pert, y_pert, entries, ends, feat_names, n_splits=3
        )
        assert arts_feat_pert[k].transformer == art_orig.transformer

    # End-to-end fit_ridge_fold_model: all 3 inner transformers are bit-for-bit invariant to last_va relabeling
    r_orig = fit_ridge_fold_model(df, y_cont, feat_names)
    r_flip = fit_ridge_fold_model(df, y_cont_flipped_last, feat_names)
    assert r_orig.inner_cv_split_count == 3
    assert r_orig.inner_cv_fold_transformers == r_flip.inner_cv_fold_transformers
    assert r_orig.transformer == global_tf_orig


def test_p1_01_oof_coverage_uniqueness_purge_boundaries_and_no_infold_fallback() -> None:
    df, y_cont, feat_names = _make_adversarial_outer_train(n=120, seed=77)
    entries = df["next_eligible_5m_open_ms"].to_numpy(dtype="int64")
    ends = df["label_horizon_end_ms"].to_numpy(dtype="int64")

    splits = _inner_expanding_purged_splits(entries, ends, n_splits=3)
    expected_oof_indices = sorted(int(i) for _, va_i in splits for i in va_i.tolist())
    # Verify purge boundaries and strict disjointness on every split
    for tr_i, va_i in splits:
        assert set(tr_i.tolist()).isdisjoint(va_i.tolist())
        val_start = int(np.min(entries[va_i]))
        assert np.all(entries[tr_i] <= val_start - PURGE_ENTRY_MS)
        assert np.all(ends[tr_i] <= val_start - MAX_HOLD_MS)

    for fitter in (fit_enet_fold_model, fit_ridge_fold_model):
        model = fitter(df, y_cont, feat_names)
        assert model.inner_cv_split_count == len(splits)
        assert model.inner_cv_oof_count == len(expected_oof_indices)
        assert list(model.inner_cv_oof_indices) == expected_oof_indices
        assert len(set(model.inner_cv_oof_indices)) == len(model.inner_cv_oof_indices)
        assert len(model.inner_cv_oof_predictions) == model.inner_cv_oof_count
        assert all(np.isfinite(v) for v in model.inner_cv_oof_predictions)

    # Zero in-fold prediction fallback: too few rows to build any purged inner split MUST fail closed!
    tiny_df = df.iloc[:8].copy()
    tiny_y = y_cont[:8].copy()
    with pytest.raises(ResearchError, match="genuine purged inner-CV OOF"):
        fit_enet_fold_model(tiny_df, tiny_y, feat_names)
    with pytest.raises(ResearchError, match="genuine purged inner-CV OOF"):
        fit_ridge_fold_model(tiny_df, tiny_y, feat_names)


def test_p1_01_outer_validation_zero_leakage() -> None:
    df_all, y_all, feat_names = _make_adversarial_outer_train(n=180, seed=314)
    tr_df = df_all.iloc[:120].copy().reset_index(drop=True)
    y_tr = y_all[:120].copy()
    va_a = df_all.iloc[120:].copy().reset_index(drop=True)
    va_b = va_a.copy()
    for f in feat_names:
        va_b[f] = 1e6

    for fitter in (fit_enet_fold_model, fit_ridge_fold_model):
        m1 = fitter(tr_df, y_tr, feat_names)
        m2 = fitter(tr_df, y_tr, feat_names)
        assert m1.transformer == m2.transformer
        assert m1.inner_cv_fold_transformers == m2.inner_cv_fold_transformers
        assert m1.intercept == m2.intercept
        assert np.array_equal(m1.coef, m2.coef)
        assert m1.tau_train == m2.tau_train
        ev_a1, _, _ = m1.predict(va_a)
        ev_a2, _, _ = m2.predict(va_a)
        assert np.array_equal(ev_a1, ev_a2)
        ev_b, _, _ = m1.predict(va_b)
        assert not np.array_equal(ev_a1, ev_b)


# ---------------------------------------------------------------------------
# P1-02 (R4) — Authentic Provenance, Fail-Closed Production Gate & Anti-Forgery Tests
# ---------------------------------------------------------------------------


def test_p1_02_r4_exact_sol_qa_exploit_forged_owner_ref_and_synthetic_ledger_fails_closed(
    tmp_path: Path,
) -> None:
    """Reproduce exact Sol WEB R3 exploit verbatim: MUST fail closed before minting or mutating."""
    assert OWNER_GRANT_VERIFIER_PROVISIONED is False

    # Step 1: Build canonical-looking synthetic ML-PILOT-01 SQLite ledger with all 17 triggers & canonical slot
    synthetic_ledger = tmp_path / "canonical_synthetic_ml02b.sqlite"
    _create_custom_synthetic_ledger(synthetic_ledger, policy_rows=[_canonical_policy_tuple()])
    before = validate_authoritative_ledger(synthetic_ledger, expected_sha256=None, expected_m_global=0)
    assert REQUIRED_LEDGER_TRIGGERS.issubset(before.triggers_present)

    # Step 2: Build default pilot identity digests with R3 code commit
    digests = build_pilot_identity_digests(
        code_commit_sha="79cea34adc8428bb8ac6456a1803852b610ebf89"
    )

    # Step 3: Sol's exact forged owner_auth_ref exploit MUST fail closed before any SQLite write!
    with pytest.raises(OwnerGrantVerificationError) as exc_exploit:
        reserve_and_mint_access_capability(
            synthetic_ledger,
            digests=digests,
            owner_auth_ref="OWNER-AUTH-FORGED-ML02B-QA-20261209",
        )
    assert exc_exploit.value.blocker_code == PRODUCTION_TRUST_ANCHOR_BLOCKER_CODE
    assert exc_exploit.value.blocker_report["disposition"] == "HOLD_BEFORE_OUTCOME"
    assert exc_exploit.value.blocker_report["outcomes_read"] == 0
    assert exc_exploit.value.blocker_report["trials_consumed"] == 0

    # Also test public default ML02B_OWNER_AUTH_REF, arbitrary/empty/placeholder strings, bool, None,
    # alternate caller-selected ledger path, AND a synthetically-signed grant envelope!
    anchor = SyntheticOwnerGrantTrustAnchor.create_ephemeral_for_tests()
    syn_grant = anchor.sign_synthetic_owner_grant(
        grant_id="SYNTH-CANNOT-MINT-PROD",
        owner_auth_ref=ML02B_OWNER_AUTH_REF,
        expected_prior_ledger_sha256=before.sha256,
        expected_m_global_before=0,
        digests=digests,
        valid_from_ms=BASE_MS,
        valid_until_ms=BASE_MS + DAY,
    )
    for bad_ref in (
        ML02B_OWNER_AUTH_REF,
        "OWNER-AUTH-FORGED-ML02B-QA-20261209",
        "TRIAL-33",
        "ACCESS_GRANTED",
        "",
        "   ",
        True,
        None,
    ):
        with pytest.raises(OwnerGrantVerificationError) as exc_mint:
            reserve_and_mint_access_capability(
                synthetic_ledger,
                digests=digests,
                owner_auth_ref=bad_ref,  # type: ignore[arg-type]
                owner_grant_envelope=syn_grant,
            )
        assert exc_mint.value.blocker_code == PRODUCTION_TRUST_ANCHOR_BLOCKER_CODE

        with pytest.raises(OwnerGrantVerificationError) as exc_res:
            reserve_and_grant_access(
                synthetic_ledger,
                digests=digests,
                owner_auth_ref=bad_ref,  # type: ignore[arg-type]
                grant_access=True,
                owner_grant_envelope=syn_grant,
            )
        assert exc_res.value.blocker_code == PRODUCTION_TRUST_ANCHOR_BLOCKER_CODE

    # Confirm synthetic ledger was NEVER mutated by any failed production mint/reserve call
    after = read_ledger_state(synthetic_ledger)
    assert after.sha256 == before.sha256
    assert after.m_global == 0
    assert after.trial_rows == 0
    assert after.triggers_present == before.triggers_present


def test_p1_02_r4_unexported_legacy_entry_and_all_real_boundaries_reject_synthetic_and_fake_caps(
    tmp_path: Path,
) -> None:
    # 1. execute_frozen_pilot_on_frames MUST NOT be exported anywhere
    assert not hasattr(empirical_pkg, "execute_frozen_pilot_on_frames")
    assert not hasattr(empirical_runner, "execute_frozen_pilot_on_frames")

    # 2. Mint a genuine isolated SyntheticLedgerAccessCapability on a temp synthetic ledger
    syn_ledger = tmp_path / "syn_cap_boundary.sqlite"
    _create_custom_synthetic_ledger(syn_ledger, policy_rows=[_canonical_policy_tuple()])
    snap = read_ledger_state(syn_ledger)
    digests = build_pilot_identity_digests(code_commit_sha="a" * 40)
    anchor = SyntheticOwnerGrantTrustAnchor.create_ephemeral_for_tests()
    grant = anchor.sign_synthetic_owner_grant(
        grant_id="SYNTH-GRANT-BOUNDARY-1",
        owner_auth_ref="SYNTH-OWNER-AUTH-1",
        expected_prior_ledger_sha256=snap.sha256,
        expected_m_global_before=0,
        digests=digests,
        valid_from_ms=BASE_MS,
        valid_until_ms=BASE_MS + DAY,
    )
    syn_cap = reserve_and_mint_synthetic_test_capability(
        syn_ledger,
        trust_anchor=anchor,
        signed_grant_envelope=grant,
        digests=digests,
        now_ms=BASE_MS + HOUR,
    )
    assert type(syn_cap) is SyntheticLedgerAccessCapability
    assert not isinstance(syn_cap, LedgerAccessCapability)

    # Production abort/finalize helpers also fail closed when production verifier is absent
    with pytest.raises(OwnerGrantVerificationError):
        abort_reserved_no_access(syn_ledger, receipt=syn_cap.receipt, abort_reason="TEST")
    with pytest.raises(OwnerGrantVerificationError):
        finalize_trial_completed(
            syn_ledger, receipt=syn_cap.receipt, result_sha256="f" * 64, metrics_summary={}
        )

    # 3. Real-source IndexedMarketSeries & ALL real empirical boundaries MUST reject syn_cap and every fake!
    real_series = IndexedMarketSeries.from_dataframes("BTCUSDT", _make_5m_df(BASE_MS, 300))
    evt = {
        "event_id": "VCR1:BTCUSDT:1704067200000:LONG",
        "symbol": "BTCUSDT",
        "direction": 1,
        "decision_ms": BASE_MS,
        "actionable_ms": BASE_MS,
        "next_eligible_5m_open_ms": BASE_MS,
        "atr_pct_14": 0.01,
    }

    # Build forged object.__new__(LedgerAccessCapability) (both blank and attribute-copied from syn_cap!)
    blank_prod = object.__new__(LedgerAccessCapability)
    copied_prod = object.__new__(LedgerAccessCapability)
    for slot_name in (
        "capability_id",
        "ledger_path",
        "prior_ledger_sha256",
        "ledger_sha256_at_grant",
        "receipt",
        "digests",
        "slot_identity",
        "grant_id",
        "grant_sha256",
        "verifier_key_fingerprint",
        "minted_at_ms",
        "_mac",
        "_mint_seal",
    ):
        object.__setattr__(copied_prod, slot_name, object.__getattribute__(syn_cap, slot_name))

    invalid_caps: list[Any] = [
        syn_cap,
        syn_cap.receipt,
        blank_prod,
        copied_prod,
        None,
        True,
        "ACCESS_GRANTED",
        ML02B_OWNER_AUTH_REF,
        "TRIAL-33",
        {"state": "ACCESS_GRANTED", "trial_id": "TRIAL-33"},
        SimpleNamespace(
            capability_id=syn_cap.capability_id,
            receipt=syn_cap.receipt,
            digests=digests,
            slot_identity=CANONICAL_ML_PILOT01_SLOT_IDENTITY,
        ),
    ]
    for bad_cap in invalid_caps:
        with pytest.raises(LedgerAccessCapabilityError):
            verify_access_capability(bad_cap, expected_digests=digests)
        with pytest.raises(LedgerAccessCapabilityError):
            replay_single_candidate(evt, real_series, access_capability=bad_cap, expected_digests=digests)
        with pytest.raises(LedgerAccessCapabilityError):
            build_daily_mtm_panel(
                [],
                {"BTCUSDT": real_series},
                access_capability=bad_cap,
                expected_digests=digests,
                start_ms=BASE_MS,
                end_ms=BASE_MS + DAY,
            )
        with pytest.raises(LedgerAccessCapabilityError):
            execute_frozen_pilot_with_capability(
                events_df=pd.DataFrame([evt]),
                series_by_symbol={"BTCUSDT": real_series},
                access_capability=bad_cap,
                expected_digests=digests,
            )
        with pytest.raises(LedgerAccessCapabilityError):
            empirical_runner._load_real_events_and_series(
                feature_store_root="/nonexistent",
                data03_inventory_path="/nonexistent",
                access_capability=bad_cap,
                expected_digests=digests,
            )
        with pytest.raises(LedgerAccessCapabilityError):
            empirical_runner._execute_frozen_pilot_core(
                auth=bad_cap,
                events_df=pd.DataFrame([evt]),
                series_by_symbol={"BTCUSDT": real_series},
            )
        with pytest.raises(LedgerAccessCapabilityError):
            empirical_replay._replay_single_candidate_impl(
                evt, real_series, access_capability=bad_cap, expected_digests=digests
            )
        with pytest.raises(LedgerAccessCapabilityError):
            empirical_replay._build_daily_mtm_panel_impl(
                [],
                {"BTCUSDT": real_series},
                start_ms=BASE_MS,
                end_ms=BASE_MS + DAY,
                access_capability=bad_cap,
                expected_digests=digests,
            )


def test_p1_02_r4_copy_deepcopy_pickle_object_new_and_subclass_forgeries_fail_closed(
    tmp_path: Path,
) -> None:
    digests = build_pilot_identity_digests(code_commit_sha="b" * 40)

    # 1. Direct instantiation and subclassing of production & synthetic capability classes fail closed
    with pytest.raises(LedgerAccessCapabilityError, match="cannot be directly instantiated"):
        LedgerAccessCapability(
            capability_id="fake",
            ledger_path="/tmp/fake.sqlite",
            prior_ledger_sha256="0" * 64,
            ledger_sha256_at_grant="0" * 64,
            receipt=SimpleNamespace(state="ACCESS_GRANTED"),  # type: ignore[arg-type]
            digests=digests,
            slot_identity=CANONICAL_ML_PILOT01_SLOT_IDENTITY,
            grant_id="g",
            grant_sha256="0" * 64,
            verifier_key_fingerprint="0" * 64,
            minted_at_ms=BASE_MS,
            mac="deadbeef",
        )
    with pytest.raises(TypeError, match="cannot be subclassed"):
        type("ForgedProdCap", (LedgerAccessCapability,), {})
    with pytest.raises(TypeError, match="cannot be subclassed"):
        type("ForgedSynCap", (SyntheticLedgerAccessCapability,), {})
    with pytest.raises(TypeError, match="cannot be subclassed"):
        type("ForgedAnchor", (SyntheticOwnerGrantTrustAnchor,), {})
    with pytest.raises(TypeError, match="cannot be subclassed"):
        type("ForgedExecAuth", (empirical_runner._ExecutionAuthorization,), {})

    # 2. Mint valid SyntheticLedgerAccessCapability and verify copy/deepcopy/pickle/mutation/object.__new__ fail
    syn_ledger = tmp_path / "anti_forgery.sqlite"
    _create_custom_synthetic_ledger(syn_ledger, policy_rows=[_canonical_policy_tuple()])
    snap = read_ledger_state(syn_ledger)
    anchor = SyntheticOwnerGrantTrustAnchor.create_ephemeral_for_tests()
    grant = anchor.sign_synthetic_owner_grant(
        grant_id="SYNTH-GRANT-FORGE-TEST",
        owner_auth_ref="SYNTH-OWNER-AUTH-FORGE",
        expected_prior_ledger_sha256=snap.sha256,
        expected_m_global_before=0,
        digests=digests,
        valid_from_ms=BASE_MS,
        valid_until_ms=BASE_MS + DAY,
    )
    syn_cap = reserve_and_mint_synthetic_test_capability(
        syn_ledger,
        trust_anchor=anchor,
        signed_grant_envelope=grant,
        digests=digests,
        now_ms=BASE_MS + HOUR,
    )

    with pytest.raises(AttributeError):
        syn_cap.ledger_sha256_at_grant = "f" * 64  # type: ignore[misc]
    with pytest.raises(LedgerAccessCapabilityError, match="copied"):
        copy.copy(syn_cap)
    with pytest.raises(LedgerAccessCapabilityError, match="deep-copied"):
        copy.deepcopy(syn_cap)
    with pytest.raises(LedgerAccessCapabilityError, match="pickled"):
        pickle.dumps(syn_cap)

    # object.__new__(SyntheticLedgerAccessCapability) even with EVERY slot copied MUST fail object-identity check!
    blank_syn = object.__new__(SyntheticLedgerAccessCapability)
    with pytest.raises(LedgerAccessCapabilityError, match="Malformed|uninitialized"):
        verify_synthetic_test_capability(blank_syn, trust_anchor=anchor, expected_digests=digests)

    cloned_syn = object.__new__(SyntheticLedgerAccessCapability)
    for slot_name in (
        "capability_id",
        "ledger_path",
        "prior_ledger_sha256",
        "ledger_sha256_at_grant",
        "receipt",
        "digests",
        "slot_identity",
        "grant_id",
        "grant_sha256",
        "verifier_key_fingerprint",
        "minted_at_ms",
        "_mac",
        "_mint_seal",
    ):
        object.__setattr__(cloned_syn, slot_name, object.__getattribute__(syn_cap, slot_name))
    with pytest.raises(LedgerAccessCapabilityError, match="object identity"):
        verify_synthetic_test_capability(cloned_syn, trust_anchor=anchor, expected_digests=digests)

    # Also defeat object.__new__ + copy/pickle on SyntheticMarketSeries, SyntheticEventFrame, _ExecutionAuthorization
    forged_series = object.__new__(SyntheticMarketSeries)
    with pytest.raises(ResearchError, match="Malformed|uninitialized"):
        replay_synthetic_candidate(
            {
                "event_id": "SYNTH:BTCUSDT:1:LONG",
                "symbol": "BTCUSDT",
                "direction": 1,
                "decision_ms": BASE_MS,
                "actionable_ms": BASE_MS,
                "next_eligible_5m_open_ms": BASE_MS,
                "atr_pct_14": 0.01,
            },
            forged_series,
        )
    forged_frame = object.__new__(SyntheticEventFrame)
    real_df = _make_5m_df(BASE_MS, 300)
    real_syn_series = build_synthetic_market_series(
        "BTCUSDT",
        open_ms=real_df["open_ms"].to_numpy(),
        close_ms=real_df["close_ms"].to_numpy(),
        open_px=real_df["open"].to_numpy(),
        high_px=real_df["high"].to_numpy(),
        low_px=real_df["low"].to_numpy(),
        close_px=real_df["close"].to_numpy(),
    )
    with pytest.raises(ResearchError, match="copied"):
        copy.copy(real_syn_series)
    with pytest.raises(ResearchError, match="pickled"):
        pickle.dumps(real_syn_series)
    with pytest.raises(ResearchError, match="Malformed|uninitialized"):
        execute_synthetic_pilot_for_tests(
            synthetic_events=forged_frame,
            synthetic_series_by_symbol={"BTCUSDT": real_syn_series},
            folds=(FoldSpec("F1", BASE_MS, BASE_MS + DAY, BASE_MS + DAY, BASE_MS + 2 * DAY, False),),
        )
    forged_auth = object.__new__(empirical_runner._ExecutionAuthorization)
    object.__setattr__(forged_auth, "mode", "EMPIRICAL")
    object.__setattr__(forged_auth, "_token", empirical_runner._EXECUTION_AUTH_TOKEN)
    with pytest.raises(LedgerAccessCapabilityError, match="forged/copied"):
        empirical_runner._execute_frozen_pilot_core(
            auth=forged_auth,
            events_df=pd.DataFrame([{"event_id": "VCR1:BTCUSDT:1:LONG", "global_eligible": True}]),
            series_by_symbol={"BTCUSDT": IndexedMarketSeries.from_dataframes("BTCUSDT", real_df)},
        )


def test_p1_02_r4_grant_lifecycle_revoked_consumed_expired_wrong_key_pins_stale_and_substituted(
    tmp_path: Path,
) -> None:
    """Exercise full cryptographic Owner Grant + live ledger provenance checks on isolated synthetic anchor."""
    digests = build_pilot_identity_digests(code_commit_sha="1" * 40)
    wrong_digests = build_pilot_identity_digests(code_commit_sha="2" * 40)
    anchor = SyntheticOwnerGrantTrustAnchor.create_ephemeral_for_tests()
    untrusted_anchor = SyntheticOwnerGrantTrustAnchor.create_ephemeral_for_tests()

    # 1. Synthetic helper MUST refuse authoritative workspace/evidence paths before touching SQLite
    with pytest.raises(ResearchError, match="refuses authoritative"):
        reserve_and_mint_synthetic_test_capability(
            "/root/workspace/quant/evidence/PKG-V15-S02-V2-ATR-FLOOR-TRIAL32-EMPIRICAL-20261208/"
            "trial_ledger_v2_after_trial32.sqlite",
            trust_anchor=anchor,
            signed_grant_envelope=b"unused",
            digests=digests,
            now_ms=BASE_MS + HOUR,
        )

    ledger = tmp_path / "grant_lifecycle.sqlite"
    _create_custom_synthetic_ledger(ledger, policy_rows=[_canonical_policy_tuple()])
    backup_before = tmp_path / "grant_lifecycle_before.sqlite"
    shutil.copy2(ledger, backup_before)
    before = read_ledger_state(ledger)

    # 2. Untrusted Ed25519 signer MUST fail closed
    untrusted_grant = untrusted_anchor.sign_synthetic_owner_grant(
        grant_id="G-UNTRUSTED",
        owner_auth_ref="SYNTH-AUTH",
        expected_prior_ledger_sha256=before.sha256,
        expected_m_global_before=0,
        digests=digests,
        valid_from_ms=BASE_MS,
        valid_until_ms=BASE_MS + DAY,
    )
    with pytest.raises(OwnerGrantVerificationError) as exc_sig:
        reserve_and_mint_synthetic_test_capability(
            ledger, trust_anchor=anchor, signed_grant_envelope=untrusted_grant,
            digests=digests, now_ms=BASE_MS + HOUR,
        )
    assert exc_sig.value.blocker_code == "OWNER_GRANT_INVALID_SIGNATURE"

    # 3. Expired & not-yet-valid grant MUST fail closed
    valid_grant = anchor.sign_synthetic_owner_grant(
        grant_id="G-VALID-1",
        owner_auth_ref="SYNTH-AUTH-1",
        expected_prior_ledger_sha256=before.sha256,
        expected_m_global_before=0,
        digests=digests,
        valid_from_ms=BASE_MS,
        valid_until_ms=BASE_MS + 2 * HOUR,
    )
    with pytest.raises(OwnerGrantVerificationError) as exc_early:
        reserve_and_mint_synthetic_test_capability(
            ledger, trust_anchor=anchor, signed_grant_envelope=valid_grant,
            digests=digests, now_ms=BASE_MS - 1,
        )
    assert exc_early.value.blocker_code == "OWNER_GRANT_EXPIRED_OR_NOT_YET_VALID"
    with pytest.raises(OwnerGrantVerificationError) as exc_exp:
        reserve_and_mint_synthetic_test_capability(
            ledger, trust_anchor=anchor, signed_grant_envelope=valid_grant,
            digests=digests, now_ms=BASE_MS + 2 * HOUR,
        )
    assert exc_exp.value.blocker_code == "OWNER_GRANT_EXPIRED_OR_NOT_YET_VALID"

    # 4. Revoked grant before minting MUST fail closed
    revoked_grant = anchor.sign_synthetic_owner_grant(
        grant_id="G-REVOKED-PRE",
        owner_auth_ref="SYNTH-AUTH-REV",
        expected_prior_ledger_sha256=before.sha256,
        expected_m_global_before=0,
        digests=digests,
        valid_from_ms=BASE_MS,
        valid_until_ms=BASE_MS + DAY,
    )
    anchor.revoke_grant("G-REVOKED-PRE")
    with pytest.raises(OwnerGrantVerificationError) as exc_rev:
        reserve_and_mint_synthetic_test_capability(
            ledger, trust_anchor=anchor, signed_grant_envelope=revoked_grant,
            digests=digests, now_ms=BASE_MS + HOUR,
        )
    assert exc_rev.value.blocker_code == "OWNER_GRANT_REVOKED"

    # 5. Mismatched protocol pins (commit/spec/dataset/admission) or prior ledger SHA MUST fail closed
    with pytest.raises(OwnerGrantVerificationError) as exc_dig:
        reserve_and_mint_synthetic_test_capability(
            ledger, trust_anchor=anchor, signed_grant_envelope=valid_grant,
            digests=wrong_digests, now_ms=BASE_MS + HOUR,
        )
    assert exc_dig.value.blocker_code == "OWNER_GRANT_DIGEST_MISMATCH"

    wrong_prior_grant = anchor.sign_synthetic_owner_grant(
        grant_id="G-WRONG-PRIOR",
        owner_auth_ref="SYNTH-AUTH-PRIOR",
        expected_prior_ledger_sha256="f" * 64,
        expected_m_global_before=0,
        digests=digests,
        valid_from_ms=BASE_MS,
        valid_until_ms=BASE_MS + DAY,
    )
    with pytest.raises(OwnerGrantVerificationError) as exc_prior:
        reserve_and_mint_synthetic_test_capability(
            ledger, trust_anchor=anchor, signed_grant_envelope=wrong_prior_grant,
            digests=digests, now_ms=BASE_MS + HOUR,
        )
    assert exc_prior.value.blocker_code == "OWNER_GRANT_PRIOR_LEDGER_MISMATCH"

    # 6. Mint succeeds with valid grant; single-use grant CANNOT be reused (consumed) on a second ledger!
    syn_cap = reserve_and_mint_synthetic_test_capability(
        ledger, trust_anchor=anchor, signed_grant_envelope=valid_grant,
        digests=digests, now_ms=BASE_MS + HOUR,
    )
    assert verify_synthetic_test_capability(
        syn_cap,
        trust_anchor=anchor,
        signed_grant_envelope=valid_grant,
        expected_digests=digests,
        now_ms=BASE_MS + HOUR,
    ) is syn_cap

    ledger_second = tmp_path / "grant_second_use.sqlite"
    shutil.copy2(backup_before, ledger_second)
    with pytest.raises(OwnerGrantVerificationError) as exc_used:
        reserve_and_mint_synthetic_test_capability(
            ledger_second, trust_anchor=anchor, signed_grant_envelope=valid_grant,
            digests=digests, now_ms=BASE_MS + HOUR,
        )
    assert exc_used.value.blocker_code == "OWNER_GRANT_ALREADY_CONSUMED"

    # 7. Verification rejects wrong digests, wrong trust anchor, stale/substituted ledger, expired grant
    with pytest.raises(LedgerAccessCapabilityError, match="digests"):
        verify_synthetic_test_capability(syn_cap, trust_anchor=anchor, expected_digests=wrong_digests)
    with pytest.raises(OwnerGrantVerificationError) as exc_anch:
        verify_synthetic_test_capability(syn_cap, trust_anchor=untrusted_anchor, expected_digests=digests)
    assert exc_anch.value.blocker_code == "OWNER_GRANT_ANCHOR_MISMATCH"
    with pytest.raises(OwnerGrantVerificationError) as exc_exp_verify:
        verify_synthetic_test_capability(
            syn_cap,
            trust_anchor=anchor,
            signed_grant_envelope=valid_grant,
            expected_digests=digests,
            now_ms=BASE_MS + 3 * HOUR,
        )
    assert exc_exp_verify.value.blocker_code == "OWNER_GRANT_EXPIRED_OR_NOT_YET_VALID"

    # Substituted/reverted ledger snapshot on disk MUST fail closed
    granted_backup = tmp_path / "grant_lifecycle_granted.sqlite"
    shutil.copy2(ledger, granted_backup)
    shutil.copy2(backup_before, ledger)
    with pytest.raises(LedgerAccessCapabilityError, match="stale|mismatch|Live ledger"):
        verify_synthetic_test_capability(syn_cap, trust_anchor=anchor, expected_digests=digests)
    shutil.copy2(granted_backup, ledger)

    # Revoking grant AFTER minting MUST fail closed on verify
    anchor.revoke_grant("G-VALID-1")
    with pytest.raises(OwnerGrantVerificationError) as exc_rev_post:
        verify_synthetic_test_capability(syn_cap, trust_anchor=anchor, expected_digests=digests)
    assert exc_rev_post.value.blocker_code == "OWNER_GRANT_REVOKED"

    # Finalizing -> COMPLETED MUST revoke & invalidate capability
    ledger_done = tmp_path / "grant_completed.sqlite"
    _create_custom_synthetic_ledger(ledger_done, policy_rows=[_canonical_policy_tuple()])
    snap_done = read_ledger_state(ledger_done)
    grant_done = anchor.sign_synthetic_owner_grant(
        grant_id="G-DONE-1",
        owner_auth_ref="SYNTH-AUTH-DONE",
        expected_prior_ledger_sha256=snap_done.sha256,
        expected_m_global_before=0,
        digests=digests,
        valid_from_ms=BASE_MS,
        valid_until_ms=BASE_MS + DAY,
    )
    cap_done = reserve_and_mint_synthetic_test_capability(
        ledger_done, trust_anchor=anchor, signed_grant_envelope=grant_done,
        digests=digests, now_ms=BASE_MS + HOUR,
    )
    finalize_synthetic_trial_completed_for_tests(
        ledger_done,
        receipt=cap_done.receipt,
        result_sha256="9" * 64,
        metrics_summary={"disposition": "FAIL_NO_STRATEGY_CHANGE"},
    )
    with pytest.raises(LedgerAccessCapabilityError, match="revoked|finalized"):
        verify_synthetic_test_capability(cap_done, trust_anchor=anchor, expected_digests=digests)

    # 8. Missing ANY of the 17 authoritative triggers MUST fail closed
    ledger_missing_trig = tmp_path / "missing_trigger.sqlite"
    _create_custom_synthetic_ledger(
        ledger_missing_trig,
        policy_rows=[_canonical_policy_tuple()],
        drop_trigger="stage2a_receipts_no_DELETE",
    )
    with pytest.raises(ResearchError, match="missing required immutability triggers"):
        validate_authoritative_ledger(ledger_missing_trig, expected_sha256=None, expected_m_global=None)
    with pytest.raises(ResearchError, match="missing required immutability triggers"):
        reserve_and_mint_synthetic_test_capability(
            ledger_missing_trig, trust_anchor=anchor, signed_grant_envelope=grant_done,
            digests=digests, now_ms=BASE_MS + HOUR,
        )

    # 9. RESERVED-only state cannot be used as capability; abort cleanly transitions to ABORTED_NO_ACCESS
    ledger_res = tmp_path / "reserved_only.sqlite"
    _create_custom_synthetic_ledger(ledger_res, policy_rows=[_canonical_policy_tuple()])
    snap_res = read_ledger_state(ledger_res)
    grant_res = anchor.sign_synthetic_owner_grant(
        grant_id="G-RES-ONLY",
        owner_auth_ref="SYNTH-AUTH-RES",
        expected_prior_ledger_sha256=snap_res.sha256,
        expected_m_global_before=0,
        digests=digests,
        valid_from_ms=BASE_MS,
        valid_until_ms=BASE_MS + DAY,
    )
    res_receipt, _ = reserve_synthetic_ledger_transition_for_tests(
        ledger_res, trust_anchor=anchor, signed_grant_envelope=grant_res,
        digests=digests, now_ms=BASE_MS + HOUR, grant_access=False,
    )
    assert res_receipt.state == "RESERVED"
    with pytest.raises(LedgerAccessCapabilityError):
        verify_synthetic_test_capability(res_receipt, trust_anchor=anchor, expected_digests=digests)
    abort_synthetic_reserved_no_access_for_tests(
        ledger_res, receipt=res_receipt, abort_reason="TEST_NO_GRANT"
    )

    # 10. Duplicate/ambiguous slot fails closed during capability minting
    ledger_dup = tmp_path / "dup_slot_mint.sqlite"
    dup_extra = (
        "ML-PILOT-01", "ML-PILOT-01", "VOL_COMPRESSION_RELEASE_POOL_V1",
        "STAGE_2B_PROSPECTIVE", "EXPOSED_DEV_PURGED_CV", "A4_PRIMARY_WITH_PARTIAL_A3B",
        MAX_HOLD_MS, "EXIT_A_FIXED_TB_24H", MAX_HOLD_MS,
    )
    _create_custom_synthetic_ledger(ledger_dup, policy_rows=[_canonical_policy_tuple(), dup_extra])
    snap_dup = read_ledger_state(ledger_dup)
    grant_dup = anchor.sign_synthetic_owner_grant(
        grant_id="G-DUP-SLOT",
        owner_auth_ref="SYNTH-AUTH-DUP",
        expected_prior_ledger_sha256=snap_dup.sha256,
        expected_m_global_before=0,
        digests=digests,
        valid_from_ms=BASE_MS,
        valid_until_ms=BASE_MS + DAY,
    )
    with pytest.raises(LedgerSlotPolicyBlockerError) as exc_dup:
        reserve_and_mint_synthetic_test_capability(
            ledger_dup, trust_anchor=anchor, signed_grant_envelope=grant_dup,
            digests=digests, now_ms=BASE_MS + HOUR,
        )
    assert exc_dup.value.blocker_report["blocker_code"] == "AMBIGUOUS_OR_DUPLICATE_ML_PILOT_01_SLOT"

    # 11. Substituted ledger with a different trial/run committed at the same path fails closed
    ledger_sub_a = tmp_path / "sub_a.sqlite"
    ledger_sub_b = tmp_path / "sub_b.sqlite"
    _create_custom_synthetic_ledger(ledger_sub_a, policy_rows=[_canonical_policy_tuple()])
    shutil.copy2(ledger_sub_a, ledger_sub_b)
    snap_sub = read_ledger_state(ledger_sub_a)
    grant_sub_a = anchor.sign_synthetic_owner_grant(
        grant_id="G-SUB-A",
        owner_auth_ref="SYNTH-AUTH-SUB-A",
        expected_prior_ledger_sha256=snap_sub.sha256,
        expected_m_global_before=0,
        digests=digests,
        valid_from_ms=BASE_MS,
        valid_until_ms=BASE_MS + DAY,
    )
    grant_sub_b = anchor.sign_synthetic_owner_grant(
        grant_id="G-SUB-B",
        owner_auth_ref="SYNTH-AUTH-SUB-B",
        expected_prior_ledger_sha256=snap_sub.sha256,
        expected_m_global_before=0,
        digests=digests,
        valid_from_ms=BASE_MS,
        valid_until_ms=BASE_MS + DAY,
    )
    cap_sub_a = reserve_and_mint_synthetic_test_capability(
        ledger_sub_a, trust_anchor=anchor, signed_grant_envelope=grant_sub_a,
        digests=digests, now_ms=BASE_MS + HOUR,
    )
    reserve_and_mint_synthetic_test_capability(
        ledger_sub_b, trust_anchor=anchor, signed_grant_envelope=grant_sub_b,
        digests=digests, now_ms=BASE_MS + HOUR + 1000,
    )
    # Substitute ledger B (different trial/run & SHA-256) into ledger A's path -> MUST fail closed!
    shutil.copy2(ledger_sub_b, ledger_sub_a)
    with pytest.raises(LedgerAccessCapabilityError, match="Live ledger|stale|mismatch"):
        verify_synthetic_test_capability(cap_sub_a, trust_anchor=anchor, expected_digests=digests)


def test_p1_02_r4_isolated_synthetic_pilot_works_only_via_synthetic_interfaces_and_rejects_real_sources(
    tmp_path: Path,
) -> None:
    real_df = _make_5m_df(BASE_MS, 300)
    real_series = IndexedMarketSeries.from_dataframes("BTCUSDT", real_df)
    syn_series = build_synthetic_market_series(
        "BTCUSDT",
        open_ms=real_df["open_ms"].to_numpy(),
        close_ms=real_df["close_ms"].to_numpy(),
        open_px=real_df["open"].to_numpy(),
        high_px=real_df["high"].to_numpy(),
        low_px=real_df["low"].to_numpy(),
        close_px=real_df["close"].to_numpy(),
    )

    # 1. SyntheticMarketSeries cannot be instantiated directly or subclassed
    with pytest.raises(ResearchError, match="build_synthetic_market_series"):
        SyntheticMarketSeries(
            symbol="BTCUSDT",
            open_ms=np.array([BASE_MS]),
            close_ms=np.array([BASE_MS + 5 * MINUTE]),
            open_px=np.array([100.0]),
            high_px=np.array([101.0]),
            low_px=np.array([99.0]),
            close_px=np.array([100.0]),
            mark_close_ms=np.empty(0, dtype="int64"),
            mark_close_px=np.empty(0, dtype="float64"),
            funding_time_ms=np.empty(0, dtype="int64"),
            funding_rate=np.empty(0, dtype="float64"),
        )
    with pytest.raises(TypeError, match="cannot be subclassed"):
        type("BadSynSeries", (SyntheticMarketSeries,), {})

    # 2. build_synthetic_market_series rejects DataFrame, Series, IndexedMarketSeries, Path, str, readers
    for bad_input in (
        real_df,
        real_df["open_ms"],
        real_series,
        Path("/tmp/some.parquet"),
        "/tmp/some.parquet",
        SimpleNamespace(store_root="/root/workspace/quant/data/active/hybrid_ml_features/v2"),
    ):
        with pytest.raises(ResearchError, match="rejects"):
            build_synthetic_market_series(
                "BTCUSDT",
                open_ms=bad_input,  # type: ignore[arg-type]
                close_ms=real_df["close_ms"].to_numpy(),
                open_px=real_df["open"].to_numpy(),
                high_px=real_df["high"].to_numpy(),
                low_px=real_df["low"].to_numpy(),
                close_px=real_df["close"].to_numpy(),
            )

    # 3. replay_synthetic_candidate rejects real IndexedMarketSeries AND real VCR1:* event IDs
    syn_evt = {
        "event_id": "SYNTH:BTCUSDT:1:LONG",
        "symbol": "BTCUSDT",
        "direction": 1,
        "decision_ms": BASE_MS,
        "actionable_ms": BASE_MS,
        "next_eligible_5m_open_ms": BASE_MS,
        "atr_pct_14": 0.01,
    }
    real_evt = {**syn_evt, "event_id": "VCR1:BTCUSDT:1704067200000:LONG"}
    with pytest.raises(ResearchError, match="rejects real or non-synthetic"):
        replay_synthetic_candidate(syn_evt, real_series)  # type: ignore[arg-type]
    with pytest.raises(ResearchError, match="rejects non-synthetic or real-manifest event_id"):
        replay_synthetic_candidate(real_evt, syn_series)

    # 4. build_synthetic_daily_mtm_panel rejects real IndexedMarketSeries
    syn_trade = replay_synthetic_candidate(syn_evt, syn_series)
    with pytest.raises(ResearchError, match="rejects real or non-synthetic"):
        build_synthetic_daily_mtm_panel(
            [syn_trade],
            {"BTCUSDT": real_series},  # type: ignore[dict-item]
            start_ms=BASE_MS,
            end_ms=BASE_MS + DAY,
        )

    # 5. build_synthetic_event_frame & execute_synthetic_pilot_for_tests reject real objects/VCR1/attrs
    with pytest.raises(ResearchError, match="rejects"):
        build_synthetic_event_frame(Path("/tmp/candidate_event_manifest.csv"))  # type: ignore[arg-type]
    with pytest.raises(ResearchError, match="rejects"):
        build_synthetic_event_frame(SimpleNamespace(store_root="/tmp"))  # type: ignore[arg-type]
    with pytest.raises(ResearchError, match="rejects non-synthetic or real-manifest event_id"):
        build_synthetic_event_frame([real_evt])

    df_with_attrs = pd.DataFrame([syn_evt])
    df_with_attrs.attrs["source_path"] = "/root/workspace/quant/data/active/file.parquet"
    with pytest.raises(ResearchError, match="attrs metadata"):
        build_synthetic_event_frame(df_with_attrs)

    with pytest.raises(ResearchError, match="build_synthetic_event_frame"):
        SyntheticEventFrame(pd.DataFrame([syn_evt]))

    syn_frame = build_synthetic_event_frame([syn_evt])
    with pytest.raises(ResearchError, match="SyntheticEventFrame"):
        execute_synthetic_pilot_for_tests(
            synthetic_events=pd.DataFrame([syn_evt]),  # type: ignore[arg-type]
            synthetic_series_by_symbol={"BTCUSDT": syn_series},
            folds=(FoldSpec("F1", BASE_MS, BASE_MS + DAY, BASE_MS + DAY, BASE_MS + 2 * DAY, False),),
        )
    with pytest.raises(ResearchError, match="rejects real or non-synthetic"):
        execute_synthetic_pilot_for_tests(
            synthetic_events=syn_frame,
            synthetic_series_by_symbol={"BTCUSDT": real_series},  # type: ignore[dict-item]
            folds=(FoldSpec("F1", BASE_MS, BASE_MS + DAY, BASE_MS + DAY, BASE_MS + 2 * DAY, False),),
        )

    # 6. End-to-end isolated synthetic pilot succeeds with verified SyntheticLedgerAccessCapability
    ledger = tmp_path / "syn_e2e_pilot.sqlite"
    _create_custom_synthetic_ledger(ledger, policy_rows=[_canonical_policy_tuple()])
    snap = read_ledger_state(ledger)
    digests = build_pilot_identity_digests(code_commit_sha="5" * 40)
    anchor = SyntheticOwnerGrantTrustAnchor.create_ephemeral_for_tests()
    grant = anchor.sign_synthetic_owner_grant(
        grant_id="SYNTH-E2E-1",
        owner_auth_ref="SYNTH-E2E-AUTH",
        expected_prior_ledger_sha256=snap.sha256,
        expected_m_global_before=0,
        digests=digests,
        valid_from_ms=BASE_MS,
        valid_until_ms=BASE_MS + DAY,
    )
    syn_cap = reserve_and_mint_synthetic_test_capability(
        ledger, trust_anchor=anchor, signed_grant_envelope=grant,
        digests=digests, now_ms=BASE_MS + HOUR,
    )

    rng = np.random.default_rng(777)
    n_days = 100
    n_bars = n_days * 288
    syn_series_map: dict[str, SyntheticMarketSeries] = {}
    for sym, base_px in (("BTCUSDT", 50000.0), ("ETHUSDT", 3000.0), ("SOLUSDT", 100.0)):
        px = base_px * np.exp(np.cumsum(rng.normal(0.0, 0.0006, n_bars)))
        step = 5 * MINUTE
        open_ms = np.arange(n_bars, dtype="int64") * step + BASE_MS
        close_ms = open_ms + step
        syn_series_map[sym] = build_synthetic_market_series(
            sym,
            open_ms=open_ms,
            close_ms=close_ms,
            open_px=px,
            high_px=px * 1.003,
            low_px=px * 0.997,
            close_px=px,
        )

    folds = (
        FoldSpec("F1", BASE_MS, BASE_MS + 60 * DAY, BASE_MS + 60 * DAY, BASE_MS + 100 * DAY, False),
    )
    rows = []
    for day_i in range(2, n_days - 2):
        for s_idx, sym in enumerate(("BTCUSDT", "ETHUSDT", "SOLUSDT")):
            t_ms = BASE_MS + day_i * DAY + s_idx * 4 * HOUR
            direction = 1 if (day_i + s_idx) % 2 == 0 else -1
            f = folds[0]
            rows.append(
                {
                    "event_id": f"SYNTH:{sym}:{t_ms}:{'LONG' if direction == 1 else 'SHORT'}",
                    "symbol": sym,
                    "side": "LONG" if direction == 1 else "SHORT",
                    "direction": direction,
                    "decision_ms": t_ms,
                    "actionable_ms": t_ms,
                    "next_eligible_5m_open_ms": t_ms,
                    "label_horizon_end_ms": t_ms + DAY,
                    "global_eligible": True,
                    "val_fold_assigned": "F1" if f.val_start_ms <= t_ms < f.val_end_ms else None,
                    "atr_pct_14": 0.01,
                    "log_return_1": float(rng.normal(0.004 * direction, 0.01)),
                    "taker_buy_imbalance": float(rng.normal(0.1 * direction, 0.3)),
                    "rel_quote_volume_20": float(rng.uniform(0.8, 2.2)),
                    "crowding_overlay_score": float(rng.normal(0.0, 1.0)),
                    "regime_state_code": int(day_i % 3),
                    "train_F1": (
                        f.train_start_ms <= t_ms < f.train_end_ms
                        and t_ms <= f.train_eligible_end_entry_ms
                        and (t_ms + DAY) <= f.train_eligible_end_horizon_ms
                    ),
                    "val_F1": f.val_start_ms <= t_ms < f.val_end_ms and (t_ms + DAY) <= f.val_end_ms,
                }
            )

    out = execute_synthetic_pilot_for_tests(
        synthetic_events=build_synthetic_event_frame(rows),
        synthetic_series_by_symbol=syn_series_map,
        synthetic_capability=syn_cap,
        synthetic_trust_anchor=anchor,
        expected_digests=digests,
        folds=folds,
        run_diagnostics=False,
    )
    assert out["primary_scenarios"]["S1_BASE"]["m_primary"] == syn_cap.receipt.m_global_after == 1
    assert out["primary_scenarios"]["S1_BASE"]["mtm_conservation_passed"] is True


# ---------------------------------------------------------------------------
# P1-03 — Exact Full-Schema Selectable-Slot Identity Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "case_name,mutated_row",
    [
        (
            "wrong_slot",
            (
                "ML-PILOT01-SLOT-01", "ML-PILOT-01", "VOL_COMPRESSION_RELEASE_POOL_V1",
                "STAGE_2A_DEV_WF", "EXPOSED_DEV_PURGED_CV", "A4_PRIMARY_WITH_PARTIAL_A3B",
                MAX_HOLD_MS, "EXIT_A_FIXED_TB_24H", MAX_HOLD_MS,
            ),
        ),
        (
            "wrong_study_id",
            (
                "ML-PILOT-01", "HYBRID_ML_PILOT_01", "VOL_COMPRESSION_RELEASE_POOL_V1",
                "STAGE_2A_DEV_WF", "EXPOSED_DEV_PURGED_CV", "A4_PRIMARY_WITH_PARTIAL_A3B",
                MAX_HOLD_MS, "EXIT_A_FIXED_TB_24H", MAX_HOLD_MS,
            ),
        ),
        (
            "wrong_experiment_id",
            (
                "ML-PILOT-01", "ML-PILOT-01", "ML_PILOT_01_V1",
                "STAGE_2A_DEV_WF", "EXPOSED_DEV_PURGED_CV", "A4_PRIMARY_WITH_PARTIAL_A3B",
                MAX_HOLD_MS, "EXIT_A_FIXED_TB_24H", MAX_HOLD_MS,
            ),
        ),
        (
            "wrong_stage",
            (
                "ML-PILOT-01", "ML-PILOT-01", "VOL_COMPRESSION_RELEASE_POOL_V1",
                "STAGE_2B_PROSPECTIVE", "EXPOSED_DEV_PURGED_CV", "A4_PRIMARY_WITH_PARTIAL_A3B",
                MAX_HOLD_MS, "EXIT_A_FIXED_TB_24H", MAX_HOLD_MS,
            ),
        ),
        (
            "wrong_scope",
            (
                "ML-PILOT-01", "ML-PILOT-01", "VOL_COMPRESSION_RELEASE_POOL_V1",
                "STAGE_2A_DEV_WF", "EXP0_DEV_STAGE2A_V1", "A4_PRIMARY_WITH_PARTIAL_A3B",
                MAX_HOLD_MS, "EXIT_A_FIXED_TB_24H", MAX_HOLD_MS,
            ),
        ),
        (
            "old_permissive_arm_prefix_mechanism_only",
            (
                "ML-PILOT-01", "ML-PILOT-01", "VOL_COMPRESSION_RELEASE_POOL_V1",
                "STAGE_2A_DEV_WF", "EXPOSED_DEV_PURGED_CV", "VOL_COMPRESSION_RELEASE_POOL_V1",
                MAX_HOLD_MS, "EXIT_A_FIXED_TB_24H", MAX_HOLD_MS,
            ),
        ),
        (
            "prefix_only_arm_prefix",
            (
                "ML-PILOT-01", "ML-PILOT-01", "VOL_COMPRESSION_RELEASE_POOL_V1",
                "STAGE_2A_DEV_WF", "EXPOSED_DEV_PURGED_CV", "A4_PRIMARY",
                MAX_HOLD_MS, "EXIT_A_FIXED_TB_24H", MAX_HOLD_MS,
            ),
        ),
        (
            "superset_arm_prefix",
            (
                "ML-PILOT-01", "ML-PILOT-01", "VOL_COMPRESSION_RELEASE_POOL_V1",
                "STAGE_2A_DEV_WF", "EXPOSED_DEV_PURGED_CV", "A4_PRIMARY_WITH_PARTIAL_A3B_EXTRA",
                MAX_HOLD_MS, "EXIT_A_FIXED_TB_24H", MAX_HOLD_MS,
            ),
        ),
        (
            "wildcard_arm_prefix",
            (
                "ML-PILOT-01", "ML-PILOT-01", "VOL_COMPRESSION_RELEASE_POOL_V1",
                "STAGE_2A_DEV_WF", "EXPOSED_DEV_PURGED_CV", "A4_PRIMARY*",
                MAX_HOLD_MS, "EXIT_A_FIXED_TB_24H", MAX_HOLD_MS,
            ),
        ),
        (
            "wrong_max_hold_ms",
            (
                "ML-PILOT-01", "ML-PILOT-01", "VOL_COMPRESSION_RELEASE_POOL_V1",
                "STAGE_2A_DEV_WF", "EXPOSED_DEV_PURGED_CV", "A4_PRIMARY_WITH_PARTIAL_A3B",
                172800000, "EXIT_A_FIXED_TB_24H", MAX_HOLD_MS,
            ),
        ),
        (
            "wrong_envelope_id",
            (
                "ML-PILOT-01", "ML-PILOT-01", "VOL_COMPRESSION_RELEASE_POOL_V1",
                "STAGE_2A_DEV_WF", "EXPOSED_DEV_PURGED_CV", "A4_PRIMARY_WITH_PARTIAL_A3B",
                MAX_HOLD_MS, "EXIT_B_STAGED_TRAIL_48H", MAX_HOLD_MS,
            ),
        ),
        (
            "null_envelope_id",
            (
                "ML-PILOT-01", "ML-PILOT-01", "VOL_COMPRESSION_RELEASE_POOL_V1",
                "STAGE_2A_DEV_WF", "EXPOSED_DEV_PURGED_CV", "A4_PRIMARY_WITH_PARTIAL_A3B",
                MAX_HOLD_MS, None, MAX_HOLD_MS,
            ),
        ),
        (
            "wrong_risk_hold_ms",
            (
                "ML-PILOT-01", "ML-PILOT-01", "VOL_COMPRESSION_RELEASE_POOL_V1",
                "STAGE_2A_DEV_WF", "EXPOSED_DEV_PURGED_CV", "A4_PRIMARY_WITH_PARTIAL_A3B",
                MAX_HOLD_MS, "EXIT_A_FIXED_TB_24H", 172800000,
            ),
        ),
        (
            "null_risk_hold_ms",
            (
                "ML-PILOT-01", "ML-PILOT-01", "VOL_COMPRESSION_RELEASE_POOL_V1",
                "STAGE_2A_DEV_WF", "EXPOSED_DEV_PURGED_CV", "A4_PRIMARY_WITH_PARTIAL_A3B",
                MAX_HOLD_MS, "EXIT_A_FIXED_TB_24H", None,
            ),
        ),
        (
            "legacy_study2_24h_slot",
            (
                "S2-EXP3-S07", "STUDY_2", "EXP-3",
                "STAGE_2A_DEV_WF", "EXP0_DEV_STAGE2A_V1", "SWEEP_RECLAIM_PURE_RANGE_24H_V1",
                MAX_HOLD_MS, None, None,
            ),
        ),
    ],
)
def test_p1_03_exact_slot_identity_rejects_every_single_field_mismatch(
    tmp_path: Path,
    case_name: str,
    mutated_row: tuple[str, str, str, str, str, str, int, str | None, int | None],
) -> None:
    ledger = tmp_path / f"{case_name}.sqlite"
    _create_custom_synthetic_ledger(ledger, policy_rows=[mutated_row])
    before = validate_authoritative_ledger(ledger, expected_sha256=None, expected_m_global=None)
    assert REQUIRED_LEDGER_TRIGGERS.issubset(before.triggers_present)

    with pytest.raises(LedgerSlotPolicyBlockerError) as exc_info:
        find_eligible_ml_pilot01_slot(before)

    report = exc_info.value.blocker_report
    assert report["disposition"] == "HOLD_BEFORE_OUTCOME"
    assert report["outcomes_read"] == 0
    assert report["trials_consumed"] == 0

    # Ledger remains byte-identical with all 17 triggers intact
    after = read_ledger_state(ledger)
    assert after.sha256 == before.sha256
    assert after.triggers_present == before.triggers_present


def test_p1_03_duplicate_ambiguous_consumed_missing_and_weakened_identity_fail_closed(
    tmp_path: Path,
) -> None:
    canon = _canonical_policy_tuple()

    # 1. Exact single canonical row succeeds
    ledger_ok = tmp_path / "exact_canonical.sqlite"
    _create_custom_synthetic_ledger(ledger_ok, policy_rows=[canon])
    snap_ok = validate_authoritative_ledger(ledger_ok, expected_sha256=None, expected_m_global=None)
    matched = find_eligible_ml_pilot01_slot(snap_ok)
    assert matched.slot == "ML-PILOT-01"
    assert matched.study_id == "ML-PILOT-01"
    assert matched.experiment_id == "VOL_COMPRESSION_RELEASE_POOL_V1"
    assert matched.stage == "STAGE_2A_DEV_WF"
    assert matched.scope == "EXPOSED_DEV_PURGED_CV"
    assert matched.arm_prefix == "A4_PRIMARY_WITH_PARTIAL_A3B"
    assert matched.max_hold_ms == 86400000
    assert matched.envelope_id == "EXIT_A_FIXED_TB_24H"
    assert matched.risk_hold_ms == 86400000

    # 2. Duplicate/ambiguous rows for canonical slot -> AMBIGUOUS_OR_DUPLICATE_ML_PILOT_01_SLOT
    dup_extra = (
        "ML-PILOT-01", "ML-PILOT-01", "VOL_COMPRESSION_RELEASE_POOL_V1",
        "STAGE_2B_PROSPECTIVE", "EXPOSED_DEV_PURGED_CV", "A4_PRIMARY_WITH_PARTIAL_A3B",
        MAX_HOLD_MS, "EXIT_A_FIXED_TB_24H", MAX_HOLD_MS,
    )
    ledger_dup = tmp_path / "duplicate_slot.sqlite"
    _create_custom_synthetic_ledger(ledger_dup, policy_rows=[canon, dup_extra])
    snap_dup = validate_authoritative_ledger(ledger_dup, expected_sha256=None, expected_m_global=None)
    with pytest.raises(LedgerSlotPolicyBlockerError) as exc_dup:
        find_eligible_ml_pilot01_slot(snap_dup)
    assert exc_dup.value.blocker_report["blocker_code"] == "AMBIGUOUS_OR_DUPLICATE_ML_PILOT_01_SLOT"

    # 3. Already consumed canonical slot -> SLOT_POLICY_ALREADY_CONSUMED_ML_PILOT_01
    digests = build_pilot_identity_digests(code_commit_sha="4" * 40)
    anchor = SyntheticOwnerGrantTrustAnchor.create_ephemeral_for_tests()
    grant_consume = anchor.sign_synthetic_owner_grant(
        grant_id="SYNTH-P103-CONSUME",
        owner_auth_ref="SYNTH-P103-AUTH",
        expected_prior_ledger_sha256=snap_ok.sha256,
        expected_m_global_before=0,
        digests=digests,
        valid_from_ms=BASE_MS,
        valid_until_ms=BASE_MS + DAY,
    )
    reserve_and_mint_synthetic_test_capability(
        ledger_ok,
        trust_anchor=anchor,
        signed_grant_envelope=grant_consume,
        digests=digests,
        now_ms=BASE_MS + HOUR,
    )
    snap_consumed = validate_authoritative_ledger(ledger_ok, expected_sha256=None, expected_m_global=None)
    with pytest.raises(LedgerSlotPolicyBlockerError) as exc_cons:
        find_eligible_ml_pilot01_slot(snap_consumed)
    assert exc_cons.value.blocker_report["blocker_code"] == "SLOT_POLICY_ALREADY_CONSUMED_ML_PILOT_01"

    # 4. Missing canonical slot -> SLOT_POLICY_MISSING_ELIGIBLE_ML_PILOT_01_SLOT
    ledger_empty = tmp_path / "missing_slot.sqlite"
    _create_custom_synthetic_ledger(ledger_empty, policy_rows=[])
    snap_empty = validate_authoritative_ledger(ledger_empty, expected_sha256=None, expected_m_global=None)
    with pytest.raises(LedgerSlotPolicyBlockerError) as exc_miss:
        find_eligible_ml_pilot01_slot(snap_empty)
    assert exc_miss.value.blocker_report["blocker_code"] == "SLOT_POLICY_MISSING_ELIGIBLE_ML_PILOT_01_SLOT"

    # 5. Caller attempting to pass a weakened/wildcard ExpectedSlotPolicyIdentity MUST fail closed
    weak_identity = ExpectedSlotPolicyIdentity(
        slot="ML-PILOT-01",
        study_id="*",
        experiment_id="VOL_COMPRESSION_RELEASE_POOL_V1",
        stage="STAGE_2A_DEV_WF",
        scope="EXPOSED_DEV_PURGED_CV",
        arm_prefix="A4_PRIMARY_WITH_PARTIAL_A3B",
        max_hold_ms=MAX_HOLD_MS,
        envelope_id="EXIT_A_FIXED_TB_24H",
        risk_hold_ms=MAX_HOLD_MS,
    )
    with pytest.raises(ResearchError, match="Wildcard|Non-canonical"):
        find_eligible_ml_pilot01_slot(snap_ok, expected_identity=weak_identity)
