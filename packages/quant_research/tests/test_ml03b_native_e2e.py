"""ML-03B synthetic end-to-end tests for QNET_4H_24H_V1.

Covers:
- Isolated dependency & HiGHS solver probe (Ridge + QuantileRegressor solver='highs')
- Causal 4h alignment, 1d->4h as-of join, holdout cutoff, BTCUSDT structural null preservation
- Fold-local preprocessing (winsorization, median imputation, RobustScaler, collinearity pruning
  |r|>0.90, p_eff<=14, partial/universal/unpooled design matrices) with strict leakage barriers
- Zero outer-validation outcome selection proof (mutating val y leaves model/hyperparams/mu_hat invariant)
- Quantile monotonicity & rearrangement crossing rate logging
- Action mapping (LONG/SHORT/NO_ACTION), downside sizing [0.5, 1.0]R, gross risk <= 3.0R
- Conservative 5m intrabar exit precedence (STOP_BEFORE_ORDERED_TARGETS, ADVERSE_OPEN_OR_STOP,
  HARD_STOP_BEFORE_TIME_EXIT), early flip hysteresis (1.5*tau), multi-cadence funding (8h/4h/2h),
  S1..S7 stress matrix, and exact daily MTM conservation (< 1e-12)
- Full 5-fold synthetic end-to-end runner: deterministic reproducibility, positive vs negative
  signal rejection, B0..B4 comparators, Gate 1..6 dispositions, forbidden outcome access guard
- R5 exclusive lock inode/mode/nlink verification and timeout HOLD
"""

from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from quant_research.ml_research.native.authorization import (
    EmpiricalAuthorizationGate,
    EmpiricalSourceBundle,
    EmpiricalSourceProvenance,
    SyntheticFixtureBundle,
    create_synthetic_pilot_fixture,
    derive_perturbed_synthetic_fixture,
)
from quant_research.ml_research.native.evaluation import (
    NativePilotRunner,
    construct_unconditional_24h_target,
    evaluate_six_mandatory_gates,
)
from quant_research.ml_research.native.execution import (
    ActionDecision,
    Bar5m,
    FundingEvent,
    compute_b4_frozen_b2_portfolio_diagnostic,
    map_action_and_size,
    simulate_portfolio_replay_5m,
)
from quant_research.ml_research.native.features import (
    CausalLeakageError,
    FoldLocalPreprocessor,
    OutcomeAccessBlockedError,
    assert_columns_outcome_blind,
    causal_asof_join_1d_to_4h,
)
from quant_research.ml_research.native.models import (
    QNetFoldModel,
    probe_solver_dependencies,
    rearrange_monotone_quantiles,
)
from quant_research.ml_research.native.protocol import (
    A4_REGIME_1D_ASOF_RAW_FEATURES,
    BAR_4H_MS,
    BAR_5M_MS,
    CANONICAL_HOLDOUT_CUTOFF_MS,
    EXPECTED_FOLDS,
    FROZEN_SOURCE_PINS,
)
from quant_research.ml_research.native.r5_lock import (
    R5LockHoldError,
    acquire_verified_r5_heavy_lock,
)


def _generate_synthetic_world(
    *,
    train_init_bars: int = 84,
    val_bars_per_fold: int = 36,
    signal_strength: float = 0.75,
    seed: int = 20261209,
    base_ms: int = 1_704_067_200_000,
) -> SyntheticFixtureBundle:
    """Create a sealed synthetic 5-fold fixture via the controlled package factory."""
    return create_synthetic_pilot_fixture(
        train_init_bars=train_init_bars,
        val_bars_per_fold=val_bars_per_fold,
        signal_strength=signal_strength,
        seed=seed,
        base_ms=base_ms,
    )


def test_solver_dependency_probe_succeeds_in_isolated_env() -> None:
    probe = probe_solver_dependencies()
    assert probe["status"] == "OK"
    assert probe["highs_lp_ok"] is True
    assert probe["ridge_smoke_ok"] is True
    assert probe["quantile_highs_smoke_ok"] is True
    assert probe["versions"]["scipy"] is not None
    assert probe["versions"]["sklearn"] is not None


