"""ML-03B Gate 2 regression suite: preserves all 13 R1.2.1 tests + closes F01 & F02 + 15,300-event full-scale tests.

Zero real market, feature-store, label, target, return, or outcome data is accessed.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import MappingProxyType

import pytest

from quant_research.ml_research.native.evaluation import evaluate_six_mandatory_gates
from quant_research.ml_research.native.execution import ReplayResult
from quant_research.ml_research.native.gate2 import (
    CANONICAL_MANIFEST_DIGEST,
    ExpectedEventManifest,
    FoldSpec,
    Gate2IntegrityError,
    OofEvent,
    build_canonical_manifest_from_protocol,
    build_canonical_manifest_from_r1_1,
    build_validated_manifest,
    compute_campbell_thompson_r2_oos,
    compute_canonical_gate2_quintile_spread,
    compute_oof_pinball_skill_score,
    compute_synthetic_fixture_gate2_quintile_spread,
    compute_uniqueness_weights,
    validate_oof_events_against_manifest,
)
from quant_research.ml_research.native.protocol import (
    BAR_4H_MS,
    CANONICAL_EXPECTED_FOLD_COUNTS,
    CANONICAL_EXPECTED_TOTAL,
    CANONICAL_EXPECTED_TOTAL_UNIQUENESS_MASS,
    CORE_SYMBOLS,
    EXPECTED_FOLDS,
    FROZEN_SOURCE_PINS,
    R1_1_JSON_PATH,
    sha256_file,
)


def _make_synthetic_manifest_and_events(
    bars_per_fold: int = 12,
    *,
    sign: float = 1.0,
    f5_right_censored_bars: int = 0,
    base_ms: int = 1_704_067_200_000,
) -> tuple[ExpectedEventManifest, list[OofEvent]]:
    """Purely synthetic contiguous 5-fold manifest + aligned synthetic events (zero real data)."""
    fold_specs: list[FoldSpec] = []
    cur_ms = base_ms
    for idx, f in enumerate(EXPECTED_FOLDS):
        nom_bars = bars_per_fold + (f5_right_censored_bars if idx == 4 else 0)
        nom_end = cur_ms + nom_bars * BAR_4H_MS
        eval_end = cur_ms + bars_per_fold * BAR_4H_MS
        fold_specs.append(
            FoldSpec(
                fold=f,
                val_start_ms=cur_ms,
                val_end_exclusive_ms=nom_end,
                val_evaluable_end_exclusive_ms=eval_end,
                expected_bars_per_symbol=bars_per_fold,
            )
        )
        cur_ms = nom_end

    manifest = build_validated_manifest(fold_specs, source="SYNTHETIC_UNIT_TEST")
    events: list[OofEvent] = []
    global_bar = 0
    for f_idx, f in enumerate(EXPECTED_FOLDS):
        spec = manifest.fold_specs[f]
        for t_ms in range(spec.val_start_ms, spec.val_evaluable_end_exclusive_ms, BAR_4H_MS):
            for s_idx, sym in enumerate(CORE_SYMBOLS):
                score = ((global_bar * 7 + s_idx * 13 + f_idx * 3) % 29) - 14.0
                y_val = sign * (0.1 * score) + 0.02 * (s_idx - 1)
                events.append(OofEvent(fold=f, symbol=sym, decision_ms=t_ms, mu_hat=score, y=y_val))
            global_bar += 1
    return manifest, events


def _build_full_15300_synthetic_events(
    manifest: ExpectedEventManifest,
    *,
    mode: str = "positive",
) -> list[OofEvent]:
    """Generate deterministic full 15,300-event synthetic OOF stream on canonical grid."""
    events: list[OofEvent] = []
    global_bar = 0
    sym_y = {"BTCUSDT": -2.0, "ETHUSDT": 0.0, "SOLUSDT": 5.0}
    for f_idx, f in enumerate(EXPECTED_FOLDS):
        spec = manifest.fold_specs[f]
        for t_ms in range(spec.val_start_ms, spec.val_evaluable_end_exclusive_ms, BAR_4H_MS):
            for s_idx, sym in enumerate(CORE_SYMBOLS):
                raw_score = ((global_bar * 11 + s_idx * 17 + f_idx * 5) % 97) / 48.0 - 1.0
                if mode == "positive":
                    score = raw_score
                    y_val = 0.35 * raw_score + 0.05 * math.sin(global_bar * 0.1 + s_idx)
                elif mode == "negative":
                    score = raw_score
                    y_val = -0.35 * raw_score + 0.05 * math.sin(global_bar * 0.1 + s_idx)
                elif mode == "constant":
                    score = 0.0
                    y_val = sym_y[sym]
                else:
                    raise ValueError(mode)
                events.append(OofEvent(fold=f, symbol=sym, decision_ms=t_ms, mu_hat=score, y=y_val))
            global_bar += 1
    assert len(events) == CANONICAL_EXPECTED_TOTAL
    return events


# ======================================================================================
# Part 1: All 13 Preserved R1.2 / R1.2.1 Tests (Now under deep-immutable F01/F02 guards)
# ======================================================================================


def test_01_cross_fold_uniqueness_conservation_and_interior_weight() -> None:
    manifest, events = _make_synthetic_manifest_and_events(bars_per_fold=12)
    weights = compute_uniqueness_weights(events)
    expected_total_u = (59 * 4 + 24) / 24.0
    assert sum(weights.values()) == pytest.approx(expected_total_u, abs=1e-11)

    seam_t = manifest.fold_specs["F2"].val_start_ms
    prev_seam_t = seam_t - BAR_4H_MS
    assert weights[f"BTCUSDT|{seam_t}"] == pytest.approx(1.0 / 18.0, abs=1e-12)
    assert weights[f"SOLUSDT|{prev_seam_t}"] == pytest.approx(1.0 / 18.0, abs=1e-12)

    f1_only = [e for e in events if e.fold == "F1"]
    w_f1_isolated = compute_uniqueness_weights(f1_only)
    assert w_f1_isolated[f"SOLUSDT|{prev_seam_t}"] > weights[f"SOLUSDT|{prev_seam_t}"]


def test_02_positive_vs_negative_signal_and_order_invariance() -> None:
    manifest, pos_events = _make_synthetic_manifest_and_events(bars_per_fold=10, sign=1.0)
    res_pos = compute_synthetic_fixture_gate2_quintile_spread(pos_events, manifest=manifest)
    assert res_pos["pass_strict_gt_zero"] is True
    assert res_pos["S_Gate2"] > 0.0
    assert res_pos["authoritative"] is False

    res_rev = compute_synthetic_fixture_gate2_quintile_spread(
        list(reversed(pos_events)), manifest=manifest
    )
    assert res_pos["S_Gate2"] == res_rev["S_Gate2"]

    _, neg_events = _make_synthetic_manifest_and_events(bars_per_fold=10, sign=-1.0)
    res_neg = compute_synthetic_fixture_gate2_quintile_spread(neg_events, manifest=manifest)
    assert res_neg["pass_strict_gt_zero"] is False
    assert res_neg["S_Gate2"] < 0.0


def test_03_constant_predictor_zero_spread_no_alphabetical_bias() -> None:
    manifest, template = _make_synthetic_manifest_and_events(bars_per_fold=8)
    sym_y = {"BTCUSDT": -2.0, "ETHUSDT": 0.0, "SOLUSDT": 5.0}
    events = [OofEvent(e.fold, e.symbol, e.decision_ms, 0.0, sym_y[e.symbol]) for e in template]
    res = compute_synthetic_fixture_gate2_quintile_spread(events, manifest=manifest)
    assert res["S_Gate2"] == pytest.approx(0.0, abs=1e-12)
    assert res["pass_strict_gt_zero"] is False
    for f in EXPECTED_FOLDS:
        fr = res["fold_reports"][f]
        assert fr["unique_score_count"] == 1
        assert fr["total_tied_mass_fraction"] == pytest.approx(1.0, abs=1e-12)


def test_04_single_event_fractional_boundary_split() -> None:
    manifest, template = _make_synthetic_manifest_and_events(bars_per_fold=6)
    events: list[OofEvent] = []
    per_fold_rank: dict[str, int] = {f: 0 for f in EXPECTED_FOLDS}
    for e in template:
        k = per_fold_rank[e.fold]
        per_fold_rank[e.fold] = k + 1
        events.append(OofEvent(e.fold, e.symbol, e.decision_ms, float(k), float(k * 10)))

    res = compute_synthetic_fixture_gate2_quintile_spread(events, manifest=manifest)
    expected_interior_spread = (564.0 - 48.0) / 3.6
    for f in ("F2", "F3", "F4"):
        fr = res["fold_reports"][f]
        assert fr["U_f"] == pytest.approx(1.0, abs=1e-12)
        assert fr["S_f"] == pytest.approx(expected_interior_spread, abs=1e-11)
        assert len(fr["bottom_boundary_events"]) == 1
        assert fr["bottom_boundary_events"][0][1] == pytest.approx(0.6, abs=1e-11)
        assert len(fr["top_boundary_events"]) == 1
        assert fr["top_boundary_events"][0][1] == pytest.approx(0.6, abs=1e-11)


def test_05_fail_closed_duplicate_nan_and_inf() -> None:
    manifest, base = _make_synthetic_manifest_and_events(bars_per_fold=6)

    with pytest.raises(Gate2IntegrityError) as exc_dup:
        compute_synthetic_fixture_gate2_quintile_spread(list(base) + [base[0]], manifest=manifest)
    assert exc_dup.value.disposition == "INCONCLUSIVE"

    bad_mu = list(base)
    bad_mu[0] = OofEvent(base[0].fold, base[0].symbol, base[0].decision_ms, float("nan"), base[0].y)
    with pytest.raises(Gate2IntegrityError):
        compute_synthetic_fixture_gate2_quintile_spread(bad_mu, manifest=manifest)

    bad_y = list(base)
    bad_y[1] = OofEvent(base[1].fold, base[1].symbol, base[1].decision_ms, base[1].mu_hat, float("inf"))
    with pytest.raises(Gate2IntegrityError):
        compute_synthetic_fixture_gate2_quintile_spread(bad_y, manifest=manifest)

    bad_bool = list(base)
    bad_bool[2] = OofEvent(base[2].fold, base[2].symbol, True, base[2].mu_hat, base[2].y)  # type: ignore[arg-type]
    with pytest.raises(Gate2IntegrityError):
        compute_synthetic_fixture_gate2_quintile_spread(bad_bool, manifest=manifest)


def test_06_missing_one_event_no_optional_bypass() -> None:
    manifest, base = _make_synthetic_manifest_and_events(bars_per_fold=6)

    with pytest.raises(TypeError):
        compute_synthetic_fixture_gate2_quintile_spread(base)  # type: ignore[call-arg]
    with pytest.raises(Gate2IntegrityError):
        compute_synthetic_fixture_gate2_quintile_spread(base, manifest=None)  # type: ignore[arg-type]

    dropped = base[7]
    with pytest.raises(Gate2IntegrityError) as exc:
        compute_synthetic_fixture_gate2_quintile_spread(base[:7] + base[8:], manifest=manifest)
    assert dropped.event_id in exc.value.missing_ids
    assert exc.value.disposition == "INCONCLUSIVE"


def test_07_off_grid_plus_1ms_inside_fold_and_at_boundary() -> None:
    manifest, base = _make_synthetic_manifest_and_events(bars_per_fold=6)

    mid_idx = 10
    shifted_mid = list(base)
    shifted_mid[mid_idx] = OofEvent(
        base[mid_idx].fold,
        base[mid_idx].symbol,
        base[mid_idx].decision_ms + 1,
        base[mid_idx].mu_hat,
        base[mid_idx].y,
    )
    with pytest.raises(Gate2IntegrityError):
        compute_synthetic_fixture_gate2_quintile_spread(shifted_mid, manifest=manifest)

    f2_idx = next(
        i
        for i, e in enumerate(base)
        if e.fold == "F2" and e.decision_ms == manifest.fold_specs["F2"].val_start_ms
    )
    shifted_bnd = list(base)
    shifted_bnd[f2_idx] = OofEvent(
        base[f2_idx].fold,
        base[f2_idx].symbol,
        base[f2_idx].decision_ms + 1,
        base[f2_idx].mu_hat,
        base[f2_idx].y,
    )
    with pytest.raises(Gate2IntegrityError):
        compute_synthetic_fixture_gate2_quintile_spread(shifted_bnd, manifest=manifest)


def test_08_non_core_symbol_substitution_same_row_count() -> None:
    manifest, base = _make_synthetic_manifest_and_events(bars_per_fold=6)
    substituted = list(base)
    substituted[0] = OofEvent(base[0].fold, "DOGEUSDT", base[0].decision_ms, base[0].mu_hat, base[0].y)
    assert len(substituted) == len(base)
    with pytest.raises(Gate2IntegrityError) as exc:
        compute_synthetic_fixture_gate2_quintile_spread(substituted, manifest=manifest)
    assert f"DOGEUSDT|{base[0].decision_ms}" in exc.value.unexpected_ids


def test_09_same_count_event_id_substitution_replacement() -> None:
    manifest, base = _make_synthetic_manifest_and_events(bars_per_fold=6)
    replaced = list(base)
    bogus_t = manifest.fold_specs["F1"].val_start_ms - BAR_4H_MS
    replaced[0] = OofEvent("F1", "BTCUSDT", bogus_t, base[0].mu_hat, base[0].y)
    assert len(replaced) == len(base)
    with pytest.raises(Gate2IntegrityError) as exc:
        compute_synthetic_fixture_gate2_quintile_spread(replaced, manifest=manifest)
    assert f"BTCUSDT|{bogus_t}" in exc.value.unexpected_ids


def test_10_wrong_fold_assignment_same_per_fold_counts() -> None:
    manifest, base = _make_synthetic_manifest_and_events(bars_per_fold=6)
    f1_idx = next(i for i, e in enumerate(base) if e.fold == "F1")
    f2_idx = next(i for i, e in enumerate(base) if e.fold == "F2")
    swapped = list(base)
    swapped[f1_idx] = OofEvent("F2", base[f1_idx].symbol, base[f1_idx].decision_ms, base[f1_idx].mu_hat, base[f1_idx].y)
    swapped[f2_idx] = OofEvent("F1", base[f2_idx].symbol, base[f2_idx].decision_ms, base[f2_idx].mu_hat, base[f2_idx].y)
    with pytest.raises(Gate2IntegrityError):
        compute_synthetic_fixture_gate2_quintile_spread(swapped, manifest=manifest)


def test_11_interval_start_included_and_evaluable_end_excluded() -> None:
    manifest, base = _make_synthetic_manifest_and_events(bars_per_fold=6, f5_right_censored_bars=6)
    f5 = manifest.fold_specs["F5"]
    assert f"BTCUSDT|{f5.val_start_ms}" in manifest.expected_event_ids_by_fold["F5"]
    assert f"BTCUSDT|{f5.val_evaluable_end_exclusive_ms}" not in manifest.expected_event_ids_by_fold["F5"]

    f5_idx = next(i for i, e in enumerate(base) if e.fold == "F5")
    bad_end = list(base)
    bad_end[f5_idx] = OofEvent("F5", "BTCUSDT", f5.val_evaluable_end_exclusive_ms, 0.1, 0.1)
    with pytest.raises(Gate2IntegrityError):
        compute_synthetic_fixture_gate2_quintile_spread(bad_end, manifest=manifest)


def test_12_invalid_or_misaligned_canonical_manifest_rejected() -> None:
    valid_manifest, _ = _make_synthetic_manifest_and_events(bars_per_fold=6)
    valid_specs = [valid_manifest.fold_specs[f] for f in EXPECTED_FOLDS]

    with pytest.raises(Gate2IntegrityError):
        FoldSpec("F1", valid_specs[0].val_start_ms + 1, valid_specs[0].val_end_exclusive_ms, valid_specs[0].val_evaluable_end_exclusive_ms, valid_specs[0].expected_bars_per_symbol)

    bad_seam = list(valid_specs)
    s1 = bad_seam[1]
    bad_seam[1] = FoldSpec(s1.fold, s1.val_start_ms + BAR_4H_MS, s1.val_end_exclusive_ms + BAR_4H_MS, s1.val_evaluable_end_exclusive_ms + BAR_4H_MS, s1.expected_bars_per_symbol)
    with pytest.raises(Gate2IntegrityError):
        build_validated_manifest(bad_seam)

    with pytest.raises(Gate2IntegrityError):
        FoldSpec(valid_specs[2].fold, valid_specs[2].val_start_ms, valid_specs[2].val_end_exclusive_ms, valid_specs[2].val_evaluable_end_exclusive_ms, valid_specs[2].expected_bars_per_symbol + 1)

    with pytest.raises(Gate2IntegrityError):
        build_validated_manifest(valid_specs, core_symbols=("BTCUSDT", "ETHUSDT", "DOGEUSDT"))

    cutoff_at_f5_nom_end = valid_specs[4].val_end_exclusive_ms
    with pytest.raises(Gate2IntegrityError):
        build_validated_manifest(valid_specs, holdout_cutoff_ms=cutoff_at_f5_nom_end)


def test_13_canonical_manifest_built_independently_of_observed_events() -> None:
    canonical = build_canonical_manifest_from_protocol()
    assert dict(canonical.expected_counts_by_fold) == dict(CANONICAL_EXPECTED_FOLD_COUNTS)
    assert canonical.expected_total_events == CANONICAL_EXPECTED_TOTAL
    assert canonical.manifest_digest == CANONICAL_MANIFEST_DIGEST
    assert canonical.is_canonical is True

    # F5 right-censor boundary: 2026-04-29T20:00:00Z included, 2026-04-30T00:00..20:00 excluded
    assert "BTCUSDT|1777492800000" in canonical.expected_event_ids_by_fold["F5"]
    for k in range(6):
        censored_ms = 1_777_507_200_000 + k * BAR_4H_MS
        for sym in CORE_SYMBOLS:
            assert f"{sym}|{censored_ms}" not in canonical.expected_all_event_ids

    if R1_1_JSON_PATH.is_file():
        from_r11 = build_canonical_manifest_from_r1_1(R1_1_JSON_PATH)
        assert from_r11.manifest_digest == canonical.manifest_digest
        assert from_r11.expected_total_events == CANONICAL_EXPECTED_TOTAL
        f1_start = from_r11.fold_specs["F1"].val_start_ms
        partial = [
            OofEvent("F1", sym, f1_start + k * BAR_4H_MS, 0.1 * k, 0.1 * k)
            for k in range(3)
            for sym in CORE_SYMBOLS
        ]
        with pytest.raises(Gate2IntegrityError) as exc:
            compute_canonical_gate2_quintile_spread(partial, r1_1_json_path=R1_1_JSON_PATH)
        assert len(exc.value.missing_ids) == CANONICAL_EXPECTED_FOLD_COUNTS["F1"] - len(partial)
        assert exc.value.disposition == "INCONCLUSIVE"


# ======================================================================================
# Part 2: F01 Mandatory Closure Regressions (Reproduce Sol QA 15,299 Bypass & Show Block)
# ======================================================================================


def test_f01_reproduce_prior_mutable_dict_bypass_and_verify_deep_immutability() -> None:
    """Reproduce exact Sol QA F01 bypass attack (mutating manifest nested dicts to accept 15,299 events)."""
    canonical = build_canonical_manifest_from_protocol()
    victim_id = "BTCUSDT|1704067200000"

    # Verify all mapping containers are deeply immutable MappingProxyType
    assert isinstance(canonical.fold_specs, MappingProxyType)
    assert isinstance(canonical.expected_event_ids_by_fold, MappingProxyType)
    assert isinstance(canonical.expected_fold_by_event_id, MappingProxyType)
    assert isinstance(canonical.expected_all_event_ids, frozenset)
    assert isinstance(canonical.expected_counts_by_fold, MappingProxyType)

    # Prior bypass attempt #1: mutate nested dict expected_event_ids_by_fold["F1"]
    with pytest.raises(TypeError):
        canonical.expected_event_ids_by_fold["F1"] = canonical.expected_event_ids_by_fold["F1"] - {victim_id}  # type: ignore[index]

    # Prior bypass attempt #2: delete entry from expected_fold_by_event_id
    with pytest.raises(TypeError):
        del canonical.expected_fold_by_event_id[victim_id]  # type: ignore[attr-defined]

    # Prior bypass attempt #3: replace fold_specs entry
    with pytest.raises(TypeError):
        canonical.fold_specs["F1"] = canonical.fold_specs["F2"]  # type: ignore[index]

    # Prior bypass attempt #4: construct forged 15,299-event ExpectedEventManifest directly
    forged_ids_by_fold = dict(canonical.expected_event_ids_by_fold)
    forged_ids_by_fold["F1"] = forged_ids_by_fold["F1"] - {victim_id}
    forged_fold_by_id = dict(canonical.expected_fold_by_event_id)
    del forged_fold_by_id[victim_id]
    forged_all_ids = canonical.expected_all_event_ids - {victim_id}

    with pytest.raises(Gate2IntegrityError) as exc_forge:
        ExpectedEventManifest(
            source="FORGED_15299",
            core_symbols=canonical.core_symbols,
            bar_width_ms=canonical.bar_width_ms,
            horizon_ms=canonical.horizon_ms,
            holdout_cutoff_ms=canonical.holdout_cutoff_ms,
            fold_specs=dict(canonical.fold_specs),
            expected_event_ids_by_fold=forged_ids_by_fold,
            expected_fold_by_event_id=forged_fold_by_id,
            expected_all_event_ids=forged_all_ids,
        )
    assert exc_forge.value.disposition == "INCONCLUSIVE"
    assert exc_forge.value.error_code == "FORGED_OR_PARTIAL_MANIFEST"

    # Prior bypass attempt #5: force-mutate frozen dataclass via object.__setattr__ to sneak 15,299 events
    tampered = build_canonical_manifest_from_protocol()
    events_15300 = _build_full_15300_synthetic_events(canonical, mode="positive")
    events_15299 = [e for e in events_15300 if e.event_id != victim_id]
    assert len(events_15299) == 15_299

    object.__setattr__(tampered, "expected_all_event_ids", forged_all_ids)
    object.__setattr__(tampered, "expected_event_ids_by_fold", MappingProxyType(forged_ids_by_fold))
    object.__setattr__(tampered, "expected_fold_by_event_id", MappingProxyType(forged_fold_by_id))

    with pytest.raises(Gate2IntegrityError) as exc_tamper:
        validate_oof_events_against_manifest(events_15299, tampered, require_canonical=False)
    assert exc_tamper.value.error_code == "MANIFEST_TAMPERING_DETECTED"
    assert exc_tamper.value.disposition == "INCONCLUSIVE"


def test_f01_authoritative_entry_rejects_custom_manifest_and_tampered_r1_1_pin(tmp_path: Path) -> None:
    """Authoritative entry rejects custom manifest overrides and tampered R1.1 source JSON."""
    small_manifest, small_events = _make_synthetic_manifest_and_events(bars_per_fold=6)

    # Attempt to pass custom manifest to authoritative production entry
    with pytest.raises(Gate2IntegrityError) as exc_custom:
        compute_canonical_gate2_quintile_spread(small_events, manifest=small_manifest)
    assert exc_custom.value.error_code == "CUSTOM_MANIFEST_PROHIBITED"
    assert exc_custom.value.disposition == "INCONCLUSIVE"

    # Attempt to point authoritative entry at a forged/modified R1.1 JSON
    forged_json = tmp_path / "forged_r1_1.json"
    forged_json.write_text(json.dumps({"tampered": True}), encoding="utf-8")
    with pytest.raises(Gate2IntegrityError) as exc_pin:
        compute_canonical_gate2_quintile_spread(small_events, r1_1_json_path=forged_json)
    assert exc_pin.value.error_code == "SOURCE_PIN_MISMATCH"
    assert exc_pin.value.disposition == "INCONCLUSIVE"

    # Attempt to mark a non-canonical synthetic manifest as is_canonical=True
    with pytest.raises(Gate2IntegrityError) as exc_fake_canon:
        build_validated_manifest(
            [small_manifest.fold_specs[f] for f in EXPECTED_FOLDS],
            is_canonical=True,
            source_sha256=FROZEN_SOURCE_PINS["r1_1_prereg_json_sha256"],
        )
    assert exc_fake_canon.value.error_code == "FORGED_CANONICAL_MANIFEST"


def test_f01_f02_synthetic_helper_cannot_satisfy_authoritative_gate_evaluator() -> None:
    """Non-authoritative synthetic fixture Gate 2 output is rejected by authoritative evaluator."""
    manifest, events = _make_synthetic_manifest_and_events(bars_per_fold=8, sign=1.0)
    syn_res = compute_synthetic_fixture_gate2_quintile_spread(events, manifest=manifest)
    assert syn_res["authoritative"] is False
    assert syn_res["evaluation_mode"] == "SYNTHETIC_FIXTURE_ONLY"

    dummy_replay = ReplayResult(
        scenario_id="S1_BASE",
        exit_policy_id="EXIT_ML3_TB_24H",
        trades=(),
        daily_mtm_r={0: 0.0},
        daily_mtm_by_symbol={s: {0: 0.0} for s in CORE_SYMBOLS},
        daily_mtm_by_fold={f: {0: 0.0} for f in EXPECTED_FOLDS},
        sum_trade_net_r=0.0,
        sum_daily_mtm_r=0.0,
        mtm_conservation_abs_diff=0.0,
        ambiguous_tie_count=0,
        ambiguous_tie_rate=0.0,
        active_disjoint_days_total=50,
        active_days_by_fold={f: 10 for f in EXPECTED_FOLDS},
        marked_max_dd_r=1.0,
        annualized_daily_mtm_sharpe=1.0,
        mean_net_r_per_trade=0.1,
        mean_net_r_per_active_day=0.1,
        profit_factor=1.5,
        gross_r_total=1.0,
        cost_r_total=-0.1,
        funding_r_total=0.0,
        friction_drag_share=0.1,
        max_observed_gross_risk_r=1.0,
    )
    with pytest.raises(Gate2IntegrityError) as exc:
        evaluate_six_mandatory_gates(
            holdout_reads=0,
            causal_violations=0,
            leakage_violations=0,
            gate2_spread_result=syn_res,
            pinball_result={"oof_avg_pinball_skill_score_vs_b1": 0.1},
            s1_replay=dummy_replay,
            s2_replay=dummy_replay,
            s5_replay=dummy_replay,
            b0_replay=dummy_replay,
            b2_replay=dummy_replay,
            require_authoritative_gate2=True,
        )
    assert exc.value.error_code == "NON_AUTHORITATIVE_GATE2_RESULT"


# ======================================================================================
# Part 3: F02 Mandatory Closure Regressions (tail_fraction strictly fixed at 0.20)
# ======================================================================================


@pytest.mark.parametrize(
    "bad_tail",
    [0.30, 0.19, 0.21, 0.2000001, 0.10, 0.50, 0.0, -0.20, float("nan"), float("inf"), True, None, "0.20"],
)
def test_f02_rejects_non_020_tail_fraction_on_canonical_and_synthetic_apis(bad_tail: object) -> None:
    manifest, events = _make_synthetic_manifest_and_events(bars_per_fold=6, sign=1.0)

    with pytest.raises(Gate2IntegrityError) as exc_canon:
        compute_canonical_gate2_quintile_spread(events, tail_fraction=bad_tail)  # type: ignore[arg-type]
    assert exc_canon.value.error_code == "INVALID_TAIL_FRACTION"
    assert exc_canon.value.disposition == "INCONCLUSIVE"

    with pytest.raises(Gate2IntegrityError) as exc_syn:
        compute_synthetic_fixture_gate2_quintile_spread(
            events, manifest=manifest, tail_fraction=bad_tail  # type: ignore[arg-type]
        )
    assert exc_syn.value.error_code == "INVALID_TAIL_FRACTION"
    assert exc_syn.value.disposition == "INCONCLUSIVE"


# ======================================================================================
# Part 4: Full 15,300-Event Canonical Synthetic Positive/Negative/Constant + Stability
# ======================================================================================


def test_full_15300_canonical_positive_negative_constant_and_uniqueness_mass() -> None:
    """Reproduce full 15,300-event synthetic signals, exact uniqueness mass 850.8333333333333, and 0.20 parity."""
    canonical = build_canonical_manifest_from_protocol()
    pos_events = _build_full_15300_synthetic_events(canonical, mode="positive")
    neg_events = _build_full_15300_synthetic_events(canonical, mode="negative")
    const_events = _build_full_15300_synthetic_events(canonical, mode="constant")

    # Verify exact uniqueness mass = 850 + 5/6 = 850.8333333333333
    weights = compute_uniqueness_weights(pos_events)
    assert len(weights) == CANONICAL_EXPECTED_TOTAL
    assert sum(weights.values()) == pytest.approx(CANONICAL_EXPECTED_TOTAL_UNIQUENESS_MASS, abs=1e-10)

    # If immutable R1.1 JSON is accessible on host, exercise authoritative production entry directly!
    if R1_1_JSON_PATH.is_file():
        assert sha256_file(R1_1_JSON_PATH) == FROZEN_SOURCE_PINS["r1_1_prereg_json_sha256"]
        res_pos_default = compute_canonical_gate2_quintile_spread(pos_events)
        res_pos_explicit_020 = compute_canonical_gate2_quintile_spread(pos_events, tail_fraction=0.20)
        assert res_pos_default == res_pos_explicit_020
        assert res_pos_default["authoritative"] is True
        assert res_pos_default["manifest_is_canonical"] is True
        assert res_pos_default["manifest_total_events"] == CANONICAL_EXPECTED_TOTAL
        assert res_pos_default["tail_fraction"] == 0.20
        assert res_pos_default["denominator"] == pytest.approx(850.8333333333333, abs=1e-10)
        assert res_pos_default["S_Gate2"] > 0.0
        assert res_pos_default["pass_strict_gt_zero"] is True

        res_neg = compute_canonical_gate2_quintile_spread(neg_events)
        assert res_neg["S_Gate2"] < 0.0
        assert res_neg["pass_strict_gt_zero"] is False
        assert res_neg["S_Gate2"] == pytest.approx(-res_pos_default["S_Gate2"], abs=1e-2)

        res_const = compute_canonical_gate2_quintile_spread(const_events)
        assert res_const["S_Gate2"] == pytest.approx(0.0, abs=1e-12)
        assert res_const["pass_strict_gt_zero"] is False

        # Missing 1 event out of 15,300 fails closed on authoritative entry
        with pytest.raises(Gate2IntegrityError) as exc_15299:
            compute_canonical_gate2_quintile_spread(pos_events[:-1])
        assert pos_events[-1].event_id in exc_15299.value.missing_ids
        assert exc_15299.value.disposition == "INCONCLUSIVE"
    else:
        # Offline fallback inside sandbox: verify through validated canonical manifest
        res_pos = compute_synthetic_fixture_gate2_quintile_spread(pos_events, manifest=canonical)
        res_neg = compute_synthetic_fixture_gate2_quintile_spread(neg_events, manifest=canonical)
        res_const = compute_synthetic_fixture_gate2_quintile_spread(const_events, manifest=canonical)
        assert res_pos["denominator"] == pytest.approx(850.8333333333333, abs=1e-10)
        assert res_pos["S_Gate2"] > 0.0 and res_pos["pass_strict_gt_zero"] is True
        assert res_neg["S_Gate2"] < 0.0 and res_neg["pass_strict_gt_zero"] is False
        assert res_const["S_Gate2"] == pytest.approx(0.0, abs=1e-12)
        assert res_const["pass_strict_gt_zero"] is False


def test_pinball_skill_score_and_brier_prohibition() -> None:
    y = [0.5, -0.4, 1.2, -0.9, 0.3, -0.2, 0.8, -0.7]
    good_q = {
        0.20: [v - 0.15 for v in y],
        0.50: [v * 0.9 for v in y],
        0.80: [v + 0.15 for v in y],
    }
    b1_q = {
        0.20: [-0.6] * len(y),
        0.50: [0.0] * len(y),
        0.80: [0.6] * len(y),
    }
    res = compute_oof_pinball_skill_score(y, good_q, b1_q)
    assert res["oof_avg_pinball_skill_score_vs_b1"] > 0.0
    assert res["pass_strict_gt_zero"] is True

    r2 = compute_campbell_thompson_r2_oos(y, [v * 0.9 for v in y], [0.0] * len(y))
    assert r2 > 0.0

    # Brier explicitly prohibited on continuous outputs (M04)
    with pytest.raises(Gate2IntegrityError) as exc:
        compute_oof_pinball_skill_score(y, good_q, b1_q, metric_name="oof_brier_skill_score")
    assert exc.value.error_code == "BRIER_PROHIBITED"
