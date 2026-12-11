"""Pre-outcome synthetic verification suite for ML-02B frozen ML-PILOT-01 empirical implementation.

Covers: causal clocks, holdout boundary, zero-leakage training transforms, missingness flags,
BTC structural null gating, inverse-concurrency uniqueness weights, 5m entry/exit (EXIT_A & EXIT_B),
intrabar tie precedence, chronological funding & mark/proxy accounting, SINGLE_POSITION_PER_SYMBOL
occupancy, marked daily equity conservation (< 1e-12), NumPy Elastic Net + Platt + Fold-1 Ridge
switch rule, C0/C1/C2/C3 comparators, S1..S7 cost stress, canonical 6-gate decision table, PSR/DSR,
R5 lock verification, and strict fail-closed QUANT_RESEARCH_GLOBAL_TRIAL_LEDGER_V2 semantics.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from quant_research._common import DAY, HOUR, MINUTE, ResearchError
from quant_research.ml_research.empirical import (
    CANONICAL_ML_PILOT01_SLOT_IDENTITY,
    FROZEN_SCENARIOS,
    ML02B_PRIMARY_ARM_ID,
    REQUIRED_LEDGER_TRIGGERS,
    IndexedMarketSeries,
    LedgerSlotPolicyBlockerError,
    SyntheticOwnerGrantTrustAnchor,
    abort_synthetic_reserved_no_access_for_tests,
    acquire_verified_r5_heavy_lock,
    apply_single_position_per_symbol_occupancy,
    build_pilot_identity_digests,
    build_synthetic_daily_mtm_panel,
    build_synthetic_event_frame,
    build_synthetic_market_series,
    compute_calibration_and_ranking_diagnostics,
    compute_inverse_concurrency_weights,
    compute_psr_and_dsr,
    evaluate_canonical_pilot_decision,
    evaluate_fold1_switch_rule,
    execute_synthetic_pilot_for_tests,
    finalize_synthetic_trial_completed_for_tests,
    fit_enet_fold_model,
    fit_fold_transformer,
    fit_ridge_fold_model,
    frozen_rung_features,
    paired_calendar_block_bootstrap,
    read_ledger_state,
    replay_synthetic_candidate,
    reserve_and_mint_synthetic_test_capability,
    reserve_synthetic_ledger_transition_for_tests,
    score_c1_simple_rank,
)
from quant_research.ml_research.empirical.contracts import (
    HOLDOUT_CUTOFF_MS,
    ML02B_SECONDARY_DIAG_EXIT_ID,
)
from quant_research.ml_research.feasibility.contracts import FoldSpec
from quant_research.records import LookaheadError

BASE_MS = 1704067200000  # 2024-01-01T00:00:00Z


def _make_5m_bars(
    start_ms: int,
    n_bars: int,
    *,
    base_price: float = 100.0,
    opens: list[float] | None = None,
    highs: list[float] | None = None,
    lows: list[float] | None = None,
    closes: list[float] | None = None,
) -> pd.DataFrame:
    step = 5 * MINUTE
    open_ms = np.arange(n_bars, dtype="int64") * step + start_ms
    close_ms = open_ms + step
    o = np.full(n_bars, base_price, dtype="float64") if opens is None else np.asarray(opens, dtype="float64")
    h = np.full(n_bars, base_price * 1.002, dtype="float64") if highs is None else np.asarray(highs, dtype="float64")
    l = np.full(n_bars, base_price * 0.998, dtype="float64") if lows is None else np.asarray(lows, dtype="float64")
    c = np.full(n_bars, base_price, dtype="float64") if closes is None else np.asarray(closes, dtype="float64")
    return pd.DataFrame(
        {
            "open_ms": open_ms,
            "close_ms": close_ms,
            "available_ms": close_ms,
            "open": o,
            "high": h,
            "low": l,
            "close": c,
        }
    )


def _make_synthetic_series(
    symbol: str,
    start_ms: int,
    n_bars: int,
    *,
    base_price: float = 100.0,
    opens: list[float] | None = None,
    highs: list[float] | None = None,
    lows: list[float] | None = None,
    closes: list[float] | None = None,
    mark_close_ms: list[int] | np.ndarray | None = None,
    mark_close_px: list[float] | np.ndarray | None = None,
    funding_time_ms: list[int] | np.ndarray | None = None,
    funding_rate: list[float] | np.ndarray | None = None,
):
    step = 5 * MINUTE
    open_ms = np.arange(n_bars, dtype="int64") * step + start_ms
    close_ms = open_ms + step
    o = np.full(n_bars, base_price, dtype="float64") if opens is None else np.asarray(opens, dtype="float64")
    h = np.full(n_bars, base_price * 1.002, dtype="float64") if highs is None else np.asarray(highs, dtype="float64")
    l = np.full(n_bars, base_price * 0.998, dtype="float64") if lows is None else np.asarray(lows, dtype="float64")
    c = np.full(n_bars, base_price, dtype="float64") if closes is None else np.asarray(closes, dtype="float64")
    return build_synthetic_market_series(
        symbol,
        open_ms=open_ms,
        close_ms=close_ms,
        open_px=o,
        high_px=h,
        low_px=l,
        close_px=c,
        mark_close_ms=mark_close_ms,
        mark_close_px=mark_close_px,
        funding_time_ms=funding_time_ms,
        funding_rate=funding_rate,
    )


def _create_synthetic_ledger_v2(path: Path, *, include_ml_pilot_slot: bool) -> None:
    """Create a minimal faithful QUANT_RESEARCH_GLOBAL_TRIAL_LEDGER_V2 with all 17 authoritative triggers."""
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

    # Seed legacy slot policy + optional exact canonical ML-PILOT-01 provisioned slot BEFORE locking triggers
    conn.execute(
        """
        INSERT INTO selectable_slot_policy VALUES (
            'S2-EXP3-S07', 'STUDY_2', 'EXP-3', 'STAGE_2A_DEV_WF',
            'EXP0_DEV_STAGE2A_V1', 'SWEEP_RECLAIM_PURE_RANGE_24H_V1', 86400000, NULL, NULL
        )
        """
    )
    if include_ml_pilot_slot:
        c = CANONICAL_ML_PILOT01_SLOT_IDENTITY
        conn.execute(
            """
            INSERT INTO selectable_slot_policy VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                c.slot,
                c.study_id,
                c.experiment_id,
                c.stage,
                c.scope,
                c.arm_prefix,
                c.max_hold_ms,
                c.envelope_id,
                c.risk_hold_ms,
            ),
        )

    # Install all 17 required authoritative immutability & guard triggers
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
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# 1. Causal Clock, Holdout, 5m Entry/Exit, Ties & Funding Tests
# ---------------------------------------------------------------------------