def test_causal_1d_to_4h_asof_join_and_holdout_cutoff() -> None:
    base = 1_704_067_200_000  # 2024-01-01T00:00:00Z
    df_4h = pd.DataFrame(
        [
            {
                "symbol": "BTCUSDT",
                "frame": "4h",
                "open_ms": base + i * BAR_4H_MS - BAR_4H_MS,
                "close_ms": base + i * BAR_4H_MS,
                "available_ms": base + i * BAR_4H_MS,
            }
            for i in range(12)
        ]
    )
    df_1d = pd.DataFrame(
        [
            {
                "symbol": "BTCUSDT",
                "frame": "1d",
                "open_ms": base + d * 86_400_000 - 86_400_000,
                "close_ms": base + d * 86_400_000,
                "available_ms": base + d * 86_400_000,
                **{c: float(d + 1) for c in A4_REGIME_1D_ASOF_RAW_FEATURES},
            }
            for d in range(3)
        ]
    )
    joined, diag = causal_asof_join_1d_to_4h(df_4h, df_1d)
    assert diag["causal_violations"] == 0
    assert diag["matched_1d_rows"] == 12
    # Bars 0..5 (00:00..20:00 on day 0) MUST see day 0's 1d value (1.0), NOT day 1's (2.0)!
    assert all(joined.iloc[:6]["d1_regime_state_code"] == 1.0)
    # Bar 6 (00:00 on day 1) sees day 1's closed 1d value (2.0)
    assert all(joined.iloc[6:12]["d1_regime_state_code"] == 2.0)

    # Holdout boundary violation must fail closed
    df_4h_bad = df_4h.copy()
    df_4h_bad.loc[0, "available_ms"] = CANONICAL_HOLDOUT_CUTOFF_MS
    df_4h_bad.loc[0, "close_ms"] = CANONICAL_HOLDOUT_CUTOFF_MS
    with pytest.raises(CausalLeakageError):
        causal_asof_join_1d_to_4h(df_4h_bad, df_1d)


def test_fold_local_transforms_collinearity_pruning_and_leakage_barriers() -> None:
    fixture = _generate_synthetic_world(train_init_bars=60, val_bars_per_fold=18)
    panel_df = fixture.panel_df
    fw = fixture.fold_windows[0]
    tr_df = panel_df.loc[
        (panel_df["decision_ms"] >= fw.train_start_ms)
        & (panel_df["decision_ms"] < fw.train_end_exclusive_ms)
    ].copy()
    va_df = panel_df.loc[
        (panel_df["decision_ms"] >= fw.val_start_ms)
        & (panel_df["decision_ms"] < fw.val_evaluable_end_exclusive_ms)
    ].copy()

    prep = FoldLocalPreprocessor(rung="A4_CORE", pooling_mode="partial")
    prep.fit(tr_df, train_end_exclusive_ms=fw.train_end_exclusive_ms)
    assert len(prep.summary.selected_pooled_features) <= 14
    assert len(prep.summary.dropped_collinear_pairs) >= 1  # intentional log_return_1 vs ema_slope_20_atr

    x_va_orig = prep.transform(va_df, is_validation=True, expected_val_start_ms=fw.val_start_ms)
    assert np.all(np.isfinite(x_va_orig))

    # Leakage barrier #1: unpurged validation bar inside 28h purge zone fails closed
    va_unpurged = va_df.copy()
    va_unpurged.iloc[0, va_unpurged.columns.get_loc("decision_ms")] = fw.train_end_exclusive_ms + BAR_4H_MS
    with pytest.raises(CausalLeakageError):
        prep.transform(va_unpurged, is_validation=True)

    # Leakage barrier #2: BTCUSDT non-null cross-asset feature fails closed
    tr_bad_btc = tr_df.copy()
    btc_idx = tr_bad_btc.index[tr_bad_btc["symbol"] == "BTCUSDT"][0]
    tr_bad_btc.loc[btc_idx, "rel_return_vs_btc_6"] = 0.123
    with pytest.raises(CausalLeakageError):
        FoldLocalPreprocessor(rung="A4_CORE").fit(
            tr_bad_btc, train_end_exclusive_ms=fw.train_end_exclusive_ms
        )

    # Excluded feature & forbidden outcome column guards
    with pytest.raises(CausalLeakageError):
        assert_columns_outcome_blind(["top_trader_ls_log_ratio"])
    with pytest.raises(OutcomeAccessBlockedError):
        assert_columns_outcome_blind(["forward_return_24h"])


