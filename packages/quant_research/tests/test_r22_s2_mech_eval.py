"""Offline synthetic tests for s2_mech_eval (calibration causality, block SE, controls, dV)."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime

import pytest
from quant_research._common import D
from quant_research.r22.replay_adapter import ADVERSE_PROXY_COST, BASE_PROXY_COST
from quant_research.r22.s2_mech_contracts import (
    HORIZONS_HOURS,
    MECH_ALL_FEATURE_NAMES,
    MS_4H,
    MS_DAY,
    MechClockRow,
    MechOutcome,
    make_mech_path,
    utc_year,
)
from quant_research.r22.s2_mech_eval import (
    block_mean_se,
    build_disposition_matrix,
    compute_horizon_attribution,
    compute_l1_information,
    compute_l2_lifts,
    generate_mechanism_actions,
    paired_lift_vs_activity_matched,
    spearman_ic,
)
from quant_research.r22.s2_mech_runner import render_summary_markdown


def _synthetic_eval_fixture():
    """Create a compact 2-year (2022 + 2023) synthetic 4H panel with planted positive M1 edge."""
    start_ms = int(datetime(2022, 1, 1, tzinfo=UTC).timestamp()) * 1000
    n_clocks = 365 * 6 + 180 * 6  # all of 2022 + half of 2023 (3270 4H bars)
    path_base = make_mech_path("ETHUSDT", cost=BASE_PROXY_COST)
    path_adv = make_mech_path("ETHUSDT", cost=ADVERSE_PROXY_COST)

    rows: list[MechClockRow] = []
    outcomes_base: dict[tuple[int, int, int], MechOutcome] = {}
    outcomes_adv: dict[tuple[int, int, int], MechOutcome] = {}

    for i in range(n_clocks):
        t = start_ms + i * MS_4H
        yr = utc_year(t)
        feats: dict[str, float | None] = {k: None for k in MECH_ALL_FEATURE_NAMES}
        # Plant deterministic M1 breakouts every 12 bars; half compressed (positive), half non-compressed (negative)
        is_bo = (i % 12 == 0)
        bo_dir = 1.0 if ((i // 12) % 2 == 0) else -1.0
        comp_active = 1.0 if ((i // 12) % 4 < 2) else 0.0
        comp_score = 0.85 if comp_active == 1.0 else 0.25

        feats["m1_breakout_dir_12"] = bo_dir if is_bo else 0.0
        feats["m1_breakout_dir_24"] = bo_dir if (i % 24 == 0) else 0.0
        feats["m1_prior_comp_active"] = comp_active
        feats["m1_prior_comp_score"] = comp_score + 0.05 * math.sin(i)

        # Plant M2 extreme excursions + rejections every 18 bars
        is_exc = (i % 18 == 3)
        feats["m2_excursion_dir"] = 1.0 if ((i // 18) % 2 == 0) else -1.0
        feats["m2_abs_excursion_atr"] = 2.6 if is_exc else 0.8
        feats["m2_range_zscore_4h"] = 1.4 if is_exc else 0.7
        feats["m2_rejection_ratio"] = 0.75 if (is_exc and (i // 18) % 3 != 0) else 0.2
        feats["m2_signed_rejection_score"] = (
            -feats["m2_excursion_dir"] * feats["m2_rejection_ratio"] * feats["m2_abs_excursion_atr"]
        )

        # Plant M3 composite z & price-only z
        cz = 2.0 * math.sin(i * 0.21)
        pz = 2.0 * math.cos(i * 0.19)
        feats["m3_basis_funding_composite_z"] = cz
        feats["m3_perp_ema_stretch_zscore"] = pz
        feats["m3_utc_hour"] = float((t // 3_600_000) % 24)
        feats["m3_is_settlement_clock"] = 1.0 if ((t // 3_600_000) % 24) in (0, 8, 16) else 0.0
        feats["m3_funding_interval_hours"] = 8.0

        missing = {k: (v is None) for k, v in feats.items()}
        rows.append(
            MechClockRow(
                asset="ETHUSDT",
                decision_ms=t,
                year=yr,
                perp_close=D("2000.00"),
                atr_4h=D("40.00"),
                feature_available_ms=t,
                features=feats,
                missing_flags=missing,
            )
        )

        # Outcomes: compressed breakouts win more as horizon grows (4H -> 12H -> 24H -> 48H),
        # non-compressed breakouts lose slightly, ordinary clocks average -2 USDT (costs).
        for side in (1, -1):
            for h in HORIZONS_HOURS:
                if is_bo and side == int(bo_dir):
                    base_net = (10.0 + 0.5 * h) if comp_active == 1.0 else (-12.0 - 0.1 * h)
                else:
                    base_net = -3.0 + 2.0 * math.sin(i * 0.37 + side)
                adv_net = base_net - 3.5
                for cost_name, path, val, target_map in (
                    ("BASE_PROXY", path_base, base_net, outcomes_base),
                    ("ADVERSE_PROXY", path_adv, adv_net, outcomes_adv),
                ):
                    net_d = D(f"{val:.4f}")
                    target_map[(t, side, h)] = MechOutcome(
                        asset="ETHUSDT",
                        decision_ms=t,
                        side=side,
                        horizon_hours=h,
                        cost_name=cost_name,
                        scenario_id=path.scenario_id,
                        status="FILLED",
                        feasible=True,
                        activation_ms=t + 1000,
                        maturity_ms=t + h * 3_600_000,
                        exit_reason="TIME",
                        budget=D("100"),
                        planned_qty=D("1.0"),
                        filled_qty=D("1.0"),
                        planned_risk=D("100"),
                        filled_risk=D("100"),
                        peak_risk=D("100"),
                        gross_usdt=net_d + D("3.0"),
                        fees=D("2.0"),
                        impact=D("1.0"),
                        funding=D("0.0"),
                        net_usdt=net_d,
                        net_r=net_d / D("100"),
                        capital_time=D("1000000"),
                        adverse_excursion=D("20"),
                        holding_ms=h * 3_600_000,
                        first_fill_ms=t + 1000,
                        entry_ref=D("2000.00"),
                        stop=D("1940.00") if side == 1 else D("2060.00"),
                        unsupported_reason=None,
                    )

    return rows, {"BASE_PROXY": outcomes_base, "ADVERSE_PROXY": outcomes_adv}, {
        "BASE_PROXY": path_base,
        "ADVERSE_PROXY": path_adv,
    }


def test_contiguous_block_se_vs_iid_on_autocorrelated_blocks():
    """Contiguous-block SE must properly inflate under within-block positive autocorrelation."""
    # 10 blocks of 7 days, each block has 10 identical values (+10 or -10 alternating)
    pairs = []
    for g in range(10):
        val = 10.0 if g % 2 == 0 else -10.0
        for k in range(10):
            pairs.append((g * 7 * MS_DAY + k * MS_4H, val))
    res = block_mean_se(pairs)
    assert res["n"] == 100
    assert res["blocks"] == 10
    assert res["mean"] == pytest.approx(0.0)
    # Cluster sums are +100 (5 times) and -100 (5 times):
    # ss = 10 * 100^2 = 100000; se = sqrt(100000 * 10 / 9) / 100 = sqrt(10/9) * 10 / 10 = 10 / 3 ≈ 3.3333
    # (Whereas naive i.i.d. SE would falsely report 10 / sqrt(100) = 1.0!)
    assert res["block_se"] == pytest.approx(10.0 / 3.0, rel=1e-9)
    assert res["block_se"] > 3.0  # strictly larger than i.i.d. SE = 1.0


def test_expanding_quantile_calibration_has_zero_future_fold_leakage():
    """Mutating 2023+ features must NOT alter 2023 fold thresholds (fit strictly on <2023)."""
    rows, _, _ = _synthetic_eval_fixture()
    act_a, cal_a = generate_mechanism_actions(rows)

    # Corrupt all 2023 feature values heavily
    mutated = []
    for r in rows:
        if r.year >= 2023:
            nf = dict(r.features)
            nf["m1_prior_comp_score"] = 999.0
            nf["m2_abs_excursion_atr"] = 999.0
            nf["m3_basis_funding_composite_z"] = 999.0
            mutated.append(
                MechClockRow(
                    asset=r.asset,
                    decision_ms=r.decision_ms,
                    year=r.year,
                    perp_close=r.perp_close,
                    atr_4h=r.atr_4h,
                    feature_available_ms=r.feature_available_ms,
                    features=nf,
                    missing_flags=r.missing_flags,
                )
            )
        else:
            mutated.append(r)

    _, cal_b = generate_mechanism_actions(mutated)
    # 2023 fold thresholds (index 0) MUST be 100% identical because they train ONLY on 2022!
    for key in cal_a:
        assert cal_a[key][0] == cal_b[key][0], f"Future fold leaked into 2023 calibration for {key}"
    # Ensure M1_COMP_BO_Q40 never fires in 2022 (initial training year)
    assert all(act_a["M1_COMP_BO_Q40"][r.decision_ms] == 0 for r in rows if r.year == 2022)


def test_activity_matched_horizon_attribution_and_verdicts():
    """Verify time-block ACTIVITY_MATCHED, exact dV additivity, L1/L2, and summary rendering."""
    rows, outcomes_by_cost, paths_by_cost = _synthetic_eval_fixture()
    actions, cal_log = generate_mechanism_actions(rows)

    # 1) Exact dV additivity: dV_{4->12} + dV_{12->24} + dV_{24->48} == total_4to48_joint
    ha = compute_horizon_attribution(
        rows, actions["M1_COMP_BO_GV"], outcomes_by_cost["BASE_PROXY"], paths_by_cost["BASE_PROXY"]
    )
    tot = ha["total_4to48_joint"]
    step_sum = tot["dV_4to12_joint"] + tot["dV_12to24_joint"] + tot["dV_24to48_joint"]
    assert step_sum == pytest.approx(tot["mean_dv_usdt"], abs=1e-11)
    assert ha["horizon_profile"] == "MULTI_DAY_PERSISTENT_24H_48H"

    # 2) Time-block ACTIVITY_MATCHED detects planted M1 edge cleanly
    am = paired_lift_vs_activity_matched(
        rows, actions["M1_COMP_BO_GV"], outcomes_by_cost["BASE_PROXY"], 48, paths_by_cost["BASE_PROXY"]
    )
    assert am["lift_usdt_per_clock"] is not None and am["lift_usdt_per_clock"] > 0.0
    assert am["t_stat_block"] is not None and am["t_stat_block"] > 5.0
    assert am["cand_empirical_rank_vs_shifts"] == 1.0

    # 3) Spearman IC sanity check
    assert spearman_ic([1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0],
                       [2.0, 4.0, 6.0, 8.0, 10.0, 12.0, 14.0, 16.0, 18.0, 20.0]) == pytest.approx(1.0)

    # 4) L1 + L2 + Disposition + SUMMARY.md rendering smoke check
    l1 = compute_l1_information(
        rows, actions, outcomes_by_cost["BASE_PROXY"], paths_by_cost["BASE_PROXY"]
    )
    l2 = compute_l2_lifts(rows, actions, outcomes_by_cost, paths_by_cost)
    # Planted M1_COMP_BO_GV beats M1_PEER_UNCOND_BO and CASH decisively
    assert l2["M1_COMP_BO_GV"]["by_cost"]["BASE_PROXY"]["48H"]["vs_primary_peer"]["t_stat_block"] > 5.0
    assert l2["M1_COMP_BO_GV"]["by_cost"]["BASE_PROXY"]["48H"]["vs_cash"]["t_stat_block"] > 5.0

    # Mock minimal L3 entry to verify disposition classifier + markdown renderer
    fake_l3 = {
        "M1_COMP_BO_GV@48H": {
            "arm_id": "M1_COMP_BO_GV",
            "mechanism": "M1",
            "role": "CANDIDATE",
            "horizon_hours": 48,
            "window": "DEV_2022_2026",
            "selection_reason": "test",
            "BASE_PROXY": {
                "net_return": 0.25,
                "max_drawdown": 0.05,
                "longest_completed_recovery_days": 10,
                "current_underwater_days": 0,
                "unrecovered": False,
                "capital_days": 40.0,
                "incremental_break_even_bps": 18.0,
                "mark_gap_exposed_episodes": 0,
                "activity": {
                    "intended_signals": 100,
                    "filled_trades": 80,
                    "partial_fills": 0,
                    "displaced_signals": 20,
                },
            },
            "ADVERSE_PROXY": {"net_return": 0.18},
            "adverse_minus_base_return": -0.07,
        }
    }
    disp = build_disposition_matrix("ETHUSDT", l1, l2, fake_l3)
    m1_48 = next(d for d in disp if d["mechanism"] == "M1" and d["horizon"] == "48H")
    assert m1_48["verdict"] == "Keep-as-Standalone-Rule"

    full_report = {
        "contract_version": "R22-S2-MECH-SCREENS-v1",
        "generated_at_utc": "2026-12-16T00:00:00Z",
        "manifest_sha256": "0" * 64,
        "assets_order": ["ETHUSDT"],
        "assets": {
            "ETHUSDT": {
                "feature_meta": {
                    "clock_rows_4h": len(rows),
                    "funding_settlements_read": 0,
                    "funding_late_ms_count": 0,
                    "funding_cadence_changes": [],
                },
                "tape_diagnostics": {
                    "mark_gap_windows": [],
                    "spot_missing_5m_bars": 0,
                },
                "equivalence_verification": {
                    "BASE_PROXY": {
                        "checked_pairs": 10,
                        "checked_outcomes": 40,
                        "mismatches": 0,
                        "passed": True,
                    },
                    "ADVERSE_PROXY": {
                        "checked_pairs": 10,
                        "checked_outcomes": 40,
                        "mismatches": 0,
                        "passed": True,
                    },
                },
                "calibration_log": cal_log,
                "L1": l1,
                "L2": l2,
                "L3": fake_l3,
                "disposition_matrix": disp,
            }
        },
        "disposition_matrix": disp,
    }
    # Strictly JSON serializable with allow_nan=False
    json.dumps(full_report, allow_nan=False)
    md = render_summary_markdown(full_report)
    assert "Keep-as-Standalone-Rule" in md
    assert "Disposition Matrix" in md