def test_replay_rejects_holdout_and_lookahead() -> None:
    df_bad = _make_5m_bars(HOLDOUT_CUTOFF_MS - 5 * MINUTE, 5)
    with pytest.raises(ResearchError, match="holdout"):
        IndexedMarketSeries.from_dataframes("BTCUSDT", df_bad)

    series = _make_synthetic_series("BTCUSDT", BASE_MS, 300, base_price=1000.0)
    # entry_open_ms < actionable_ms -> LookaheadError
    bad_evt = {
        "event_id": "SYNTH:BTCUSDT:1:LONG",
        "symbol": "BTCUSDT",
        "direction": 1,
        "decision_ms": BASE_MS + 10 * MINUTE,
        "actionable_ms": BASE_MS + 10 * MINUTE,
        "next_eligible_5m_open_ms": BASE_MS,
        "atr_pct_14": 0.01,
    }
    with pytest.raises(LookaheadError):
        replay_synthetic_candidate(bad_evt, series)


def test_replay_intrabar_tie_precedence_gap_and_terminal_bar() -> None:
    # Entry open = 100.0, atr_pct_14 = 0.01 -> stop_dist = 0.02 -> stop=98.0, tp=104.0 (SOL tick=0.001)
    # Case 1: Simultaneous touch of stop & TP on bar 2 -> STOP_BEFORE_ORDERED_TARGETS & ambiguous=True
    n = 300
    opens = [100.0] * n
    highs = [100.5] * n
    lows = [99.5] * n
    closes = [100.0] * n
    highs[2] = 105.0
    lows[2] = 97.5
    series_tie = _make_synthetic_series(
        "SOLUSDT", BASE_MS, n, opens=opens, highs=highs, lows=lows, closes=closes
    )
    evt = {
        "event_id": "SYNTH:SOLUSDT:tie:LONG",
        "symbol": "SOLUSDT",
        "direction": 1,
        "decision_ms": BASE_MS,
        "actionable_ms": BASE_MS,
        "next_eligible_5m_open_ms": BASE_MS,
        "atr_pct_14": 0.01,
    }
    out_tie = replay_synthetic_candidate(evt, series_tie, scenario="S1_BASE")
    assert out_tie.exit_reason == "HARD_STOP_TIE_AMBIGUOUS"
    assert out_tie.ambiguous_intrabar_tie is True
    assert out_tie.exit_raw_price == pytest.approx(98.0, abs=1e-6)
    assert out_tie.net_r < -1.0  # -1R stop minus modeled friction

    # Case 2: Adverse gap-through open on bar 1 (open=96.0 < stop=98.0) -> fills at 96.0, not ambiguous
    opens2 = [100.0] * n
    highs2 = [100.5] * n
    lows2 = [99.5] * n
    closes2 = [100.0] * n
    opens2[1] = 96.0
    lows2[1] = 95.5
    highs2[1] = 97.0
    closes2[1] = 96.5
    series_gap = _make_synthetic_series(
        "SOLUSDT", BASE_MS, n, opens=opens2, highs=highs2, lows=lows2, closes=closes2
    )
    out_gap = replay_synthetic_candidate(evt, series_gap, scenario="S1_BASE")
    assert out_gap.exit_reason == "HARD_STOP_GAP"
    assert out_gap.ambiguous_intrabar_tie is False
    assert out_gap.exit_raw_price == pytest.approx(96.0, abs=1e-6)
    assert out_gap.net_r < -2.0

    # Case 3: Clean 2R TP hit on bar 5
    opens3 = [100.0] * n
    highs3 = [100.5] * n
    lows3 = [99.5] * n
    closes3 = [100.0] * n
    highs3[5] = 104.2
    series_tp = _make_synthetic_series(
        "SOLUSDT", BASE_MS, n, opens=opens3, highs=highs3, lows=lows3, closes=closes3
    )
    out_tp = replay_synthetic_candidate(evt, series_tp, scenario="S1_BASE")
    assert out_tp.exit_reason == "TAKE_PROFIT_2R"
    assert out_tp.ambiguous_intrabar_tie is False
    assert out_tp.gross_r > 1.9

    # Case 4: Terminal bar 287 hits stop -> HARD_STOP_BEFORE_TIME_EXIT
    opens4 = [100.0] * n
    highs4 = [100.5] * n
    lows4 = [99.5] * n
    closes4 = [101.0] * n
    lows4[287] = 97.9
    series_term = _make_synthetic_series(
        "SOLUSDT", BASE_MS, n, opens=opens4, highs=highs4, lows=lows4, closes=closes4
    )
    out_term = replay_synthetic_candidate(evt, series_term, scenario="S1_BASE")
    assert out_term.exit_reason == "HARD_STOP"
    assert out_term.bars_held_5m == 288

    # Case 5: S7 +5m entry delay shifts entry_open_ms by +300_000
    out_s7 = replay_synthetic_candidate(evt, series_tp, scenario="S7_DELAY_5M")
    assert out_s7.entry_open_ms == BASE_MS + 5 * MINUTE

    # Case 6: Diagnostic EXIT_B_STAGED_TRAIL_48H runs cleanly
    series_48h = _make_synthetic_series("SOLUSDT", BASE_MS, 600, base_price=100.0)
    out_eb = replay_synthetic_candidate(
        evt, series_48h, scenario="S1_BASE", exit_contract_id=ML02B_SECONDARY_DIAG_EXIT_ID
    )
    assert out_eb.exit_reason == "EXIT_B_TIME_48H"
    assert out_eb.bars_held_5m == 576