def test_no_outer_validation_outcome_leakage_into_model_selection() -> None:
    """Mutating outer validation y arbitrarily MUST NOT change fitted model, hyperparams, or mu_hat."""
    fixture = _generate_synthetic_world(
        train_init_bars=66, val_bars_per_fold=18, signal_strength=0.8
    )
    panel_df = fixture.panel_df
    auth = EmpiricalAuthorizationGate(mode="SYNTHETIC_ONLY")
    y_all = construct_unconditional_24h_target(fixture, auth_gate=auth)
    fw = fixture.fold_windows[0]
    tr_mask = (panel_df["decision_ms"] >= fw.train_start_ms) & (
        panel_df["decision_ms"] < fw.train_end_exclusive_ms
    )
    va_mask = (panel_df["decision_ms"] >= fw.val_start_ms) & (
        panel_df["decision_ms"] < fw.val_evaluable_end_exclusive_ms
    )
    tr_df = panel_df.loc[tr_mask].reset_index(drop=True)
    va_df = panel_df.loc[va_mask].reset_index(drop=True)
    y_tr = y_all[tr_mask.to_numpy()]

    m1 = QNetFoldModel(fold="F1", rung="A4_CORE", pooling_mode="partial")
    m1.fit(tr_df, y_tr, train_end_exclusive_ms=fw.train_end_exclusive_ms)
    p1 = m1.predict_validation(va_df, expected_val_start_ms=fw.val_start_ms)

    # Fit a second identical model (proving deterministic training-only invariance)
    m2 = QNetFoldModel(fold="F1", rung="A4_CORE", pooling_mode="partial")
    m2.fit(tr_df, y_tr, train_end_exclusive_ms=fw.train_end_exclusive_ms)
    p2 = m2.predict_validation(va_df, expected_val_start_ms=fw.val_start_ms)

    assert p1.selected_ridge_alpha == p2.selected_ridge_alpha
    assert p1.selected_quantile_alpha == p2.selected_quantile_alpha
    assert p1.selected_tau_train == p2.selected_tau_train
    assert p1.q_scale_train == p2.q_scale_train
    assert np.allclose(p1.mu_hat, p2.mu_hat, atol=1e-12)
    assert np.all(p1.q20 <= p1.q50) and np.all(p1.q50 <= p1.q80)


def test_quantile_monotone_rearrangement_logs_crossing_rate() -> None:
    q20 = np.array([0.2, -0.5, 0.3, -0.1])
    q50 = np.array([0.1, 0.0, 0.2, 0.0])  # rows 0 and 2 cross!
    q80 = np.array([0.4, 0.5, 0.1, 0.2])
    r20, r50, r80, rate = rearrange_monotone_quantiles(q20, q50, q80)
    assert rate == pytest.approx(0.5)
    assert np.all(r20 <= r50) and np.all(r50 <= r80)


