"""Unit tests for ML-02A outcome-blind feasibility scanner, causal clocks, M01-M04 contracts, and replay parity."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from quant_research._common import DAY, HOUR, MINUTE, ResearchError
from quant_research.ml_research.feasibility import (
    CANONICAL_FOLDS,
    CV_START_MS,
    HOLDOUT_CUTOFF_MS,
    MAX_HOLD_MS,
    FeasibilityThresholds,
    FeatureAblationSpec,
    StoreSealVerification,
    assign_fold_eligibility,
    compute_block_and_effective_stats,
    compute_mde_sensitivity_table,
    compute_missingness_and_admission,
    evaluate_feasibility_verdict,
    generate_symbol_candidates,
    global_block_id,
    next_eligible_5m_open_ms,
    resolve_estimator_mode,
    run_blind_feasibility_scan,
    theoretical_max_48h_blocks,
)
from quant_research.records import LookaheadError

_V2_STORE_ROOT = Path("/root/workspace/quant/data/active/hybrid_ml_features/v2")


def _make_synthetic_1h_frame(
    *,
    start_open_ms: int,
    n_bars: int,
    symbol: str = "BTCUSDT",
    avail_delay_ms: int = 0,
    gap_after_index: int | None = None,
) -> pd.DataFrame:
    """Build a purely feature-only synthetic 1h frame (zero raw OHLCV price columns)."""
    fspec = FeatureAblationSpec()
    opens = np.arange(n_bars, dtype="int64") * HOUR + start_open_ms
    if gap_after_index is not None and 0 <= gap_after_index < n_bars - 1:
        # Insert a 1-hour missing bar gap after gap_after_index.
        opens[gap_after_index + 1 :] += HOUR
    closes = opens + HOUR
    avails = closes + int(avail_delay_ms)

    data: dict[str, object] = {
        "venue": ["binance"] * n_bars,
        "market_type": ["perp"] * n_bars,
        "symbol": [symbol] * n_bars,
        "frame": ["1h"] * n_bars,
        "bar_source": ["derived_from_5m"] * n_bars,
        "open_ms": opens,
        "close_ms": closes,
        "available_ms": avails,
        "bar_width_ms": np.full(n_bars, HOUR, dtype="int64"),
    }
    for pfx in ("spot", "mark", "index", "premium", "funding", "oi", "xasset_btc"):
        data[f"{pfx}_is_available"] = np.ones(n_bars, dtype=bool)
        data[f"{pfx}_age_ms"] = np.zeros(n_bars, dtype="int64")

    # Non-triggering defaults for all registered 1h features.
    for col in fspec.all_1h_feature_columns:
        if symbol == "BTCUSDT" and col in fspec.a4_cross_asset_non_btc:
            data[col] = np.full(n_bars, np.nan, dtype="float64")
        else:
            data[col] = np.full(n_bars, 0.5, dtype="float64")

    data["bb_width_pct_rank_60"] = np.full(n_bars, 0.80, dtype="float64")
    data["vol_compression_ratio_6_60"] = np.full(n_bars, 1.20, dtype="float64")
    data["donchian_pos_20"] = np.full(n_bars, 0.50, dtype="float64")
    data["log_return_1"] = np.zeros(n_bars, dtype="float64")
    data["atr_pct_14"] = np.full(n_bars, 0.0080, dtype="float64")
    return pd.DataFrame(data)


def _inject_trigger(df: pd.DataFrame, idx: int, *, side: str = "LONG") -> None:
    """Inject a causal compression at idx-1 and directional boundary release at idx."""
    df.loc[idx - 1, "bb_width_pct_rank_60"] = 0.20
    df.loc[idx - 1, "vol_compression_ratio_6_60"] = 0.70
    if side == "LONG":
        df.loc[idx, "donchian_pos_20"] = 0.95
        df.loc[idx, "log_return_1"] = 0.012
    else:
        df.loc[idx, "donchian_pos_20"] = 0.05
        df.loc[idx, "log_return_1"] = -0.012
    df.loc[idx, "atr_pct_14"] = 0.0060


# ---------------------------------------------------------------------------
# M01: Causal Clocks, Delayed Availability, Context Joins & Forbidden Columns
# ---------------------------------------------------------------------------


def test_next_eligible_5m_open_and_delayed_availability() -> None:
    t0 = 1704067200000  # 2024-01-01T00:00:00Z (exact 5m multiple)
    assert next_eligible_5m_open_ms(t0) == t0
    assert next_eligible_5m_open_ms(t0 + 1) == t0 + 5 * MINUTE
    assert next_eligible_5m_open_ms(t0 + 5_000) == t0 + 5 * MINUTE
    assert next_eligible_5m_open_ms(t0 + 5 * MINUTE) == t0 + 5 * MINUTE

    # Delayed available_ms (+15 seconds after close_ms) must shift entry to next 5m open, not close_ms.
    df = _make_synthetic_1h_frame(
        start_open_ms=CV_START_MS - 310 * HOUR,
        n_bars=340,
        symbol="ETHUSDT",
        avail_delay_ms=15_000,
    )
    _inject_trigger(df, 320, side="LONG")
    res = generate_symbol_candidates(df, symbol="ETHUSDT")
    assert len(res.events) == 1
    row = res.events.iloc[0]
    assert int(row["decision_ms"]) == int(row["close_ms"]) + 15_000
    assert int(row["actionable_ms"]) == int(row["decision_ms"])
    assert int(row["next_eligible_5m_open_ms"]) == int(row["close_ms"]) + 5 * MINUTE
    assert int(row["next_eligible_5m_open_ms"]) >= int(row["actionable_ms"])


def test_causal_guards_reject_lookahead_holdout_and_raw_prices() -> None:
    df = _make_synthetic_1h_frame(start_open_ms=CV_START_MS - 310 * HOUR, n_bars=320)

    # 1. Forbidden raw price column rejected.
    df_raw = df.copy()
    df_raw["close"] = 50000.0
    with pytest.raises(ResearchError, match="forbidden raw-price/outcome"):
        generate_symbol_candidates(df_raw, symbol="BTCUSDT")

    # 2. Lookahead available_ms < close_ms rejected.
    df_la = df.copy()
    df_la.loc[10, "available_ms"] = int(df_la.loc[10, "close_ms"]) - 1
    with pytest.raises(LookaheadError, match="available_ms < close_ms"):
        generate_symbol_candidates(df_la, symbol="BTCUSDT")

    # 3. Negative aux age rejected.
    df_neg_age = df.copy()
    df_neg_age.loc[10, "oi_age_ms"] = -1000
    with pytest.raises(LookaheadError, match="negative aux age"):
        generate_symbol_candidates(df_neg_age, symbol="BTCUSDT")

    # 4. Holdout violation rejected.
    df_holdout = _make_synthetic_1h_frame(start_open_ms=HOLDOUT_CUTOFF_MS - 5 * HOUR, n_bars=10)
    with pytest.raises(ResearchError, match="holdout cutoff"):
        generate_symbol_candidates(df_holdout, symbol="BTCUSDT")


def test_higher_frame_asof_context_never_peeks_future() -> None:
    # Build 1h frame where trigger occurs at 02:00Z; 4h bars close at 00:00Z and 04:00Z.
    start_open = CV_START_MS - 312 * HOUR
    df_1h = _make_synthetic_1h_frame(start_open_ms=start_open, n_bars=330, symbol="SOLUSDT")
    # Find index whose close_ms == CV_START_MS + 2*HOUR (02:00Z).
    target_idx = int(df_1h.index[df_1h["close_ms"] == CV_START_MS + 2 * HOUR][0])
    _inject_trigger(df_1h, target_idx, side="SHORT")

    ctx_4h = pd.DataFrame(
        {
            "close_ms": [CV_START_MS, CV_START_MS + 4 * HOUR],
            "available_ms": [CV_START_MS, CV_START_MS + 4 * HOUR],
            "regime_state_code": [-1.0, 1.0],
            "ema_slope_20_atr": [-0.5, 0.9],
            "trend_efficiency_20": [0.15, 0.85],
            "vol_overlay_code": [0.0, 1.0],
        }
    )
    res = generate_symbol_candidates(df_1h, symbol="SOLUSDT", ctx_4h=ctx_4h)
    assert len(res.events) == 1
    row = res.events.iloc[0]
    # Must join the 00:00Z bar (-1.0), NOT the 04:00Z bar (+1.0)!
    assert int(row["ctx_4h_available_ms"]) == CV_START_MS
    assert int(row["ctx_4h_available_ms"]) <= int(row["decision_ms"])
    assert float(row["ctx_4h_regime_state_code"]) == -1.0
    assert int(row["ctx_4h_age_ms"]) == 2 * HOUR


# ---------------------------------------------------------------------------
# M01: Occupancy Independence, Candidate-Anchored Cooldown & Gap/Warmup
# ---------------------------------------------------------------------------


def test_same_immutable_pool_regardless_of_occupancy_and_cooldown_anchor() -> None:
    start_open = CV_START_MS - 320 * HOUR
    df = _make_synthetic_1h_frame(start_open_ms=start_open, n_bars=370, symbol="BTCUSDT")

    # Inject triggers at +10h, +13h (within 6h -> suppressed), +16h (exact 6h -> emitted!), +20h (within 6h of +16h -> suppressed).
    base = 330
    _inject_trigger(df, base, side="LONG")
    _inject_trigger(df, base + 3, side="SHORT")
    _inject_trigger(df, base + 6, side="SHORT")
    _inject_trigger(df, base + 10, side="LONG")
    _inject_trigger(df, base + 12, side="LONG")

    res_a = generate_symbol_candidates(df, symbol="BTCUSDT")
    res_b = generate_symbol_candidates(df.copy(), symbol="BTCUSDT")

    # Exact immutable event_ids and event_hashes across arms, strictly ignoring 24h holding occupancy!
    # Notice base+6 is ONLY 6h after base (would have been blocked by 24h single-position occupancy),
    # yet MUST be emitted in the raw candidate pool because occupancy belongs only to ML-02B replay.
    assert list(res_a.events["event_id"]) == list(res_b.events["event_id"])
    assert list(res_a.events["event_hash"]) == list(res_b.events["event_hash"])
    assert len(res_a.events) == 3  # base, base+6, base+12
    assert list(res_a.events["side"]) == ["LONG", "SHORT", "LONG"]
    assert res_a.funnel["cv_cooldown_suppressed_bars"] == 2


def test_gap_and_warmup_block_candidate_generation() -> None:
    # 1. Warmup < 300 bars blocks trigger even inside CV window.
    df_short = _make_synthetic_1h_frame(start_open_ms=CV_START_MS, n_bars=100, symbol="ETHUSDT")
    _inject_trigger(df_short, 50, side="LONG")
    res_short = generate_symbol_candidates(df_short, symbol="ETHUSDT")
    assert res_short.events.empty

    # 2. Gap in trailing 20 bars blocks trigger at gap+5, allows trigger at gap+21.
    df_gap = _make_synthetic_1h_frame(
        start_open_ms=CV_START_MS - 310 * HOUR,
        n_bars=360,
        symbol="ETHUSDT",
        gap_after_index=320,
    )
    _inject_trigger(df_gap, 325, side="LONG")  # Only 5 contiguous bars after gap -> blocked
    _inject_trigger(df_gap, 345, side="LONG")  # 25 contiguous bars after gap -> allowed
    res_gap = generate_symbol_candidates(df_gap, symbol="ETHUSDT")
    assert len(res_gap.events) == 1
    assert int(res_gap.events.iloc[0]["close_ms"]) == int(df_gap.loc[345, "close_ms"])


# ---------------------------------------------------------------------------
# M03: Fold Purge, Max-Horizon Boundary Cutoff & Non-Double-Counting
# ---------------------------------------------------------------------------


def test_fold_purge_and_max_horizon_cutoff_exclusions() -> None:
    f1 = CANONICAL_FOLDS[0]
    # Construct synthetic emitted candidates at exact boundary timestamps:
    # 1) 2023-12-30T00:00Z -> entry == val_start - 48h, horizon_end == val_start - 24h -> IN train_F1
    # 2) 2023-12-30T12:00Z -> inside 48h purge zone before F1 val -> PURGED from train_F1
    # 3) 2024-06-30T00:00Z -> horizon_end == 2024-07-01T00:00Z == F1.val_end -> IN val_F1
    # 4) 2024-06-30T12:00Z -> horizon_end crosses F1.val_end -> EXCLUDED from val_F1
    # 5) 2026-04-30T12:00Z -> horizon_end crosses HOLDOUT_CUTOFF_MS -> global_eligible=False
    timestamps = [
        f1.val_start_ms - 48 * HOUR,
        f1.val_start_ms - 36 * HOUR,
        f1.val_end_ms - 24 * HOUR,
        f1.val_end_ms - 12 * HOUR,
        HOLDOUT_CUTOFF_MS - 12 * HOUR,
    ]
    rows = []
    for i, ts in enumerate(timestamps):
        ent = next_eligible_5m_open_ms(ts)
        hor = ent + MAX_HOLD_MS
        rows.append(
            {
                "event_id": f"VCR1:BTCUSDT:{ts}:LONG",
                "symbol": "BTCUSDT",
                "side": "LONG",
                "decision_ms": ts,
                "next_eligible_5m_open_ms": ent,
                "label_horizon_end_ms": hor,
                "global_block_id": global_block_id(ent),
                "global_eligible": hor <= HOLDOUT_CUTOFF_MS,
            }
        )
    ev_df = pd.DataFrame(rows)
    assigned, audit = assign_fold_eligibility(ev_df, folds=CANONICAL_FOLDS)

    assert bool(assigned.loc[0, "train_F1"]) is True
    assert bool(assigned.loc[1, "train_F1"]) is False  # purged!
    assert audit["folds"]["F1"]["train_purged_boundary"] == 1
    assert bool(assigned.loc[2, "val_F1"]) is True
    assert bool(assigned.loc[3, "val_F1"]) is False  # horizon crosses F1 end!
    assert audit["folds"]["F1"]["val_excluded_horizon_cutoff"] == 1
    assert bool(assigned.loc[4, "global_eligible"]) is False
    assert bool(assigned.loc[4, "val_F5"]) is False
    assert audit["cross_fold_val_overlap_events"] == 0


# ---------------------------------------------------------------------------
# M02 / M03: Effective Sample Bounds, Theoretical Maxima & Zero-Count Safety
# ---------------------------------------------------------------------------


def test_theoretical_maxima_and_zero_count_safe_effective_stats() -> None:
    # Exact M02 proof: F1 train theoretical max is 364 (< 400 impossible ML01 tree floor).
    assert CANONICAL_FOLDS[0].train_theoretical_max_48h_blocks == 364
    assert theoretical_max_48h_blocks(CANONICAL_FOLDS[0].val_start_ms, HOLDOUT_CUTOFF_MS - MAX_HOLD_MS) == 425
    assert theoretical_max_48h_blocks(CV_START_MS, HOLDOUT_CUTOFF_MS - MAX_HOLD_MS) == 790

    # Zero-count safety (must never raise ZeroDivisionError).
    empty_stats = compute_block_and_effective_stats(
        pd.DataFrame(),
        theoretical_max_blocks=364,
        total_1h_bars=17520,
    )
    assert empty_stats["n_raw"] == 0
    assert empty_stats["k_active_blocks"] == 0
    assert empty_stats["n_eff_blocks"] == 0.0
    assert empty_stats["deff_blind"] == 1.0
    assert empty_stats["k_kish_blocks"] == 0.0

    mde_zero = compute_mde_sensitivity_table(0.0)
    assert all(row["mde_delta_r"] is None for row in mde_zero)

    # Overlapping synthetic events in one 48h block vs disjoint events across blocks.
    t0 = CV_START_MS
    syn = pd.DataFrame(
        {
            "next_eligible_5m_open_ms": [t0, t0 + 6 * HOUR, t0 + 48 * HOUR],
            "label_horizon_end_ms": [t0 + 24 * HOUR, t0 + 30 * HOUR, t0 + 72 * HOUR],
            "global_block_id": [0, 0, 1],
        }
    )
    st = compute_block_and_effective_stats(syn, theoretical_max_blocks=10, total_1h_bars=100)
    assert st["n_raw"] == 3
    assert st["k_active_blocks"] == 2
    assert st["within_block_pair_count"] == 1
    assert st["within_block_overlapping_pair_count"] == 1
    assert st["rho_bar_fixed_24h"] == 1.0
    assert st["deff_blind"] == pytest.approx(1.5, abs=1e-6)
    assert st["n_eff_blocks"] == pytest.approx(2.0, abs=1e-6)
    assert st["n_eff_blocks"] <= st["k_active_blocks"] <= st["n_raw"]
    # Union covered hours: [0, 30h) = 30h + [48h, 72h) = 24h -> 54h / 24h = 2.25 unique 24h intervals!
    assert st["n_unique_24h"] == pytest.approx(2.25, abs=1e-4)
    assert st["max_concurrency_24h"] == 2


# ---------------------------------------------------------------------------
# M02 / M03: Missingness, Structural Nulls & Conditional A3b 75% Admission
# ---------------------------------------------------------------------------


def test_missingness_distinguishes_structural_nulls_and_freezes_a3b_train_only() -> None:
    fspec = FeatureAblationSpec()
    # Create 20 events in F1 train (10 BTC, 10 ETH) + 10 events in F1 val (all ETH).
    n_tr = 20
    n_va = 10
    n_tot = n_tr + n_va
    f1 = CANONICAL_FOLDS[0]
    dec_ms = [f1.train_start_ms + (i + 20) * DAY for i in range(n_tr)] + [
        f1.val_start_ms + (i + 5) * DAY for i in range(n_va)
    ]
    syms = ["BTCUSDT"] * 10 + ["ETHUSDT"] * 10 + ["ETHUSDT"] * 10

    ev: dict[str, object] = {
        "symbol": syms,
        "decision_ms": dec_ms,
        "global_eligible": [True] * n_tot,
    }
    for f in CANONICAL_FOLDS:
        ev[f"train_{f.fold}"] = [True] * n_tr + [False] * n_va
        ev[f"val_{f.fold}"] = ([False] * n_tr + [True] * n_va) if f.fold == "F1" else ([False] * n_tot)

    for col in fspec.all_1h_feature_columns:
        vals = np.ones(n_tot, dtype="float64")
        if col in fspec.a4_cross_asset_non_btc:
            vals[:10] = np.nan  # Honest structural null on BTCUSDT
        ev[col] = vals
    for col in fspec.a4_regime_4h_prefixed + fspec.a4_regime_1d_prefixed:
        ev[col] = np.ones(n_tot, dtype="float64")

    # Make top_trader_ls_log_ratio 55% populated in train (fails < 75%) even though 100% in val!
    ev["top_trader_ls_log_ratio"] = np.array([1.0] * 11 + [np.nan] * 9 + [1.0] * 10)
    # Make global_ls_log_ratio 90% populated in train (passes >= 75%, requires isna flag since 10% missing),
    # and set it 0% in val to prove validation never leaks into train-only admission!
    ev["global_ls_log_ratio"] = np.array([1.0] * 18 + [np.nan] * 2 + [np.nan] * 10)
    # Make taker_ls_vol_log_ratio 85% in train -> admitted with isna flag.
    ev["taker_ls_vol_log_ratio"] = np.array([1.0] * 17 + [np.nan] * 3 + [1.0] * 10)
    # Make top_trader_acct_ls_log_ratio 60% in train -> excluded.
    ev["top_trader_acct_ls_log_ratio"] = np.array([1.0] * 12 + [np.nan] * 8 + [1.0] * 10)

    ev_df = pd.DataFrame(ev)
    cal_df = pd.DataFrame(
        {
            "symbol": syms,
            "available_ms": dec_ms,
            **{c: ev[c] for c in fspec.all_1h_feature_columns},
        }
    )
    daily_df = pd.DataFrame({"available_ms": dec_ms, "realized_vol_24h_equiv": np.nan})

    rep = compute_missingness_and_admission(ev_df, cal_df, daily_1d_audit_df=daily_df)
    assert rep["core_coverage_passed"] is True
    assert rep["structural_null_audit"]["btc_self_benchmark_cross_asset"]["status"] == "VERIFIED_HONEST_NULL"
    assert rep["structural_null_audit"]["daily_realized_vol_24h_equiv"]["status"] == "VERIFIED_HONEST_NULL"
    assert set(rep["a3b_ratio_admission_summary"]["admitted_fields"]) == {
        "global_ls_log_ratio",
        "taker_ls_vol_log_ratio",
    }
    assert set(rep["a3b_ratio_admission_summary"]["excluded_fields"]) == {
        "top_trader_ls_log_ratio",
        "top_trader_acct_ls_log_ratio",
    }
    assert "isna_global_ls_log_ratio" in rep["admitted_missingness_flags_train_only"]


# ---------------------------------------------------------------------------
# M04: Classifier vs Continuous Ridge Decision Contract & Verdict Logic
# ---------------------------------------------------------------------------


def test_m04_classifier_vs_ridge_decision_contract() -> None:
    cls_res = resolve_estimator_mode(train_f1_pos_rate=0.42, inner_cv_oof_platt_slope_f1=0.85)
    assert cls_res.selected_estimator_id == "M_TIER1_ENET_LOGISTIC"
    assert cls_res.switch_triggered is False
    assert cls_res.outputs_valid_probability is True
    assert cls_res.brier_skill_applicable is True
    assert cls_res.brier_skill_status == "APPLICABLE_DIAGNOSTIC"

    # Switch triggered by severe class imbalance (< 15%).
    imb_res = resolve_estimator_mode(train_f1_pos_rate=0.11, inner_cv_oof_platt_slope_f1=0.85)
    assert imb_res.selected_estimator_id == "M_TIER1_RIDGE_NET_R"
    assert imb_res.switch_triggered is True
    assert imb_res.outputs_valid_probability is False
    assert imb_res.brier_skill_applicable is False
    assert imb_res.brier_skill_status == "NOT_APPLICABLE_CONTINUOUS_RANKER"

    # Switch triggered by non-positive inner-CV Platt slope.
    slope_res = resolve_estimator_mode(train_f1_pos_rate=0.45, inner_cv_oof_platt_slope_f1=-0.02)
    assert slope_res.selected_estimator_id == "M_TIER1_RIDGE_NET_R"
    assert slope_res.brier_skill_status == "NOT_APPLICABLE_CONTINUOUS_RANKER"


def test_verdict_classification_branches() -> None:
    good_seal = StoreSealVerification(
        store_root="/tmp/mock",
        manifest_sha256="a" * 64,
        reproducible_content_hash="b" * 64,
        registry_hash="c" * 64,
        source_manifest_sha256="d" * 64,
        total_store_partitions=1119,
        total_store_rows=2815152,
        consumed_partitions_checked=477,
        consumed_bytes_checked=1000,
        consumed_rows_declared=1000,
        checksum_mismatches=0,
        boundary_violations=0,
        passed=True,
        failure_reasons=(),
    )
    good_cov = {
        "core_coverage_passed": True,
        "core_coverage_failures": [],
        "structural_null_audit": {
            "btc_self_benchmark_cross_asset": {"unexpected_non_null_cells": 0},
            "daily_realized_vol_24h_equiv": {"unexpected_non_null_cells": 0},
        },
        "a3b_ratio_admission_summary": {
            "admitted_fields": ["global_ls_log_ratio"],
            "excluded_fields": ["top_trader_ls_log_ratio"],
        },
    }
    good_clocks = {"total_clock_or_holdout_violations": 0}
    fold_val = {
        f"F{k}": {"k_active_blocks": 30, "n_eff_blocks": 30.0, "n_raw": 60}
        for k in range(1, 6)
    }
    sym_val = {s: {"k_active_blocks": 50, "n_eff_blocks": 45.0, "n_raw": 80} for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT")}
    sym_tr = {s: {"k_active_blocks": 90, "n_eff_blocks": 85.0, "n_raw": 140} for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT")}

    # 1. T1-B READY_FOR_OWNER_REVIEW
    v_t1b = evaluate_feasibility_verdict(
        seal_verification=good_seal,
        clock_audit_summary=good_clocks,
        missingness_report=good_cov,
        fold_train_stats={"F1": {"n_eff_blocks": 180.0, "n_raw": 300, "theoretical_max_blocks": 364}},
        fold_val_stats=fold_val,
        agg_val_stats={"n_eff_blocks": 150.0, "theoretical_max_blocks": 425},
        per_symbol_val_stats=sym_val,
        per_symbol_train_f1_stats=sym_tr,
        thresholds=FeasibilityThresholds(),
    )
    assert v_t1b["verdict"] == "READY_FOR_OWNER_REVIEW"
    assert v_t1b["selected_model_tier"] == "T1_B_PARTIAL_POOL_SLOPES"

    # 2. INCONCLUSIVE_INSUFFICIENT_BLOCKS when val blocks too small
    v_inc = evaluate_feasibility_verdict(
        seal_verification=good_seal,
        clock_audit_summary=good_clocks,
        missingness_report=good_cov,
        fold_train_stats={"F1": {"n_eff_blocks": 180.0, "n_raw": 300, "theoretical_max_blocks": 364}},
        fold_val_stats=fold_val,
        agg_val_stats={"n_eff_blocks": 95.0, "theoretical_max_blocks": 425},
        per_symbol_val_stats=sym_val,
        per_symbol_train_f1_stats=sym_tr,
    )
    assert v_inc["verdict"] == "INCONCLUSIVE_INSUFFICIENT_BLOCKS"

    # 3. DATA_CONTRACT_BLOCKED on seal mismatch
    bad_seal = replace(
        good_seal,
        passed=False,
        failure_reasons=("manifest_sha256_mismatch",),
    )
    v_blk = evaluate_feasibility_verdict(
        seal_verification=bad_seal,
        clock_audit_summary=good_clocks,
        missingness_report=good_cov,
        fold_train_stats={"F1": {"n_eff_blocks": 180.0, "n_raw": 300, "theoretical_max_blocks": 364}},
        fold_val_stats=fold_val,
        agg_val_stats={"n_eff_blocks": 150.0, "theoretical_max_blocks": 425},
        per_symbol_val_stats=sym_val,
        per_symbol_train_f1_stats=sym_tr,
    )
    assert v_blk["verdict"] == "DATA_CONTRACT_BLOCKED"


# ---------------------------------------------------------------------------
# Actual Bounded Replay Reproducibility on Read-Only v2 Feature Store
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not (_V2_STORE_ROOT / "feature_store_manifest.json").is_file(),
    reason="Read-only v2 feature store not present in test environment",
)
def test_actual_bounded_v2_replay_reproducibility() -> None:
    """Verify deterministic replay reproducibility on actual BTCUSDT v2 partitions (zero outcomes)."""
    r1 = run_blind_feasibility_scan(
        _V2_STORE_ROOT,
        symbols=("BTCUSDT",),
        verify_partition_sha256=True,
        enforce_r5_admission=True,
    )
    r2 = run_blind_feasibility_scan(
        _V2_STORE_ROOT,
        symbols=("BTCUSDT",),
        verify_partition_sha256=False,
        enforce_r5_admission=False,
    )
    assert r1.seal_verification.passed is True
    assert r1.seal_verification.checksum_mismatches == 0
    assert r1.seal_verification.boundary_violations == 0
    assert r1.candidate_manifest_hash == r2.candidate_manifest_hash
    assert len(r1.events_df) == len(r2.events_df)
    assert r1.manifest_summary["clock_audit"]["total_clock_or_holdout_violations"] == 0
    assert (
        r1.coverage_and_admission["structural_null_audit"]["btc_self_benchmark_cross_asset"][
            "status"
        ]
        == "VERIFIED_HONEST_NULL"
    )
    assert (
        r1.coverage_and_admission["structural_null_audit"]["daily_realized_vol_24h_equiv"]["status"]
        == "VERIFIED_HONEST_NULL"
    )