def test_funding_modes_mark_kline_vs_proxy_and_mtm_conservation() -> None:
    # Position spans 2 UTC days: opens at 2024-01-01T12:00Z, time-exits at 2024-01-02T12:00Z
    entry_ms = BASE_MS + 12 * HOUR
    n_bars = 3 * 288  # 3 full days starting BASE_MS
    closes = [100.0 + 0.002 * i for i in range(n_bars)]
    opens = closes[:]
    highs = [p + 0.05 for p in closes]
    lows = [p - 0.05 for p in closes]
    step = 5 * MINUTE
    close_ms_all = np.arange(n_bars, dtype="int64") * step + BASE_MS + step
    series = _make_synthetic_series(
        "ETHUSDT",
        BASE_MS,
        n_bars,
        opens=opens,
        highs=highs,
        lows=lows,
        closes=closes,
        mark_close_ms=close_ms_all[:240],
        mark_close_px=np.asarray(closes[:240], dtype="float64"),
        funding_time_ms=[BASE_MS + 16 * HOUR, BASE_MS + 24 * HOUR, BASE_MS + 32 * HOUR],
        funding_rate=[0.0005, -0.0004, 0.0003],  # LONG: adverse, favorable, adverse
    )
    evt = {
        "event_id": "SYNTH:ETHUSDT:mtm:LONG",
        "symbol": "ETHUSDT",
        "direction": 1,
        "decision_ms": entry_ms,
        "actionable_ms": entry_ms,
        "next_eligible_5m_open_ms": entry_ms,
        "atr_pct_14": 0.02,  # 4% stop so it holds full 24h across midnight
    }
    tr_s1 = replay_synthetic_candidate(evt, series, scenario="S1_BASE")
    tr_s5 = replay_synthetic_candidate(evt, series, scenario="S5_ADVERSE_FUNDING_1X")
    tr_s6 = replay_synthetic_candidate(evt, series, scenario="S6_COMBINED_STRESS")

    assert tr_s1.mark_kline_funding_count >= 1
    # S5 suppresses the favorable -0.0004 funding credit -> strictly worse than S1
    assert tr_s5.funding_r < tr_s1.funding_r
    assert tr_s6.funding_r < tr_s5.funding_r
    assert tr_s1.exit_reason == "TIME_EXIT_24H"

    # Daily MTM conservation across 3 UTC days with an open-at-close position on Day 0
    panel = build_synthetic_daily_mtm_panel(
        [tr_s1], {"ETHUSDT": series}, start_ms=BASE_MS, end_ms=BASE_MS + 3 * DAY
    )
    assert panel.open_at_close_days == 1
    assert panel.active_position_days == 2
    assert panel.conservation_abs_diff < 1e-12
    assert panel.conservation_passed is True


def test_occupancy_blocks_overlapping_same_symbol_only() -> None:
    s_btc = _make_synthetic_series("BTCUSDT", BASE_MS, 600, base_price=100.0)
    s_eth = _make_synthetic_series("ETHUSDT", BASE_MS, 600, base_price=100.0)
    e1 = replay_synthetic_candidate(
        {"event_id": "SYNTH:E1", "symbol": "BTCUSDT", "direction": 1, "decision_ms": BASE_MS,
         "actionable_ms": BASE_MS, "next_eligible_5m_open_ms": BASE_MS, "atr_pct_14": 0.01},
        s_btc,
    )
    e2 = replay_synthetic_candidate(
        {"event_id": "SYNTH:E2", "symbol": "BTCUSDT", "direction": 1, "decision_ms": BASE_MS + 6 * HOUR,
         "actionable_ms": BASE_MS + 6 * HOUR, "next_eligible_5m_open_ms": BASE_MS + 6 * HOUR, "atr_pct_14": 0.01},
        s_btc,
    )
    e3 = replay_synthetic_candidate(
        {"event_id": "SYNTH:E3", "symbol": "ETHUSDT", "direction": 1, "decision_ms": BASE_MS + 6 * HOUR,
         "actionable_ms": BASE_MS + 6 * HOUR, "next_eligible_5m_open_ms": BASE_MS + 6 * HOUR, "atr_pct_14": 0.01},
        s_eth,
    )
    occ = apply_single_position_per_symbol_occupancy(
        ["SYNTH:E1", "SYNTH:E2", "SYNTH:E3"],
        {"SYNTH:E1": True, "SYNTH:E2": True, "SYNTH:E3": True},
        {"SYNTH:E1": e1, "SYNTH:E2": e2, "SYNTH:E3": e3},
    )
    assert [t.event_id for t in occ.executed_trades] == ["SYNTH:E1", "SYNTH:E3"]
    assert occ.occupancy_blocked_ids == ("SYNTH:E2",)
    assert occ.rejection_reasons["SYNTH:E2"] == "OCCUPANCY_BLOCKED"


# ---------------------------------------------------------------------------
# 2. Zero-Leakage, Missingness Flags, Overlap Weights, Switch Rule & Comparators
# ---------------------------------------------------------------------------


def test_inverse_concurrency_weights_downweight_overlapping_cluster() -> None:
    # Events 0, 1, 2 overlap heavily; event 3 is isolated -> weight[3] > weight[0..2]
    entries = np.array([0, 2 * HOUR, 4 * HOUR, 72 * HOUR], dtype="int64")
    ends = entries + DAY
    w = compute_inverse_concurrency_weights(entries, ends)
    assert np.isclose(np.mean(w), 1.0, atol=1e-9)
    assert w[3] > w[1]