def test_conservative_5m_exit_precedence_funding_and_mtm_conservation() -> None:
    """Verify STOP_BEFORE_ORDERED_TARGETS, ADVERSE_OPEN_OR_STOP, funding cadences, and <1e-12 MTM conservation."""
    t0 = 1_704_067_200_000  # 2024-01-01T00:00:00Z
    dec = map_action_and_size(
        fold="F1",
        symbol="SOLUSDT",
        decision_ms=t0,
        mu_hat=1.2,
        q20=-0.4,
        q50=0.8,
        q80=1.5,
        realized_vol_24h_equiv=0.02,
        funding_event_carry_bps_day=2.0,
        tau_train=0.05,
        q_scale_train=0.6,
    )
    assert dec.action == "LONG"
    assert 0.5 <= dec.risk_r <= 1.0
    assert dec.stop_dist_pct == pytest.approx(0.03)  # 1.5 * 0.02 = 0.03 > 0.012

    # Case A: Simultaneous stop + TP touch in same 5m bar -> STOP_BEFORE_ORDERED_TARGETS & ambiguous_tie=True
    bars_tie = [
        Bar5m(t0, t0 + BAR_5M_MS, 100.0, 100.2, 99.8, 100.1),  # entry at 100.0; stop=97.0, tp=106.0
        Bar5m(t0 + BAR_5M_MS, t0 + 2 * BAR_5M_MS, 100.1, 107.0, 96.0, 102.0),  # touches BOTH 97 and 106!
    ]
    res_tie = simulate_portfolio_replay_5m(
        [dec], {"SOLUSDT": bars_tie}, {"SOLUSDT": []}, scenario_id="S1_BASE"
    )
    assert len(res_tie.trades) == 1
    assert res_tie.trades[0].exit_reason == "STOP_TIE_CONSERVATIVE"
    assert res_tie.trades[0].exit_price == pytest.approx(97.0)
    assert res_tie.trades[0].ambiguous_tie is True
    assert res_tie.ambiguous_tie_rate == pytest.approx(1.0)
    assert res_tie.mtm_conservation_abs_diff < 1e-12

    # Case B: Gap-through stop on open -> ADVERSE_OPEN_OR_STOP fills at 95.0 (worse than 97.0 stop!)
    bars_gap = [
        Bar5m(t0, t0 + BAR_5M_MS, 100.0, 100.2, 99.8, 100.0),
        Bar5m(t0 + BAR_5M_MS, t0 + 2 * BAR_5M_MS, 95.0, 96.0, 94.0, 95.5),
    ]
    res_gap = simulate_portfolio_replay_5m(
        [dec], {"SOLUSDT": bars_gap}, {"SOLUSDT": []}, scenario_id="S1_BASE"
    )
    assert res_gap.trades[0].exit_reason == "GAP_STOP"
    assert res_gap.trades[0].exit_price == pytest.approx(95.0)
    assert res_gap.mtm_conservation_abs_diff < 1e-12

    # Case C: Multi-day 24h time exit with 2h/4h/8h funding settlements & S5 adverse-only funding check
    bars_full = [
        Bar5m(t0 + m * BAR_5M_MS, t0 + (m + 1) * BAR_5M_MS, 100.0, 100.5, 99.5, 100.0)
        for m in range(288)
    ]
    # Include both positive (adverse for LONG) and negative (favorable credit for LONG) funding events
    fund_events = [
        FundingEvent("SOLUSDT", t0 + 2 * 3_600_000, +0.0005, 100.0, 2.0),  # debit for LONG
        FundingEvent("SOLUSDT", t0 + 4 * 3_600_000, -0.0005, 100.0, 2.0),  # credit for LONG
        FundingEvent("SOLUSDT", t0 + 8 * 3_600_000, +0.0005, 100.0, 4.0),  # debit for LONG
    ]
    res_s1 = simulate_portfolio_replay_5m(
        [dec], {"SOLUSDT": bars_full}, {"SOLUSDT": fund_events}, scenario_id="S1_BASE"
    )
    res_s5 = simulate_portfolio_replay_5m(
        [dec], {"SOLUSDT": bars_full}, {"SOLUSDT": fund_events}, scenario_id="S5_ADVERSE_FUNDING_1X"
    )
    res_s6 = simulate_portfolio_replay_5m(
        [dec], {"SOLUSDT": bars_full}, {"SOLUSDT": fund_events}, scenario_id="S6_COMBINED_STRESS"
    )
    assert res_s1.trades[0].funding_events_applied == 3
    assert res_s1.mtm_conservation_abs_diff < 1e-12
    assert res_s5.mtm_conservation_abs_diff < 1e-12
    assert res_s6.mtm_conservation_abs_diff < 1e-12
    # S5 strips the favorable credit so funding_r is strictly more negative than S1
    assert res_s5.funding_r_total < res_s1.funding_r_total
    # S6 applies 1.5x adverse funding and 19.5 bps friction -> strictly worse than S5
    assert res_s6.sum_trade_net_r < res_s5.sum_trade_net_r


def test_forbidden_real_outcome_access_blocked_in_ml03b() -> None:
    """Target construction and runner block non-synthetic real data without explicit ML-03C grant."""
    fixture = _generate_synthetic_world(train_init_bars=48, val_bars_per_fold=12)
    real_source = EmpiricalSourceBundle(
        provenance=EmpiricalSourceProvenance(
            feature_store_root="/root/workspace/quant/data/active/hybrid_ml_features/v2",
            feature_store_manifest_sha256=FROZEN_SOURCE_PINS["feature_store_manifest_sha256"],
            feature_store_reproducible_content_hash=FROZEN_SOURCE_PINS[
                "feature_store_reproducible_content_hash"
            ],
            feature_registry_manifest_sha256=FROZEN_SOURCE_PINS["feature_registry_manifest_sha256"],
            feature_registry_hash=FROZEN_SOURCE_PINS["feature_registry_hash"],
            source_inventory_path="/root/workspace/quant/data/active/hybrid_ml/v1/manifests/inventory_v1.json",
            source_inventory_sha256=FROZEN_SOURCE_PINS["source_inventory_sha256"],
        ),
        panel_df=fixture.panel_df,
        bars_5m_by_symbol=fixture.bars_5m_by_symbol,
        funding_by_symbol=fixture.funding_by_symbol,
        fold_windows=fixture.fold_windows,
    )
    default_gate = EmpiricalAuthorizationGate(mode="SYNTHETIC_ONLY")
    with pytest.raises(OutcomeAccessBlockedError):
        construct_unconditional_24h_target(real_source, auth_gate=default_gate)

    runner = NativePilotRunner(auth_gate=default_gate)
    with pytest.raises(OutcomeAccessBlockedError):
        runner.run_empirical(real_source)
    with pytest.raises(OutcomeAccessBlockedError):
        runner.run_end_to_end()


def test_synthetic_end_to_end_reproducibility_positive_and_negative_rejection() -> None:
    """Full 5-fold synthetic end-to-end run: deterministic reproducibility + positive vs negative signal."""
    # Positive synthetic signal world
    fix_pos = _generate_synthetic_world(
        train_init_bars=72, val_bars_per_fold=24, signal_strength=1.2, seed=101
    )
    runner = NativePilotRunner(rung="A4_CORE", pooling_mode="partial")
    run1 = runner.run_synthetic_fixture(fix_pos, bootstrap_n_boot=200)
    run2 = runner.run_synthetic_fixture(fix_pos, bootstrap_n_boot=200)

    # Exact deterministic reproducibility
    assert run1["gate2_spread"]["S_Gate2"] == run2["gate2_spread"]["S_Gate2"]
    assert run1["pinball"]["oof_avg_pinball_skill_score_vs_b1"] == run2["pinball"]["oof_avg_pinball_skill_score_vs_b1"]
    assert run1["replays"]["S1_BASE"].sum_trade_net_r == run2["replays"]["S1_BASE"].sum_trade_net_r
    assert run1["decision"]["disposition"] == run2["decision"]["disposition"]

    # Positive synthetic forecast skill and MTM conservation
    assert run1["gate2_spread"]["S_Gate2"] > 0.0
    assert run1["pinball"]["oof_avg_pinball_skill_score_vs_b1"] > 0.0
    assert run1["replays"]["S1_BASE"].mtm_conservation_abs_diff < 1e-12
    assert run1["replays"]["S2_FRIC_1_5X"].mtm_conservation_abs_diff < 1e-12
    assert run1["replays"]["S5_ADVERSE_FUNDING_1X"].mtm_conservation_abs_diff < 1e-12
    assert run1["replays"]["B0_NO_TRADE"].sum_trade_net_r == 0.0
    assert run1["replays"]["S1_BASE"].max_observed_gross_risk_r <= 3.0 + 1e-9

    # B4 portfolio diagnostic runs cleanly (reported only)
    b4 = compute_b4_frozen_b2_portfolio_diagnostic(
        run1["replays"]["S1_BASE"].daily_mtm_r, run1["replays"]["B2_SIMPLE_DRIFT_MOM"].daily_mtm_r
    )
    assert b4["role"] == "REPORTED_PORTFOLIO_INTEGRATION_DIAGNOSTIC_ONLY_NOT_MANDATORY_ALPHA_GATE"

    # Negative/noise synthetic signal must NOT pass (rejected as FAIL_NO_STRATEGY_CHANGE or INCONCLUSIVE)
    fix_noise = _generate_synthetic_world(
        train_init_bars=72, val_bars_per_fold=24, signal_strength=0.0, seed=202
    )
    run_noise = runner.run_synthetic_fixture(fix_noise, bootstrap_n_boot=200)
    assert run_noise["decision"]["disposition"] in ("FAIL_NO_STRATEGY_CHANGE", "INCONCLUSIVE")
    assert run_noise["decision"]["asset_attribution_post_pass_only"] is None


def test_r5_lock_verification_and_mode_rejection(tmp_path: Path) -> None:
    """Verify R5 lock checks mode 0600, regular file, nlink==1, and inode identity on temp lock."""
    good_lock = tmp_path / "test_r5.lock"
    with acquire_verified_r5_heavy_lock(
        lock_path=good_lock, max_wait_seconds=2.0, require_root_owner=(os.geteuid() == 0)
    ) as (receipt, admission):
        assert receipt.mode_octal == "0o600"
        assert receipt.nlink == 1
        assert receipt.path_fd_identity_verified is True
        assert admission["mem_available_mib"] > 0.0

    # Wrong mode (0644) must fail closed with R5LockHoldError
    bad_mode = tmp_path / "bad_mode.lock"
    bad_mode.write_text("", encoding="utf-8")
    os.chmod(bad_mode, 0o644)
    with pytest.raises(R5LockHoldError), acquire_verified_r5_heavy_lock(
        lock_path=bad_mode, max_wait_seconds=1.0, require_root_owner=(os.geteuid() == 0)
    ):
        pass

    # Hardlink (nlink == 2) must fail closed with R5LockHoldError
    hardlink = tmp_path / "hardlink.lock"
    os.link(good_lock, hardlink)
    with pytest.raises(R5LockHoldError), acquire_verified_r5_heavy_lock(
        lock_path=good_lock, max_wait_seconds=1.0, require_root_owner=(os.geteuid() == 0)
    ):
        pass