def test_training_only_transformer_zero_leakage_and_missingness_flags() -> None:
    rng = np.random.default_rng(42)
    n_tr, n_va = 120, 40
    syms_tr = np.array(["BTCUSDT", "ETHUSDT", "SOLUSDT"] * (n_tr // 3))
    syms_va = np.array(["BTCUSDT", "ETHUSDT", "SOLUSDT", "BTCUSDT"] * (n_va // 4))

    def _build(n: int, syms: np.ndarray, shift: float = 0.0) -> pd.DataFrame:
        g_ls = rng.normal(0.0, 1.0, n) + shift
        g_ls[:10] = np.nan  # ~8.3% missing -> admitted in (0.01, 0.25]
        xasset = np.where(syms == "BTCUSDT", np.nan, rng.normal(0.0, 1.0, n) + shift)
        return pd.DataFrame(
            {
                "symbol": syms,
                "log_return_1": rng.normal(0.0, 1.0, n) + shift,
                "atr_pct_14": np.abs(rng.normal(0.01, 0.002, n)),
                "global_ls_log_ratio": g_ls,
                "rel_return_vs_btc_6": xasset,
            }
        )

    tr = _build(n_tr, syms_tr)
    va_a = _build(n_va, syms_va, shift=0.0)
    va_b = _build(n_va, syms_va, shift=50.0)
    y_tr = (tr["log_return_1"].to_numpy() > 0.0).astype("float64")
    w_tr = np.ones(n_tr, dtype="float64")

    tf = fit_fold_transformer(
        tr, y_tr, w_tr, ["log_return_1", "atr_pct_14", "global_ls_log_ratio", "rel_return_vs_btc_6"]
    )
    assert "isna_global_ls_log_ratio" in tf.missingness_flags
    # BTC cross-asset column must be strictly 0.0 after transform
    X_tr = tf.transform(tr)
    if "rel_return_vs_btc_6" in tf.design_columns:
        idx_x = tf.design_columns.index("rel_return_vs_btc_6")
        assert np.allclose(X_tr[syms_tr == "BTCUSDT", idx_x], 0.0)

    # Zero leakage: fitting depends ONLY on tr; va_a vs va_b cannot alter tf state
    X_va_1 = tf.transform(va_a)
    tf2 = fit_fold_transformer(
        tr, y_tr, w_tr, ["log_return_1", "atr_pct_14", "global_ls_log_ratio", "rel_return_vs_btc_6"]
    )
    assert np.allclose(X_va_1, tf2.transform(va_a))
    assert not np.allclose(tf.transform(va_a), tf.transform(va_b))


def test_fold1_switch_rule_triggers_ridge_and_brier_contract() -> None:
    rng = np.random.default_rng(7)
    n = 90
    entries = BASE_MS + np.arange(n, dtype="int64") * 8 * HOUR
    df = pd.DataFrame(
        {
            "symbol": ["BTCUSDT", "ETHUSDT", "SOLUSDT"] * 30,
            "direction": [1, -1] * 45,
            "next_eligible_5m_open_ms": entries,
            "label_horizon_end_ms": entries + DAY,
            "log_return_1": rng.normal(0.0, 1.0, n),
            "atr_pct_14": np.full(n, 0.01),
            "taker_buy_imbalance": rng.normal(0.0, 0.2, n),
            "rel_quote_volume_20": rng.normal(1.0, 0.2, n),
            "crowding_overlay_score": rng.normal(0.0, 1.0, n),
        }
    )
    # Only 5% positive class (< 0.15 floor) -> MUST trigger switch to M_TIER1_RIDGE_NET_R
    y_imbal = np.full(n, -1.0, dtype="float64")
    y_imbal[:5] = 2.0
    m_enet = fit_enet_fold_model(df, y_imbal, ["log_return_1", "taker_buy_imbalance", "rel_quote_volume_20"])
    sw = evaluate_fold1_switch_rule(m_enet)
    assert sw["triggered_class_imbalance_lt_0_15"] is True
    assert sw["switched_to_ridge"] is True
    assert sw["active_primary_estimator"] == "M_TIER1_RIDGE_NET_R"

    m_ridge = fit_ridge_fold_model(df, y_imbal, ["log_return_1", "taker_buy_imbalance"])
    ev_hat, p_hat, _ = m_ridge.predict(df)
    assert p_hat is None
    calib = compute_calibration_and_ranking_diagnostics(
        estimator_family="M_TIER1_RIDGE_NET_R",
        ev_hat=ev_hat,
        p_hat=p_hat,
        y_net_r=y_imbal,
        train_base_rate=0.05,
    )
    assert calib["oof_brier_skill_score"] == "NOT_APPLICABLE_CONTINUOUS_RANKER"

    # C1 comparator matches training selection rate floor (>= 0.25)
    _, sel_c1, _ = score_c1_simple_rank(df, df, target_train_selection_rate=0.40)
    assert len(sel_c1) == n


# ---------------------------------------------------------------------------
# 3. End-to-End Synthetic Pilot Execution + Decision Gates + PSR/DSR
# ---------------------------------------------------------------------------


def test_end_to_end_synthetic_pilot_and_decision_table() -> None:
    rng = np.random.default_rng(12345)
    # Build 180 days of 5m bars across BTC/ETH/SOL with 3 synthetic folds
    n_days = 180
    n_bars = n_days * 288
    series_map = {}
    for sym, base_px in (("BTCUSDT", 50000.0), ("ETHUSDT", 3000.0), ("SOLUSDT", 100.0)):
        rets = rng.normal(0.0, 0.0008, n_bars)
        px = base_px * np.exp(np.cumsum(rets))
        series_map[sym] = _make_synthetic_series(
            sym,
            BASE_MS,
            n_bars,
            opens=px.tolist(),
            highs=(px * 1.003).tolist(),
            lows=(px * 0.997).tolist(),
            closes=px.tolist(),
        )

    folds = (
        FoldSpec("F1", BASE_MS, BASE_MS + 60 * DAY, BASE_MS + 60 * DAY, BASE_MS + 100 * DAY, False),
        FoldSpec("F2", BASE_MS, BASE_MS + 100 * DAY, BASE_MS + 100 * DAY, BASE_MS + 140 * DAY, True),
        FoldSpec("F3", BASE_MS, BASE_MS + 140 * DAY, BASE_MS + 140 * DAY, BASE_MS + 180 * DAY, True),
    )
    rows = []
    for day_i in range(2, n_days - 2):
        for s_idx, sym in enumerate(("BTCUSDT", "ETHUSDT", "SOLUSDT")):
            t_ms = BASE_MS + day_i * DAY + s_idx * 4 * HOUR
            direction = 1 if (day_i + s_idx) % 2 == 0 else -1
            row = {
                "event_id": f"SYNTH:{sym}:{t_ms}:{'LONG' if direction == 1 else 'SHORT'}",
                "symbol": sym,
                "side": "LONG" if direction == 1 else "SHORT",
                "direction": direction,
                "decision_ms": t_ms,
                "actionable_ms": t_ms,
                "next_eligible_5m_open_ms": t_ms,
                "label_horizon_end_ms": t_ms + DAY,
                "global_eligible": True,
                "val_fold_assigned": (
                    "F1" if BASE_MS + 60 * DAY <= t_ms < BASE_MS + 100 * DAY
                    else "F2" if BASE_MS + 100 * DAY <= t_ms < BASE_MS + 140 * DAY
                    else "F3" if BASE_MS + 140 * DAY <= t_ms < BASE_MS + 180 * DAY
                    else None
                ),
                "atr_pct_14": 0.01,
                "log_return_1": float(rng.normal(0.005 * direction, 0.01)),
                "taker_buy_imbalance": float(rng.normal(0.1 * direction, 0.3)),
                "rel_quote_volume_20": float(rng.uniform(0.8, 2.5)),
                "crowding_overlay_score": float(rng.normal(0.0, 1.0)),
                "regime_state_code": int(day_i % 3),
                "global_ls_log_ratio": float(rng.normal(0.0, 0.5)) if day_i % 10 != 0 else np.nan,
            }
            for f in folds:
                row[f"train_{f.fold}"] = (
                    f.train_start_ms <= t_ms < f.train_end_ms
                    and t_ms <= f.train_eligible_end_entry_ms
                    and (t_ms + DAY) <= f.train_eligible_end_horizon_ms
                )
                row[f"val_{f.fold}"] = (
                    f.val_start_ms <= t_ms < f.val_end_ms and (t_ms + DAY) <= f.val_end_ms
                )
            rows.append(row)

    syn_events = build_synthetic_event_frame(rows)
    out = execute_synthetic_pilot_for_tests(
        synthetic_events=syn_events,
        synthetic_series_by_symbol=series_map,
        m_primary=33,
        folds=folds,
        run_diagnostics=True,
    )
    assert out["evidence_label"] == "EXPOSED_DEV_PURGED_CV"
    assert set(out["primary_scenarios"].keys()) == {s.scenario_id for s in FROZEN_SCENARIOS}
    assert out["primary_scenarios"]["S1_BASE"]["mtm_conservation_passed"] is True
    assert out["primary_scenarios"]["S1_BASE"]["m_primary"] == 33
    assert out["primary_scenarios"]["S1_BASE"]["m_conservative"] == 38
    assert out["decision"]["disposition"] in (
        "PASS_TO_STAGE2B_PROPOSAL",
        "FAIL_NO_STRATEGY_CHANGE",
        "INCONCLUSIVE",
    )
    assert "A1_ablation_non_selectable" in out["diagnostic_arms_non_selectable"]
    assert "EXIT_B_STAGED_TRAIL_48H_non_selectable" in out["diagnostic_arms_non_selectable"]
    assert len(frozen_rung_features(ML02B_PRIMARY_ARM_ID)) > len(frozen_rung_features("A3a"))

    # Verify PSR/DSR & bootstrap helpers directly
    daily_a = np.full(100, 0.05)
    daily_b = np.zeros(100)
    boot = paired_calendar_block_bootstrap(daily_a, daily_b, block_days_list=(14, 21), n_resamples=200)
    assert boot["mean_diff_r_per_day"] == pytest.approx(0.05)
    dsr = compute_psr_and_dsr(rng.normal(0.05, 0.2, 200), m_primary=33)
    assert dsr["m_conservative"] == 38
    assert 0.0 <= dsr["dsr_conservative"] <= dsr["dsr_primary"] <= 1.0

    # Verify G6 equal-risk 50/50 B2 comparison works
    dec = evaluate_canonical_pilot_decision(
        holdout_reads=0,
        identical_raw_pool_parity=True,
        primary_s1_summary={"mean_net_r": 0.1, "sum_net_r": 5.0, "marked_max_dd_r": 2.0,
                            "mtm_conservation_abs_diff": 0.0, "ambiguous_tie_rate": 0.0},
        primary_s2_summary={"mean_net_r": 0.05},
        primary_s5_summary={"mean_net_r": 0.06},
        paired_vs_c0={"mean_diff_r_per_day": 0.02, "blocks": {"14d": {"one_sided_p": 0.03}}},
        paired_vs_c1={"mean_diff_r_per_day": 0.01},
        slice_diagnostics={"positive_expanding_val_folds": 4, "positive_primary_symbols": 3,
                           "l1bwo": {"remaining_mean_net_r": 0.04}},
        realized_val_fold_active_blocks={"F1": 15, "F2": 15, "F3": 15, "F4": 15, "F5": 15},
        primary_daily_r=np.array([0.5, 0.5, 0.5, 0.5]),
        b2_daily_r=np.array([1.0, -2.0, 1.0, 0.0]),
    )
    assert dec["disposition"] == "PASS_TO_STAGE2B_PROPOSAL"
    assert dec["g6_detail"]["mode"] == "EQUAL_RISK_50_50_WITH_FROZEN_B2"


# ---------------------------------------------------------------------------
# 4. Strict Fail-Closed Trial Ledger V2 & R5 Lock Tests
# ---------------------------------------------------------------------------


def test_ledger_fails_closed_when_slot_policy_missing_never_drops_triggers(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger_no_ml_slot.sqlite"
    _create_synthetic_ledger_v2(ledger, include_ml_pilot_slot=False)
    before = read_ledger_state(ledger)
    digests = build_pilot_identity_digests(code_commit_sha="a" * 40)
    anchor = SyntheticOwnerGrantTrustAnchor.create_ephemeral_for_tests()
    grant = anchor.sign_synthetic_owner_grant(
        grant_id="SYNTH-GRANT-MISSING-SLOT",
        owner_auth_ref="SYNTH-TEST-OWNER-AUTH",
        expected_prior_ledger_sha256=before.sha256,
        expected_m_global_before=before.m_global,
        digests=digests,
        valid_from_ms=BASE_MS,
        valid_until_ms=BASE_MS + DAY,
    )

    with pytest.raises(LedgerSlotPolicyBlockerError) as exc_info:
        reserve_and_mint_synthetic_test_capability(
            ledger,
            trust_anchor=anchor,
            signed_grant_envelope=grant,
            digests=digests,
            now_ms=BASE_MS + HOUR,
        )

    report = exc_info.value.blocker_report
    assert report["blocker_code"] == "SLOT_POLICY_MISSING_ELIGIBLE_ML_PILOT_01_SLOT"
    assert report["outcomes_read"] == 0
    assert report["trials_consumed"] == 0
    assert report["immutable_insert_trigger_present"] is True

    # Verify byte-identical preservation and zero trigger drops
    after = read_ledger_state(ledger)
    assert after.sha256 == before.sha256
    assert after.triggers_present == before.triggers_present
    assert after.m_global == before.m_global == 0


def test_ledger_atomic_reserve_access_complete_and_abort_when_slot_provisioned(tmp_path: Path) -> None:
    anchor = SyntheticOwnerGrantTrustAnchor.create_ephemeral_for_tests()

    # Flow A: RESERVED -> ACCESS_GRANTED -> COMPLETED (strictly on isolated synthetic test path)
    ledger_ok = tmp_path / "ledger_provisioned.sqlite"
    _create_synthetic_ledger_v2(ledger_ok, include_ml_pilot_slot=True)
    snap_ok = read_ledger_state(ledger_ok)
    digests = build_pilot_identity_digests(code_commit_sha="b" * 40)
    grant_a = anchor.sign_synthetic_owner_grant(
        grant_id="SYNTH-GRANT-FLOW-A",
        owner_auth_ref="SYNTH-TEST-OWNER-AUTH-A",
        expected_prior_ledger_sha256=snap_ok.sha256,
        expected_m_global_before=snap_ok.m_global,
        digests=digests,
        valid_from_ms=BASE_MS,
        valid_until_ms=BASE_MS + DAY,
    )

    cap = reserve_and_mint_synthetic_test_capability(
        ledger_ok,
        trust_anchor=anchor,
        signed_grant_envelope=grant_a,
        digests=digests,
        now_ms=BASE_MS + HOUR,
    )
    rec = cap.receipt
    assert rec.state == "ACCESS_GRANTED"
    assert rec.allocated_sequence == 1
    assert rec.m_global_before == 0
    assert rec.m_global_after == 1
    assert rec.slot == CANONICAL_ML_PILOT01_SLOT_IDENTITY.slot

    done = finalize_synthetic_trial_completed_for_tests(
        ledger_ok,
        receipt=rec,
        result_sha256="c" * 64,
        metrics_summary={"disposition": "FAIL_NO_STRATEGY_CHANGE"},
    )
    assert done.state == "COMPLETED"
    assert done.result_sha256 == "c" * 64
    final_snap = read_ledger_state(ledger_ok)
    assert final_snap.integrity_check == "ok"
    assert final_snap.foreign_key_violations == 0
    assert final_snap.completed_counted == 1
    assert REQUIRED_LEDGER_TRIGGERS.issubset(final_snap.triggers_present)

    # Flow B: RESERVED -> ABORTED_NO_ACCESS (0 DSR count)
    ledger_abort = tmp_path / "ledger_abort.sqlite"
    _create_synthetic_ledger_v2(ledger_abort, include_ml_pilot_slot=True)
    snap_ab_before = read_ledger_state(ledger_abort)
    grant_b = anchor.sign_synthetic_owner_grant(
        grant_id="SYNTH-GRANT-FLOW-B",
        owner_auth_ref="SYNTH-TEST-OWNER-AUTH-B",
        expected_prior_ledger_sha256=snap_ab_before.sha256,
        expected_m_global_before=snap_ab_before.m_global,
        digests=digests,
        valid_from_ms=BASE_MS,
        valid_until_ms=BASE_MS + DAY,
    )
    rec_res, _ = reserve_synthetic_ledger_transition_for_tests(
        ledger_abort,
        trust_anchor=anchor,
        signed_grant_envelope=grant_b,
        digests=digests,
        now_ms=BASE_MS + HOUR,
        grant_access=False,
    )
    assert rec_res.state == "RESERVED"
    assert rec_res.m_global_after == 0
    aborted = abort_synthetic_reserved_no_access_for_tests(
        ledger_abort, receipt=rec_res, abort_reason="PRE_OUTCOME_TEST_ABORT"
    )
    assert aborted.state == "ABORTED_NO_ACCESS"
    snap_ab = read_ledger_state(ledger_abort)
    assert snap_ab.m_global == 0
    assert snap_ab.aborted_no_access_count == 1


def test_r5_heavy_lock_verification_refuses_missing_or_wrong_mode(tmp_path: Path) -> None:
    missing = tmp_path / "missing.lock"
    with (
        pytest.raises(ResearchError, match="refusing to recreate"),
        acquire_verified_r5_heavy_lock(missing, require_root_owned=False),
    ):
        pass

    bad_mode = tmp_path / "bad_mode.lock"
    bad_mode.write_bytes(b"")
    os.chmod(bad_mode, 0o644)
    with (
        pytest.raises(ResearchError, match="mode="),
        acquire_verified_r5_heavy_lock(bad_mode, require_root_owned=False),
    ):
        pass

    good_lock = tmp_path / "good.lock"
    good_lock.write_bytes(b"")
    os.chmod(good_lock, 0o600)
    with acquire_verified_r5_heavy_lock(good_lock, require_root_owned=False) as info:
        assert info.mode_octal == "0o600"
        assert info.nlink == 1
# ---------------------------------------------------------------------------
# 5. R5 Adversarial Tests: Synthetic Ledger Hardlink, Symlink & TOCTOU Guards
# ---------------------------------------------------------------------------


def test_synthetic_ledger_rejects_hardlink_and_protected_inode(tmp_path: Path) -> None:
    from quant_research.ml_research.empirical.ledger import (
        _assert_not_authoritative_path_for_synthetic,
    )

    orig = tmp_path / "orig_ledger.sqlite"
    _create_synthetic_ledger_v2(orig, include_ml_pilot_slot=True)
    orig_snap_before = read_ledger_state(orig)

    # Create a hardlink alias in tmp_path (same st_dev/st_ino, st_nlink == 2)
    hardlink_alias = tmp_path / "hardlink_alias.sqlite"
    os.link(orig, hardlink_alias)
    assert os.stat(hardlink_alias).st_ino == os.stat(orig).st_ino
    assert os.stat(hardlink_alias).st_nlink == 2

    with pytest.raises(ResearchError, match="hardlinked"):
        _assert_not_authoritative_path_for_synthetic(hardlink_alias)

    digests = build_pilot_identity_digests(code_commit_sha="d" * 40)
    anchor = SyntheticOwnerGrantTrustAnchor.create_ephemeral_for_tests()
    grant = anchor.sign_synthetic_owner_grant(
        grant_id="SYNTH-GRANT-HARDLINK-ATTACK",
        owner_auth_ref="SYNTH-TEST-OWNER-AUTH",
        expected_prior_ledger_sha256=orig_snap_before.sha256,
        expected_m_global_before=orig_snap_before.m_global,
        digests=digests,
        valid_from_ms=BASE_MS,
        valid_until_ms=BASE_MS + DAY,
    )

    with pytest.raises(ResearchError, match="hardlinked"):
        reserve_and_mint_synthetic_test_capability(
            hardlink_alias,
            trust_anchor=anchor,
            signed_grant_envelope=grant,
            digests=digests,
            now_ms=BASE_MS + HOUR,
        )

    with pytest.raises(ResearchError, match="hardlinked"):
        reserve_synthetic_ledger_transition_for_tests(
            hardlink_alias,
            trust_anchor=anchor,
            signed_grant_envelope=grant,
            digests=digests,
            now_ms=BASE_MS + HOUR,
            grant_access=False,
        )

    # Underlying file must remain byte-identical with zero SQLite writes
    hardlink_alias.unlink()
    orig_snap_after = read_ledger_state(orig)
    assert orig_snap_after.sha256 == orig_snap_before.sha256
    assert orig_snap_after.m_global == 0

    # Protected (st_dev, st_ino) check rejects matching inode even when st_nlink == 1
    with pytest.raises(ResearchError, match="device/inode"):
        _assert_not_authoritative_path_for_synthetic(orig, extra_protected_paths=(orig,))


def test_synthetic_ledger_rejects_symlink_paths(tmp_path: Path) -> None:
    from quant_research.ml_research.empirical.ledger import (
        _assert_not_authoritative_path_for_synthetic,
    )

    real_ledger = tmp_path / "real_synthetic.sqlite"
    _create_synthetic_ledger_v2(real_ledger, include_ml_pilot_slot=True)
    snap_before = read_ledger_state(real_ledger)

    sym_ledger = tmp_path / "symlink_to_synthetic.sqlite"
    sym_ledger.symlink_to(real_ledger)

    with pytest.raises(ResearchError, match="symlink"):
        _assert_not_authoritative_path_for_synthetic(sym_ledger)

    digests = build_pilot_identity_digests(code_commit_sha="e" * 40)
    anchor = SyntheticOwnerGrantTrustAnchor.create_ephemeral_for_tests()
    grant = anchor.sign_synthetic_owner_grant(
        grant_id="SYNTH-GRANT-SYMLINK-ATTACK",
        owner_auth_ref="SYNTH-TEST-OWNER-AUTH",
        expected_prior_ledger_sha256=snap_before.sha256,
        expected_m_global_before=snap_before.m_global,
        digests=digests,
        valid_from_ms=BASE_MS,
        valid_until_ms=BASE_MS + DAY,
    )

    with pytest.raises(ResearchError, match="symlink"):
        reserve_and_mint_synthetic_test_capability(
            sym_ledger,
            trust_anchor=anchor,
            signed_grant_envelope=grant,
            digests=digests,
            now_ms=BASE_MS + HOUR,
        )

    assert read_ledger_state(real_ledger).sha256 == snap_before.sha256


def test_synthetic_ledger_toctou_blocks_swap_symlink_and_hardlink_before_open(
    tmp_path: Path,
) -> None:
    from quant_research.ml_research.empirical.ledger import (
        _assert_not_authoritative_path_for_synthetic,
        _open_pinned_synthetic_sqlite,
    )

    # Attack A: inode replacement between path check and sqlite3.connect
    target_a = tmp_path / "toctou_a.sqlite"
    decoy_a = tmp_path / "decoy_a.sqlite"
    _create_synthetic_ledger_v2(target_a, include_ml_pilot_slot=True)
    _create_synthetic_ledger_v2(decoy_a, include_ml_pilot_slot=True)
    decoy_sha_before = read_ledger_state(decoy_a).sha256
    pinned_a = _assert_not_authoritative_path_for_synthetic(target_a)

    def _swap_inode(path: Path) -> None:
        os.replace(decoy_a, path)

    with (
        pytest.raises(ResearchError, match="inode replacement"),
        _open_pinned_synthetic_sqlite(pinned_a, read_only=False, pre_connect_hook=_swap_inode),
    ):
        pass
    assert read_ledger_state(target_a).sha256 == decoy_sha_before

    # Attack B: symlink replacement between path check and sqlite3.connect
    target_b = tmp_path / "toctou_b.sqlite"
    decoy_b = tmp_path / "decoy_b.sqlite"
    _create_synthetic_ledger_v2(target_b, include_ml_pilot_slot=True)
    _create_synthetic_ledger_v2(decoy_b, include_ml_pilot_slot=True)
    pinned_b = _assert_not_authoritative_path_for_synthetic(target_b)

    def _swap_symlink(path: Path) -> None:
        path.unlink()
        path.symlink_to(decoy_b)

    with (
        pytest.raises(ResearchError, match="symlink/non-regular replacement"),
        _open_pinned_synthetic_sqlite(pinned_b, read_only=False, pre_connect_hook=_swap_symlink),
    ):
        pass

    # Attack C: hardlink attached between path check and sqlite3.connect (st_nlink becomes 2)
    target_c = tmp_path / "toctou_c.sqlite"
    extra_link = tmp_path / "toctou_c_hardlink.sqlite"
    _create_synthetic_ledger_v2(target_c, include_ml_pilot_slot=True)
    pinned_c = _assert_not_authoritative_path_for_synthetic(target_c)

    def _attach_hardlink(path: Path) -> None:
        os.link(path, extra_link)

    with (
        pytest.raises(ResearchError, match="hardlink"),
        _open_pinned_synthetic_sqlite(pinned_c, read_only=False, pre_connect_hook=_attach_hardlink),
    ):
        pass


def test_verify_synthetic_capability_fails_closed_if_hardlink_added_post_mint(
    tmp_path: Path,
) -> None:
    from quant_research.ml_research.empirical.ledger import verify_synthetic_test_capability

    ledger = tmp_path / "cap_ledger.sqlite"
    _create_synthetic_ledger_v2(ledger, include_ml_pilot_slot=True)
    snap = read_ledger_state(ledger)
    digests = build_pilot_identity_digests(code_commit_sha="f" * 40)
    anchor = SyntheticOwnerGrantTrustAnchor.create_ephemeral_for_tests()
    grant = anchor.sign_synthetic_owner_grant(
        grant_id="SYNTH-GRANT-POST-MINT-HARDLINK",
        owner_auth_ref="SYNTH-TEST-OWNER-AUTH",
        expected_prior_ledger_sha256=snap.sha256,
        expected_m_global_before=snap.m_global,
        digests=digests,
        valid_from_ms=BASE_MS,
        valid_until_ms=BASE_MS + DAY,
    )
    cap = reserve_and_mint_synthetic_test_capability(
        ledger,
        trust_anchor=anchor,
        signed_grant_envelope=grant,
        digests=digests,
        now_ms=BASE_MS + HOUR,
    )
    # Valid before hardlink
    verify_synthetic_test_capability(
        cap,
        trust_anchor=anchor,
        signed_grant_envelope=grant,
        expected_digests=digests,
        now_ms=BASE_MS + HOUR,
    )
    # Attach hardlink -> live capability verification MUST reject
    hl = tmp_path / "cap_ledger_hardlink.sqlite"
    os.link(ledger, hl)
    with pytest.raises(ResearchError, match="hardlinked"):
        verify_synthetic_test_capability(
            cap,
            trust_anchor=anchor,
            signed_grant_envelope=grant,
            expected_digests=digests,
            now_ms=BASE_MS + HOUR,
        )
def test_public_entry_point_aba_symlink_swap_during_sqlite_connect_never_mutates_surrogate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reproduce P1-02-R5-01 ABA symlink swap during sqlite3.connect via public entry point."""
    from quant_research.ml_research.empirical import ledger as ledger_mod

    intended = tmp_path / "intended_synthetic.sqlite"
    surrogate = tmp_path / "protected_surrogate.sqlite"
    backup = tmp_path / "intended_backup.sqlite"
    _create_synthetic_ledger_v2(intended, include_ml_pilot_slot=True)
    _create_synthetic_ledger_v2(surrogate, include_ml_pilot_slot=True)

    surrogate_before = read_ledger_state(surrogate)
    intended_before = read_ledger_state(intended)
    digests = build_pilot_identity_digests(code_commit_sha="1" * 40)
    anchor = SyntheticOwnerGrantTrustAnchor.create_ephemeral_for_tests()
    grant = anchor.sign_synthetic_owner_grant(
        grant_id="SYNTH-GRANT-ABA-SYMLINK-1",
        owner_auth_ref="SYNTH-TEST-OWNER-AUTH",
        expected_prior_ledger_sha256=intended_before.sha256,
        expected_m_global_before=intended_before.m_global,
        digests=digests,
        valid_from_ms=BASE_MS,
        valid_until_ms=BASE_MS + DAY,
    )

    real_connect = ledger_mod.sqlite3.connect
    connect_targets: list[str] = []
    aba_injected = False

    def _aba_symlink_connect(database: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal aba_injected
        db_str = str(database)
        connect_targets.append(db_str)
        # Inject ABA symlink swap on the writable connection attempt
        if not kwargs.get("uri", False) and not aba_injected:
            aba_injected = True
            os.rename(intended, backup)
            intended.symlink_to(surrogate)
            try:
                return real_connect(database, *args, **kwargs)
            finally:
                intended.unlink()
                os.rename(backup, intended)
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(ledger_mod.sqlite3, "connect", _aba_symlink_connect)

    cap = reserve_and_mint_synthetic_test_capability(
        intended,
        trust_anchor=anchor,
        signed_grant_envelope=grant,
        digests=digests,
        now_ms=BASE_MS + HOUR,
    )
    assert aba_injected is True
    # SQLite must NEVER have been asked to open intended.sqlite by pathname
    assert all(str(intended) not in t for t in connect_targets)
    assert cap.receipt.m_global_after == 1

    # Protected surrogate MUST remain 100% untouched (M_global == 0, identical SHA-256)
    surrogate_after = read_ledger_state(surrogate)
    assert surrogate_after.m_global == 0
    assert surrogate_after.sha256 == surrogate_before.sha256

    # Variant B: Un-reverted symlink swap during sqlite3.connect MUST raise ResearchError
    # and leave BOTH surrogate AND original intended file completely unmutated.
    intended2 = tmp_path / "intended_unreverted.sqlite"
    backup2 = tmp_path / "intended_unreverted_backup.sqlite"
    _create_synthetic_ledger_v2(intended2, include_ml_pilot_slot=True)
    intended2_before = read_ledger_state(intended2)
    grant2 = anchor.sign_synthetic_owner_grant(
        grant_id="SYNTH-GRANT-ABA-SYMLINK-2",
        owner_auth_ref="SYNTH-TEST-OWNER-AUTH",
        expected_prior_ledger_sha256=intended2_before.sha256,
        expected_m_global_before=intended2_before.m_global,
        digests=digests,
        valid_from_ms=BASE_MS,
        valid_until_ms=BASE_MS + DAY,
    )

    swapped2 = False

    def _unreverted_symlink_connect(database: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal swapped2
        if not kwargs.get("uri", False) and not swapped2:
            swapped2 = True
            os.rename(intended2, backup2)
            intended2.symlink_to(surrogate)
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(ledger_mod.sqlite3, "connect", _unreverted_symlink_connect)
    with pytest.raises(ResearchError, match="symlink"):
        reserve_and_mint_synthetic_test_capability(
            intended2,
            trust_anchor=anchor,
            signed_grant_envelope=grant2,
            digests=digests,
            now_ms=BASE_MS + HOUR,
        )
    assert swapped2 is True
    assert read_ledger_state(surrogate).sha256 == surrogate_before.sha256
    assert read_ledger_state(surrogate).m_global == 0
    assert read_ledger_state(backup2).sha256 == intended2_before.sha256
    assert read_ledger_state(backup2).m_global == 0


def test_public_entry_point_hardlink_swap_during_sqlite_connect_zero_surrogate_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reproduce hardlink substitution during sqlite3.connect via public entry point."""
    from quant_research.ml_research.empirical import ledger as ledger_mod

    intended = tmp_path / "intended_hl.sqlite"
    surrogate = tmp_path / "protected_surrogate_hl.sqlite"
    backup = tmp_path / "intended_hl_backup.sqlite"
    _create_synthetic_ledger_v2(intended, include_ml_pilot_slot=True)
    _create_synthetic_ledger_v2(surrogate, include_ml_pilot_slot=True)

    surrogate_before = read_ledger_state(surrogate)
    intended_before = read_ledger_state(intended)
    digests = build_pilot_identity_digests(code_commit_sha="2" * 40)
    anchor = SyntheticOwnerGrantTrustAnchor.create_ephemeral_for_tests()
    grant = anchor.sign_synthetic_owner_grant(
        grant_id="SYNTH-GRANT-HL-SWAP",
        owner_auth_ref="SYNTH-TEST-OWNER-AUTH",
        expected_prior_ledger_sha256=intended_before.sha256,
        expected_m_global_before=intended_before.m_global,
        digests=digests,
        valid_from_ms=BASE_MS,
        valid_until_ms=BASE_MS + DAY,
    )

    real_connect = ledger_mod.sqlite3.connect
    swapped = False

    def _hardlink_swap_connect(database: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal swapped
        if not kwargs.get("uri", False) and not swapped:
            swapped = True
            os.rename(intended, backup)
            os.link(surrogate, intended)
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(ledger_mod.sqlite3, "connect", _hardlink_swap_connect)
    with pytest.raises(ResearchError, match="hardlink|inode"):
        reserve_and_mint_synthetic_test_capability(
            intended,
            trust_anchor=anchor,
            signed_grant_envelope=grant,
            digests=digests,
            now_ms=BASE_MS + HOUR,
        )
    assert swapped is True
    intended.unlink()
    assert read_ledger_state(surrogate).sha256 == surrogate_before.sha256
    assert read_ledger_state(surrogate).m_global == 0
    assert read_ledger_state(backup).sha256 == intended_before.sha256
    assert read_ledger_state(backup).m_global == 0