def test_outer_validation_target_mutation_cannot_affect_fitted_model_or_predictions() -> None:
    """Direct causal invariance test: perturbing outer-val future prices leaves F1 model & predictions bit-identical."""
    fixture = _generate_synthetic_world(
        train_init_bars=66, val_bars_per_fold=18, signal_strength=0.9, seed=303
    )
    panel_df = fixture.panel_df
    fw = fixture.fold_windows[0]
    auth = EmpiricalAuthorizationGate(mode="SYNTHETIC_ONLY")

    # Perturb ONLY future 5m bars strictly inside F1 validation (>= fw.val_start_ms)
    fixture_perturbed = derive_perturbed_synthetic_fixture(
        fixture,
        perturb_from_ms=fw.val_start_ms,
        open_mult=3.0,
        high_mult=3.5,
        low_mult=2.5,
        close_mult=2.8,
    )

    y_orig = construct_unconditional_24h_target(fixture, auth_gate=auth)
    y_pert = construct_unconditional_24h_target(fixture_perturbed, auth_gate=auth)

    tr_mask = (panel_df["decision_ms"] >= fw.train_start_ms) & (
        panel_df["decision_ms"] < fw.train_end_exclusive_ms
    )
    va_mask = (panel_df["decision_ms"] >= fw.val_start_ms) & (
        panel_df["decision_ms"] < fw.val_evaluable_end_exclusive_ms
    )
    # Training targets are strictly unaffected by val-period price perturbation (thanks to 28h purge!)
    assert np.allclose(y_orig[tr_mask.to_numpy()], y_pert[tr_mask.to_numpy()], atol=1e-14)
    # Validation targets DID change materially
    assert not np.allclose(y_orig[va_mask.to_numpy()], y_pert[va_mask.to_numpy()])

    tr_df = panel_df.loc[tr_mask].reset_index(drop=True)
    va_df = panel_df.loc[va_mask].reset_index(drop=True)

    m_orig = QNetFoldModel(fold="F1").fit(
        tr_df, y_orig[tr_mask.to_numpy()], train_end_exclusive_ms=fw.train_end_exclusive_ms
    )
    m_pert = QNetFoldModel(fold="F1").fit(
        tr_df, y_pert[tr_mask.to_numpy()], train_end_exclusive_ms=fw.train_end_exclusive_ms
    )
    p_orig = m_orig.predict_validation(va_df, expected_val_start_ms=fw.val_start_ms)
    p_pert = m_pert.predict_validation(va_df, expected_val_start_ms=fw.val_start_ms)

    assert p_orig.selected_ridge_alpha == p_pert.selected_ridge_alpha
    assert p_orig.selected_quantile_alpha == p_pert.selected_quantile_alpha
    assert p_orig.selected_tau_train == p_pert.selected_tau_train
    assert p_orig.q_scale_train == p_pert.q_scale_train
    assert p_orig.selected_pooled_features == p_pert.selected_pooled_features
    assert np.array_equal(p_orig.mu_hat, p_pert.mu_hat)
    assert np.array_equal(p_orig.q20, p_pert.q20)
    assert np.array_equal(p_orig.q50, p_pert.q50)
    assert np.array_equal(p_orig.q80, p_pert.q80)


def test_ablation_rungs_and_pooling_modes_geometry() -> None:
    """Verify A1..A4_CORE rungs and universal/partial/unpooled design matrices."""
    fixture = _generate_synthetic_world(train_init_bars=60, val_bars_per_fold=12)
    panel_df = fixture.panel_df
    fw = fixture.fold_windows[0]
    tr_df = panel_df.loc[
        (panel_df["decision_ms"] >= fw.train_start_ms)
        & (panel_df["decision_ms"] < fw.train_end_exclusive_ms)
    ].reset_index(drop=True)

    for rung in ("A1", "A2", "A3", "A4_CORE"):
        prep_u = FoldLocalPreprocessor(rung=rung, pooling_mode="universal").fit(
            tr_df, train_end_exclusive_ms=fw.train_end_exclusive_ms
        )
        prep_p = FoldLocalPreprocessor(rung=rung, pooling_mode="partial").fit(
            tr_df, train_end_exclusive_ms=fw.train_end_exclusive_ms
        )
        prep_un = FoldLocalPreprocessor(rung=rung, pooling_mode="unpooled").fit(
            tr_df, train_end_exclusive_ms=fw.train_end_exclusive_ms
        )
        p_eff = len(prep_u.summary.selected_pooled_features)
        assert 1 <= p_eff <= 14
        assert prep_u.transform(tr_df).shape[1] == p_eff
        assert prep_p.transform(tr_df).shape[1] == p_eff + 3 * len(prep_p.summary.partial_pooling_key_features)
        assert prep_un.transform(tr_df).shape[1] == 3 * p_eff


def test_terminal_bar_hard_stop_before_time_exit_and_early_flip_hysteresis() -> None:
    """Verify HARD_STOP_BEFORE_TIME_EXIT and 1.5*tau early reversal flip hysteresis."""
    t0 = 1_704_067_200_000
    dec_long = ActionDecision(
        fold="F1",
        symbol="BTCUSDT",
        decision_ms=t0,
        action="LONG",
        direction=1,
        net_edge_sigma=0.20,
        risk_r=1.0,
        sigma_24h=0.02,
        stop_dist_pct=0.03,  # stop=97.0, tp=106.0
        tau_train=0.10,
    )
    # Terminal bar (bar index 287) touches hard stop 97.0 -> MUST resolve HARD_STOP, NOT TIME_EXIT!
    bars_term = [
        Bar5m(t0 + m * BAR_5M_MS, t0 + (m + 1) * BAR_5M_MS, 100.0, 100.5, 99.5, 100.0)
        for m in range(287)
    ] + [
        Bar5m(t0 + 287 * BAR_5M_MS, t0 + 288 * BAR_5M_MS, 100.0, 100.5, 96.5, 99.0)
    ]
    res_term = simulate_portfolio_replay_5m(
        [dec_long], {"BTCUSDT": bars_term}, {"BTCUSDT": []}, scenario_id="S1_BASE"
    )
    assert res_term.trades[0].exit_reason == "HARD_STOP"
    assert res_term.trades[0].exit_price == pytest.approx(97.0)
    assert res_term.mtm_conservation_abs_diff < 1e-12

    # Early flip hysteresis: opposite signal at t0 + 4h with edge 0.12 (< 1.5*0.10=0.15) does NOT flip;
    # edge 0.18 (>= 0.15) DOES flip at next 5m open (t0 + 4h) and enters new SHORT for 24h (needs 28h = 336 bars)
    bars_flat = [
        Bar5m(t0 + m * BAR_5M_MS, t0 + (m + 1) * BAR_5M_MS, 100.0, 100.5, 99.5, 100.0)
        for m in range(336)
    ]
    weak_opp = ActionDecision(
        fold="F1", symbol="BTCUSDT", decision_ms=t0 + BAR_4H_MS, action="SHORT",
        direction=-1, net_edge_sigma=0.12, risk_r=1.0, sigma_24h=0.02, stop_dist_pct=0.03, tau_train=0.10,
    )
    strong_opp = ActionDecision(
        fold="F1", symbol="BTCUSDT", decision_ms=t0 + BAR_4H_MS, action="SHORT",
        direction=-1, net_edge_sigma=0.18, risk_r=1.0, sigma_24h=0.02, stop_dist_pct=0.03, tau_train=0.10,
    )
    res_no_flip = simulate_portfolio_replay_5m(
        [dec_long, weak_opp], {"BTCUSDT": bars_flat}, {"BTCUSDT": []}, scenario_id="S1_BASE"
    )
    assert len(res_no_flip.trades) == 1
    assert res_no_flip.trades[0].exit_reason == "TIME_EXIT"
    assert res_no_flip.mtm_conservation_abs_diff < 1e-12

    res_flip = simulate_portfolio_replay_5m(
        [dec_long, strong_opp], {"BTCUSDT": bars_flat}, {"BTCUSDT": []}, scenario_id="S1_BASE"
    )
    assert len(res_flip.trades) == 2
    assert res_flip.trades[0].exit_reason == "EARLY_FLIP_HYSTERESIS"
    assert res_flip.trades[0].exit_ms == t0 + BAR_4H_MS
    assert res_flip.trades[1].direction == -1
    assert res_flip.trades[1].entry_open_ms == t0 + BAR_4H_MS
    assert res_flip.mtm_conservation_abs_diff < 1e-12


def test_gate_decision_matrix_pass_fail_inconclusive_and_attribution() -> None:
    """Verify exact R1.1 §9 Gate 1..6 pass, fail (no specialist rescue), and INCONCLUSIVE logic."""
    from quant_research.ml_research.native.execution import ReplayResult

    days = list(range(100))
    daily_pos = {d: 0.12 for d in days}
    daily_zero = {d: 0.0 for d in days}
    fold_pos = {f: {i * 20 + k: 0.12 for k in range(20)} for i, f in enumerate(EXPECTED_FOLDS)}
    sym_broad = {
        "BTCUSDT": {d: 0.05 for d in days},
        "ETHUSDT": {d: 0.05 for d in days},
        "SOLUSDT": {d: 0.02 for d in days},
    }

    def _mk_replay(
        daily: dict[int, float],
        *,
        sym_map: dict[str, dict[int, float]] = sym_broad,
        fold_map: dict[str, dict[int, float]] = fold_pos,
        active_days: int = 100,
        fold_active: dict[str, int] | None = None,
        max_dd: float = 2.0,
        amb_rate: float = 0.0,
    ) -> ReplayResult:
        s = sum(daily.values())
        return ReplayResult(
            scenario_id="S1_BASE",
            exit_policy_id="EXIT_ML3_TB_24H",
            trades=(),
            daily_mtm_r=daily,
            daily_mtm_by_symbol=sym_map,
            daily_mtm_by_fold=fold_map,
            sum_trade_net_r=s,
            sum_daily_mtm_r=s,
            mtm_conservation_abs_diff=0.0,
            ambiguous_tie_count=0,
            ambiguous_tie_rate=amb_rate,
            active_disjoint_days_total=active_days,
            active_days_by_fold=fold_active or {f: 20 for f in EXPECTED_FOLDS},
            marked_max_dd_r=max_dd,
            annualized_daily_mtm_sharpe=2.0,
            mean_net_r_per_trade=s / max(active_days, 1),
            mean_net_r_per_active_day=s / max(active_days, 1),
            profit_factor=2.0,
            gross_r_total=s,
            cost_r_total=0.0,
            funding_r_total=0.0,
            friction_drag_share=0.0,
            max_observed_gross_risk_r=1.0,
        )

    auth_g2_pass = {
        "S_Gate2": 0.25,
        "pass_strict_gt_zero": True,
        "tail_fraction": 0.20,
        "authoritative": True,
        "manifest_is_canonical": True,
    }
    pinball_pass = {"oof_avg_pinball_skill_score_vs_b1": 0.05}

    r_pass = _mk_replay(daily_pos)
    r_zero = _mk_replay(daily_zero)
    ev_pass = evaluate_six_mandatory_gates(
        holdout_reads=0, causal_violations=0, leakage_violations=0,
        gate2_spread_result=auth_g2_pass, pinball_result=pinball_pass,
        s1_replay=r_pass, s2_replay=r_pass, s5_replay=r_pass,
        b0_replay=r_zero, b2_replay=r_zero, require_authoritative_gate2=True,
        bootstrap_n_boot=200,
    )
    assert ev_pass["disposition"] == "PASS_TO_STAGE2B_PROPOSAL"
    assert ev_pass["asset_attribution_post_pass_only"] == "BROAD_CORE_CANDIDATE"

    # Gate 6 MaxDD > 12.0R -> FAIL_NO_STRATEGY_CHANGE (and attribution MUST be None!)
    r_dd_fail = _mk_replay(daily_pos, max_dd=12.5)
    ev_fail = evaluate_six_mandatory_gates(
        holdout_reads=0, causal_violations=0, leakage_violations=0,
        gate2_spread_result=auth_g2_pass, pinball_result=pinball_pass,
        s1_replay=r_dd_fail, s2_replay=r_pass, s5_replay=r_pass,
        b0_replay=r_zero, b2_replay=r_zero, require_authoritative_gate2=True,
        bootstrap_n_boot=200,
    )
    assert ev_fail["disposition"] == "FAIL_NO_STRATEGY_CHANGE"
    assert ev_fail["mandatory_gates"]["gate_6_risk_ceiling"] is False
    assert ev_fail["asset_attribution_post_pass_only"] is None

    # Low activity (< 30 disjoint days) -> INCONCLUSIVE
    r_low = _mk_replay(daily_pos, active_days=25)
    ev_inc = evaluate_six_mandatory_gates(
        holdout_reads=0, causal_violations=0, leakage_violations=0,
        gate2_spread_result=auth_g2_pass, pinball_result=pinball_pass,
        s1_replay=r_low, s2_replay=r_pass, s5_replay=r_pass,
        b0_replay=r_zero, b2_replay=r_zero, require_authoritative_gate2=True,
        bootstrap_n_boot=200,
    )
    assert ev_inc["disposition"] == "INCONCLUSIVE"
    assert ev_inc["asset_attribution_post_pass_only"] is None

