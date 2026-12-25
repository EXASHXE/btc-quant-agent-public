"""Synthetic integration tests for WP3-C unified evaluation, Track A+B, and ledger."""

from __future__ import annotations

import json
from dataclasses import replace
from math import exp, isclose, sqrt

import numpy as np
import pytest
from quant_research._common import DAY, HOUR, MINUTE, D, ResearchError
from quant_research.v2 import ledger
from quant_research.v2.contracts import Pool
from quant_research.v2.economics import Mark, Settlement
from quant_research.v2.r21_eval import (
    ARCHIVED_CONTINUOUS_EXPLORED,
    ARCHIVED_DISCRETE_EXPLORED,
    ARCHIVED_M_GLOBAL,
    append_r21_ledger_shard_row,
    b_risk_claim_contrasts,
    block_bootstrap_bounds,
    break_even_cost_multiplier,
    build_r21_ledger_row,
    build_r21_manifest,
    check_open_risk_gaps,
    excess_loss,
    intersect_daily_calendars,
    leave_one_quarter_out,
    long_run_variance_omega,
    nav_drawdown,
    paired_contrast,
    reconcile_scoring_decisions,
    required_calendar_days,
    simultaneous_block_maxima,
    utility,
    validate_r21_ledger_shards,
)
from quant_research.v2.r21_learner import SCORE_START_MS
from quant_research.v2.r21_track_a import (
    BTC,
    CAPITAL,
    STEP,
    Arm,
    DailyNavSeries,
    ExecutionBar,
    Market,
    Opportunity,
    OpportunityTape,
    reconcile,
    rule_hash,
    run_track_a,
)
from quant_research.v2.r21_track_b import (
    BARS_PER_DAY,
    Bar5m,
    PolicyB,
    TrackBMarket,
    run_scaled_parent,
    run_track_b,
)

S = SCORE_START_MS  # 2023-01-01 00:00 UTC


def _daily_series(
    returns: list[float | None],
    *,
    start_ms: int = S,
    valid: list[bool] | None = None,
    open_risk: list[bool] | None = None,
    reasons: list[str] | None = None,
    fee: float = 0.0,
    slip: float = 0.0,
    funding: float = 0.0,
) -> DailyNavSeries:
    n = len(returns)
    dates = tuple(start_ms + i * DAY for i in range(n))
    v_flags = tuple(True if valid is None else valid[i] for i in range(n))
    a_flags = tuple(
        (returns[i] is not None and returns[i] != 0.0) if open_risk is None else open_risk[i]
        for i in range(n)
    )
    r_reasons = tuple(
        ("" if v_flags[i] else "GAP") if reasons is None else reasons[i] for i in range(n)
    )
    nav = CAPITAL
    nav_starts: list[D | None] = []
    nav_ends: list[D | None] = []
    daily_rets: list[D | None] = []
    turnovers: list[D | None] = []
    fees_list: list[D | None] = []
    slips_list: list[D | None] = []
    funds_list: list[D | None] = []
    gross_list: list[D | None] = []
    for i in range(n):
        if not v_flags[i] or returns[i] is None:
            nav_starts.append(None)
            nav_ends.append(None)
            daily_rets.append(None)
            turnovers.append(None)
            fees_list.append(None)
            slips_list.append(None)
            funds_list.append(None)
            gross_list.append(None)
        else:
            r_dec = D(str(returns[i]))
            end_nav = nav * (D(1) + r_dec)
            fee_d = D(str(fee))
            slip_d = D(str(slip))
            fund_d = D(str(funding))
            gross_d = end_nav - nav + fee_d + slip_d - fund_d
            nav_starts.append(nav)
            nav_ends.append(end_nav)
            daily_rets.append(r_dec)
            turnovers.append(D("0.1") if (fee_d > 0 or slip_d > 0) else D(0))
            fees_list.append(fee_d)
            slips_list.append(slip_d)
            funds_list.append(fund_d)
            gross_list.append(gross_d)
            nav = end_nav
    return DailyNavSeries(
        dates,
        v_flags,
        r_reasons,
        a_flags,
        tuple(nav_starts),
        tuple(nav_ends),
        tuple(daily_rets),
        tuple(turnovers),
        tuple(fees_list),
        tuple(slips_list),
        tuple(funds_list),
        tuple(gross_list),
    )


def _track_b_market(start_ms: int, end_ms: int) -> TrackBMarket:
    first_open = start_ms - 30 * DAY - 4 * HOUR - STEP
    bars: list[Bar5m] = []
    marks: list[Mark] = []
    price = 20000.0
    cur = first_open
    k = 0
    while cur < end_ms:
        day_idx = (cur - start_ms) // DAY
        sigma = 0.018 if day_idx % 3 != 0 else 0.032
        drift = 0.004 if day_idx % 5 < 3 else -0.005
        step_lr = drift / BARS_PER_DAY + (1.0 if k % 2 == 0 else -1.0) * sigma / sqrt(BARS_PER_DAY)
        o_px = D(f"{price:.2f}")
        price = price * exp(step_lr)
        c_px = D(f"{price:.2f}")
        bars.append(Bar5m(cur, o_px, c_px))
        if max(start_ms, SCORE_START_MS) <= cur < end_ms:
            marks.append(Mark(cur, cur, o_px, "SYN"))
        cur += STEP
        k += 1
    return TrackBMarket(start_ms, end_ms, tuple(bars), tuple(marks), (), ())


def _track_a_signal(t: int, side: int = 1, confirmation: str = "0.5") -> Opportunity:
    return Opportunity(
        rule_hash=rule_hash(BTC),
        symbol=BTC,
        decision_ms=t,
        side=side,
        close=D("100.00"),
        atr_pct_14=D("0.002"),
        strength=(D("3.0"),),
        invalidation=None,
        confirmation=D(confirmation),
        compression=D("0.6"),
        signed_slope=D("0.3"),
    )


def _track_a_market(
    events: list[Opportunity],
    bars: list[ExecutionBar],
    *,
    start_ms: int,
    end_ms: int,
    settlements: list[Settlement] = (),
) -> Market:
    mark_times = (
        {b.open_ms for b in bars}
        | {b.open_ms + STEP for b in bars}
        | {e.decision_ms for e in events}
        | {s.time_ms // STEP * STEP for s in settlements}
    )
    marks = tuple(
        Mark(t, t, D("100.00"), "SYN") for t in sorted(mark_times) if start_ms <= t < end_ms
    )
    ft = tuple(sorted(s.time_ms for s in settlements))
    return Market(
        BTC,
        start_ms,
        end_ms,
        tuple(sorted(bars, key=lambda b: b.open_ms)),
        marks,
        tuple(settlements),
        ft,
    )


def test_end_to_end_track_a_and_track_b_calendar_sync_and_open_risk_gap_invalidation():
    end_ms = S + 10 * DAY

    # 1. Track A clean A0 run and Track B BD/BT/BH/scaled_BD runs over exact same 10-day window.
    op0 = _track_a_signal(S + HOUR, side=1)
    entry0 = op0.decision_ms + 15 * MINUTE
    bar_win = ExecutionBar(entry0, D("100.00"), D("102.00"), D("99.80"))
    m_a_clean = _track_a_market([op0], [bar_win], start_ms=S, end_ms=end_ms)
    a0_clean = run_track_a(OpportunityTape(BTC, (op0,), ()), m_a_clean, Arm.A0)
    assert a0_clean.status == "OK"

    m_b = _track_b_market(S, end_ms)
    bd = run_track_b(m_b, PolicyB.BD)
    bt = run_track_b(m_b, PolicyB.BT)
    bh = run_track_b(m_b, PolicyB.BH)
    scaled_bd = run_scaled_parent(m_b, candidate=bt, parent=bd)
    assert bd.status == "OK" and bt.status == "OK" and bh.status == "OK"

    cal = intersect_daily_calendars(
        {
            "A0": a0_clean.daily,
            "BD": bd.daily,
            "BT": bt.daily,
            "BH": bh.daily,
            "S_BD": scaled_bd.daily,
        },
        start_ms=S,
        end_ms=end_ms,
    )
    assert cal.valid_for_comparison is True
    assert cal.gap_report.is_clean is True
    assert len(cal.common_dates) == 10
    # Track A is flat on 9 of 10 days -> flat days preserved!
    assert cal.synchronized_for("A0").n_flat_days >= 8
    assert cal.native_for("BD") == cal.synchronized_for("BD")

    # Blueprint §5 Track B risk utility contrasts work seamlessly on synchronized calendar.
    loss_red, give_up = b_risk_claim_contrasts(
        cal, "BT", "S_BD", "BD", loss_reduction_hurdle=0.0, give_up_tolerance=0.001
    )
    assert loss_red.kind == "excess_loss_reduction"
    assert give_up.kind == "give_up" and give_up.null_margin == -0.001

    # 2. Track A NB-02 AMBIGUOUS_OFFGRID_FUNDING HOLD MUST fail open-risk gap check BEFORE intersection!
    collision = Settlement(entry0 + 17, D("0.001"), "offgrid_actual")
    bar_hit_stop = ExecutionBar(entry0, D("100.00"), D("100.10"), D("98.50"))
    m_a_hold = _track_a_market(
        [op0], [bar_hit_stop], start_ms=S, end_ms=end_ms, settlements=[collision]
    )
    a0_hold = run_track_a(OpportunityTape(BTC, (op0,), ()), m_a_hold, Arm.A0)
    assert a0_hold.status == "HOLD"
    assert a0_hold.holds[0].reason == "AMBIGUOUS_OFFGRID_FUNDING"

    gap_report = check_open_risk_gaps({"A0_HOLD": a0_hold.daily, "BD": bd.daily})
    assert gap_report.has_open_risk_gap is True
    assert S in gap_report.affected_dates
    assert any(g.reason == "AMBIGUOUS_OFFGRID_FUNDING" for g in gap_report.gaps)

    # Intersecting refuses to splice away the loss!
    bad_cal = intersect_daily_calendars({"A0_HOLD": a0_hold.daily, "BD": bd.daily})
    assert bad_cal.valid_for_comparison is False
    assert bad_cal.common_dates == ()
    assert bad_cal.gap_report.has_open_risk_gap is True
    with pytest.raises(ResearchError):
        b_risk_claim_contrasts(bad_cal, "A0_HOLD", "BD", "BD")

    # 3. Contrast with a flat-day gap (open_risk_on_day=False): calendar intersection succeeds & restarts drawdown!
    s_with_flat_gap = _daily_series(
        [0.10, -0.10, None, -0.20, 0.05],
        valid=[True, True, False, True, True],
        open_risk=[True, True, False, True, True],
    )
    s_clean = _daily_series([0.01, 0.02, 0.03, 0.01, -0.02])
    flat_cal = intersect_daily_calendars({"G": s_with_flat_gap, "C": s_clean})
    assert flat_cal.valid_for_comparison is True
    assert len(flat_cal.common_dates) == 4
    # Segment 1 [0.10, -0.10] has mdd = 0.10; gap restarts wealth at 1.0; Segment 2 [-0.20, 0.05] has mdd = 0.20.
    assert isclose(flat_cal.synchronized_for("G").max_drawdown, 0.20, rel_tol=1e-12)
    # Without restarting across the gap, drawdown would be 1 - (1.10*0.90*0.80)/1.10 = 0.28.
    assert isclose(float(nav_drawdown([0.10, -0.10, -0.20, 0.05]).max()), 0.28, rel_tol=1e-12)
    # Native vs synchronized differ for C because day 2 (+0.03) was dropped in intersection.
    assert flat_cal.native_for("C").n_days == 5 and flat_cal.synchronized_for("C").n_days == 4
    assert (
        flat_cal.native_for("C").mean_daily_return
        != flat_cal.synchronized_for("C").mean_daily_return
    )


def test_excess_loss_utility_lrv_omega_effective_days_and_blueprint_s5_duration():
    # Verify exact excess loss l(r) = max(0, -r - 0.01) and utility U = r - l(r).
    r = np.array([0.02, -0.005, -0.01, -0.03])
    np.testing.assert_allclose(excess_loss(r), [0.0, 0.0, 0.0, 0.02], atol=1e-15)
    np.testing.assert_allclose(utility(r), [0.02, -0.005, -0.01, -0.05], atol=1e-15)

    # Exact Blueprint §5 duration arithmetic:
    # At one-sided alpha*=0.025, 80% power, excesses of 0.10 and 0.20 paired SDs -> ~785 and ~197 days!
    d_010 = required_calendar_days(
        omega=1.0, plausible_mean_d=0.10, null_margin=0.0, alpha_star=0.025, power=0.80
    )
    d_020 = required_calendar_days(
        omega=1.0, plausible_mean_d=0.20, null_margin=0.0, alpha_star=0.025, power=0.80
    )
    assert d_010.supported is True and d_010.calendar_days_ceil == 785
    assert isclose(d_010.calendar_days, 784.88797, rel_tol=1e-5)
    assert d_020.supported is True and d_020.calendar_days_ceil == 197
    assert isclose(d_020.calendar_days, 196.22199, rel_tol=1e-5)

    # Scale invariance: sigma=0.02 -> omega=0.0004, excess=0.10*0.02=0.002 -> identical 785 days!
    d_scaled = required_calendar_days(
        omega=0.02**2, plausible_mean_d=0.002, null_margin=0.0, alpha_star=0.025, power=0.80
    )
    assert d_scaled.calendar_days_ceil == 785

    # No-benefit case (plausible <= null_margin) and non-positive omega fail closed.
    no_ben = required_calendar_days(omega=1.0, plausible_mean_d=0.0, null_margin=0.0)
    assert no_ben.supported is False and no_ben.reason == "NO_POSITIVE_EXCESS"
    bad_om = required_calendar_days(omega=0.0, plausible_mean_d=0.1)
    assert bad_om.supported is False and bad_om.reason == "NONPOSITIVE_OMEGA"

    # Long-run variance Omega & effective days: i.i.d. vs positive autocorrelation vs negative autocorrelation vs zero var.
    dates = [S + i * DAY for i in range(120)]
    rng = np.random.default_rng(42)
    iid = rng.normal(0.0, 0.01, size=120)
    lrv_bw0 = long_run_variance_omega(dates, iid, bandwidth=0)
    assert lrv_bw0.supported is True
    assert isclose(lrv_bw0.omega, lrv_bw0.sample_var, rel_tol=1e-12)
    assert isclose(lrv_bw0.effective_days, 120.0, rel_tol=1e-12)

    # Strong positive AR(1) autocorrelation -> Omega > Var(d) -> effective_days < n.
    ar_pos = np.empty(120)
    ar_pos[0] = 0.0
    for i in range(1, 120):
        ar_pos[i] = 0.85 * ar_pos[i - 1] + iid[i]
    lrv_pos = long_run_variance_omega(dates, ar_pos, bandwidth=6)
    assert lrv_pos.supported is True
    assert lrv_pos.omega > lrv_pos.sample_var
    assert lrv_pos.effective_days < 120.0

    # Negative autocorrelation -> Omega < Var(d) -> effective_days capped at n.
    alt = np.array([0.01 if i % 2 == 0 else -0.01 for i in range(120)])
    lrv_neg = long_run_variance_omega(dates, alt, bandwidth=1)
    assert lrv_neg.supported is True
    assert lrv_neg.omega < lrv_neg.sample_var
    assert lrv_neg.effective_days == 120.0

    # Zero variance fails closed as unsupported.
    lrv_zero = long_run_variance_omega(dates, np.zeros(120))
    assert (
        lrv_zero.supported is False
        and lrv_zero.reason == "ZERO_VARIANCE"
        and lrv_zero.effective_days == 0.0
    )


def test_gap_respecting_block_bootstrap_simultaneous_maxima_loqo_and_breakeven():
    # Two segments separated by a calendar gap: 45 days + gap + 45 days = 90 days across 2 quarters.
    dates = [S + i * DAY for i in range(45)] + [S + (50 + i) * DAY for i in range(45)]
    rng = np.random.default_rng(12345)
    d1 = rng.normal(0.004, 0.006, size=90)
    d2 = 0.6 * d1 + rng.normal(0.001, 0.005, size=90)
    d_zero = np.zeros(90)

    c1 = paired_contrast(dates, d1, kind="economic_value", null_margin=0.0, name="C1")
    c2 = paired_contrast(dates, d2, kind="incremental_lift", null_margin=0.0, name="C2")
    c_zero = paired_contrast(dates, d_zero, kind="return_diff", null_margin=0.0, name="ZERO")

    # Single-contrast block bootstrap with recentering and doubled-length sensitivity.
    boot = block_bootstrap_bounds(
        dates,
        c1.differences,
        block_days=7,
        alpha=0.025,
        null_margin=0.0,
        replicates=600,
        seed=777,
        include_doubled=True,
        recenter_mean=0.0,
    )
    assert boot.studentized_supported is True
    assert boot.lb_studentized is not None
    assert boot.lb_percentile < boot.point_mean < boot.ci_percentile_upper
    assert boot.lb_studentized < boot.point_mean
    # Recentered at null_margin=0.0 -> rejection rate ~ alpha (~0.025, definitely small).
    assert 0.0 <= boot.recentered_rejection_rate_percentile <= 0.12
    assert boot.doubled is not None and boot.doubled.block_days == 14
    # Deterministic on repeated call with same seed.
    boot2 = block_bootstrap_bounds(
        dates,
        c1.differences,
        block_days=7,
        alpha=0.025,
        replicates=600,
        seed=777,
        include_doubled=False,
    )
    assert boot2.lb_percentile == boot.lb_percentile
    assert boot2.lb_studentized == boot.lb_studentized

    # Zero-variance fails closed on studentized bound.
    boot_zero = block_bootstrap_bounds(
        dates, d_zero, block_days=7, replicates=200, include_doubled=False
    )
    assert boot_zero.studentized_supported is False and boot_zero.lb_studentized is None

    # Simultaneous block maxima: K=1 equals marginal; K>1 is more conservative; zero-var flagged non-estimable.
    sim_one = simultaneous_block_maxima(
        [c1], block_days=7, alpha=0.025, replicates=500, seed=99, include_doubled=False
    )
    assert sim_one.n_estimable == 1
    assert isclose(
        sim_one.bounds[0].simultaneous_lb_studentized,
        sim_one.bounds[0].marginal_lb_studentized,
        rel_tol=1e-12,
    )

    sim_multi = simultaneous_block_maxima(
        [c1, c2, c_zero], block_days=7, alpha=0.025, replicates=500, seed=99, include_doubled=True
    )
    assert sim_multi.n_contrasts == 3 and sim_multi.n_estimable == 2
    assert sim_multi.doubled is not None and sim_multi.doubled.block_days == 14
    b1, b2, b3 = sim_multi.bounds
    assert b1.estimable is True and b2.estimable is True and b3.estimable is False
    assert b3.reason == "ZERO_VARIANCE" and b3.simultaneous_lb_studentized is None
    # Family-wise simultaneous bounds must be <= marginal bounds for every estimable contrast.
    assert b1.simultaneous_lb_studentized <= b1.marginal_lb_studentized + 1e-12
    assert b2.simultaneous_lb_studentized <= b2.marginal_lb_studentized + 1e-12
    assert b1.simultaneous_lb_raw <= b1.marginal_lb_raw + 1e-12
    assert b2.simultaneous_lb_raw <= b2.marginal_lb_raw + 1e-12

    # Leave-one-quarter-out across 2023-Q1, 2023-Q2, 2023-Q3 with Q2 outlier.
    q_dates = [S + i * DAY for i in range(210)]  # spans Q1, Q2, Q3
    q_vals = [0.001] * 90 + [0.020] * 91 + [0.001] * 29
    loqo = leave_one_quarter_out(q_dates, q_vals, null_margin=0.0)
    assert loqo.total_quarters == 3 and loqo.positive_quarters == 3
    assert loqo.most_influential_quarter == "2023-Q2"
    assert isclose(loqo.worst_leave_out_mean, 0.001, rel_tol=1e-12)
    assert loqo.all_leave_out_above_margin is True

    # Break-even cost multiplier: pre_cost = +0.003, cost = 0.001 (net = +0.002) -> m* = 3.0x!
    # With nav=10000: fee=7, slip=3 -> cost_drag=0.001; r_net=0.002 -> pre_cost=0.003.
    s_be = _daily_series([0.002], fee=7.0, slip=3.0)
    be = break_even_cost_multiplier(s_be, hurdle=0.0)
    assert be.supported is True
    assert isclose(be.multiplier, 3.0, rel_tol=1e-12)
    # Zero cost drag fails closed.
    s_cash = _daily_series([0.0], fee=0.0, slip=0.0)
    be_cash = break_even_cost_multiplier(s_cash)
    assert be_cash.supported is False and be_cash.reason == "ZERO_COST_DRAG"


def test_wp3a_nb01_scoring_period_reconciliation_helper():
    # Run Track A A0 and AL over a window starting in 2022 with both 2022 and 2023 opportunities.
    start_2022 = S - 10 * DAY
    end_2023 = S + 4 * DAY
    op_pre_bad = replace(_track_a_signal(S - 6 * DAY), compression=None)  # ineligible 2022 AL event
    op_pre_ok = _track_a_signal(S - 4 * DAY)
    op_score_1 = _track_a_signal(S + HOUR)
    op_score_2 = _track_a_signal(S + 2 * DAY + HOUR)

    def loss_bar(op: Opportunity) -> ExecutionBar:
        t = op.decision_ms + 15 * MINUTE
        return ExecutionBar(t, D("100.00"), D("100.10"), D("98.50"))

    def win_bar(op: Opportunity) -> ExecutionBar:
        t = op.decision_ms + 15 * MINUTE
        return ExecutionBar(t, D("100.00"), D("102.00"), D("99.80"))

    events = [op_pre_bad, op_pre_ok, op_score_1, op_score_2]
    # Losing 2022 label yields negative intercept -> AL declines 2023 scoring opportunities!
    bars = [loss_bar(op_pre_ok), win_bar(op_score_1), win_bar(op_score_2)]
    m = _track_a_market(events, bars, start_ms=start_2022, end_ms=end_2023)
    tape = OpportunityTape(BTC, tuple(events), ())

    a0 = run_track_a(tape, m, Arm.A0)
    al = run_track_a(tape, m, Arm.AL)

    # Confirm raw Track A reconcile exhibits WP3A-NB-01 (pre-scoring 2022 event leaks into AL blocked).
    raw_rec = reconcile(a0, al)
    assert any(eid[2] < SCORE_START_MS for eid in raw_rec.blocked)

    # Scoring-period reconciliation helper cleanly excludes < SCORE_START_MS without editing Track A!
    clean_rec = reconcile_scoring_decisions(a0, al)
    assert clean_rec.excluded_pre_score_decisions == (0, 2)
    assert all(eid[2] >= SCORE_START_MS for eid in clean_rec.blocked)
    assert all(eid[2] >= SCORE_START_MS for eid in clean_rec.shared)
    assert all(eid[2] >= SCORE_START_MS for eid in clean_rec.skipped)
    assert all(eid[2] >= SCORE_START_MS for eid in clean_rec.replacements)
    assert clean_rec.skipped == (op_score_1.event_id, op_score_2.event_id)


def test_ledger_13_field_cross_shard_compatibility_and_deterministic_manifest(tmp_path):
    parent_path = tmp_path / "r20_parent.jsonl"
    child_path = tmp_path / "r21_child.jsonl"
    commit = "f479bc34fb72d35bf0413daa1955cf2529d4d235"

    # Parent shard written directly via v2/ledger.py:append (M_2.0 = 1).
    row1 = build_r21_ledger_row(
        seq=1,
        recorded_at_utc="2026-12-10T00:00:00Z",
        record_type="EXPLORATION",
        data_pool=Pool.L1,
        strategy_id="R20_DISC",
        variant_id="V1",
        spec_hash="1" * 64,
        code_commit=commit,
        m_delta=0,
        m_after=0,
        result_status="EXPLORED",
        evidence_path="evidence/r20/e1",
    )
    row2 = build_r21_ledger_row(
        seq=2,
        recorded_at_utc="2026-12-11T00:00:00Z",
        record_type="FROZEN_VERIFY",
        data_pool=Pool.L2_FIRST_EXPOSURE,
        strategy_id="F5_B_96H",
        variant_id="LINK_V1",
        spec_hash="2" * 64,
        code_commit=commit,
        m_delta=1,
        m_after=1,
        result_status="FAILED",
        evidence_path="evidence/r20/f5",
    )
    assert ledger.append(parent_path, row1) == (0, 1)
    assert ledger.append(parent_path, row2) == (1, 1)
    assert len(ledger.read(parent_path)) == 2

    # Child continuation shard preserves seq=3..4 and m_after=1..2; exploration never increments M.
    row3 = build_r21_ledger_row(
        seq=3,
        recorded_at_utc="2026-12-13T10:00:00Z",
        record_type="PARAM_COMPARE",
        data_pool=Pool.L1,
        strategy_id="R21_TRACK_B",
        variant_id="BD_S1",
        spec_hash="3" * 64,
        code_commit=commit,
        m_delta=0,
        m_after=1,
        result_status="DEV_SYNTHETIC",
        evidence_path="evidence/r21/b_bd",
    )
    row4 = build_r21_ledger_row(
        seq=4,
        recorded_at_utc="2026-12-13T11:00:00Z",
        record_type="FROZEN_VERIFY",
        data_pool=Pool.L3,
        strategy_id="R21_TRACK_B",
        variant_id="BD_FROZEN",
        spec_hash="4" * 64,
        code_commit=commit,
        m_delta=1,
        m_after=2,
        result_status="PENDING_SYN",
        evidence_path="evidence/r21/b_bd_l3",
    )
    assert append_r21_ledger_shard_row(child_path, row3, parent_shards=[parent_path]) == (1, 2)
    assert append_r21_ledger_shard_row(child_path, row4, parent_shards=[parent_path]) == (2, 2)

    val = validate_r21_ledger_shards([parent_path, child_path])
    assert val.shard_count == 2
    assert val.total_rows == 4 and val.last_seq == 4
    assert val.m_global_archived == ARCHIVED_M_GLOBAL == 34
    assert val.m_2_0_plus == 2
    assert val.k_ledger_explored == 2
    assert val.archived_discrete_explored == ARCHIVED_DISCRETE_EXPLORED == 36
    assert val.archived_continuous_explored == ARCHIVED_CONTINUOUS_EXPLORED == 12
    assert len(val.counted_identities) == 2

    # Failure rejections: duplicate counted identity across shards, broken seq, broken m_after,
    # exploration m_delta=1, tampered header, and insufficient M_2.0.
    dup_child = tmp_path / "dup_child.jsonl"
    dup_row = build_r21_ledger_row(
        seq=3,
        recorded_at_utc="2026-12-13T12:00:00Z",
        record_type="FROZEN_VERIFY",
        data_pool=Pool.L2_FIRST_EXPOSURE,
        strategy_id="F5_B_96H",
        variant_id="LINK_V1",
        spec_hash="2" * 64,
        code_commit=commit,
        m_delta=1,
        m_after=2,
        result_status="RETRY_FORBIDDEN",
        evidence_path="evidence/r21/bad",
    )
    with pytest.raises(ResearchError):
        append_r21_ledger_shard_row(dup_child, dup_row, parent_shards=[parent_path])

    with pytest.raises(ResearchError):
        build_r21_ledger_row(
            seq=3,
            recorded_at_utc="2026-12-13T12:00:00Z",
            record_type="EXPLORATION",
            data_pool=Pool.L1,
            strategy_id="X",
            variant_id="Y",
            spec_hash="5" * 64,
            code_commit=commit,
            m_delta=1,
            m_after=2,
            result_status="BAD",
            evidence_path="e",
        )

    bad_seq_row = dict(row3, seq=9)
    with pytest.raises(ResearchError):
        validate_r21_ledger_shards([parent_path, [bad_seq_row]])

    bad_m_row = dict(row3, m_after=0)
    with pytest.raises(ResearchError):
        validate_r21_ledger_shards([parent_path, [bad_m_row]])

    bad_header = tmp_path / "bad_header.jsonl"
    tampered = dict(ledger.HEADER, legacy_research_1_0_ref={"m_global": 0, "status": "RESET"})
    bad_header.write_text(json.dumps(tampered) + "\n" + json.dumps(row1) + "\n", encoding="utf-8")
    with pytest.raises(ResearchError):
        validate_r21_ledger_shards([bad_header])

    # Require M_2.0 >= 1 fails if parent only has exploration rows.
    with pytest.raises(ResearchError):
        validate_r21_ledger_shards([[row1]], require_m_2_0_min=1)

    # Deterministic domain_digest manifest binding Track A + Track B + parent shard digests.
    end_ms = S + 4 * DAY
    op0 = _track_a_signal(S + HOUR)
    m_a = _track_a_market(
        [op0],
        [ExecutionBar(op0.decision_ms + 15 * MINUTE, D("100.00"), D("102.00"), D("99.80"))],
        start_ms=S,
        end_ms=end_ms,
    )
    run_a = run_track_a(OpportunityTape(BTC, (op0,), ()), m_a, Arm.A0)
    run_b = run_track_b(_track_b_market(S, end_ms), PolicyB.BD)

    man1 = build_r21_manifest(
        study="UNIFIED_SYN",
        code_commit=commit,
        evidence_path="evidence/PKG-R21-WP3-B-C",
        parent_shard_digests={"r20_parent.jsonl": val.shard_digests[0]},
        input_pins={
            "blueprint": "2355a79fa3f515c5b409a4456f4d331e776541d42af20b58fea134ee6dd32cf5"
        },
        track_a_runs=[run_a],
        track_b_runs=[run_b],
    )
    man2 = build_r21_manifest(
        study="UNIFIED_SYN",
        code_commit=commit,
        evidence_path="evidence/PKG-R21-WP3-B-C",
        parent_shard_digests={"r20_parent.jsonl": val.shard_digests[0]},
        input_pins={
            "blueprint": "2355a79fa3f515c5b409a4456f4d331e776541d42af20b58fea134ee6dd32cf5"
        },
        track_a_runs=[run_a],
        track_b_runs=[run_b],
    )
    assert man1 == man2
    assert len(man1.manifest_digest) == 64
    assert man1.opportunity_set_digest is not None
    assert "S1" in man1.scenarios

    # Any change to parent shard digest changes manifest_digest deterministically.
    man_diff = build_r21_manifest(
        study="UNIFIED_SYN",
        code_commit=commit,
        evidence_path="evidence/PKG-R21-WP3-B-C",
        parent_shard_digests={"r20_parent.jsonl": "f" * 64},
        input_pins={
            "blueprint": "2355a79fa3f515c5b409a4456f4d331e776541d42af20b58fea134ee6dd32cf5"
        },
        track_a_runs=[run_a],
        track_b_runs=[run_b],
    )
    assert man_diff.manifest_digest != man1.manifest_digest

    # Manifest rejects tampered archived M/K counts.
    with pytest.raises(ResearchError):
        build_r21_manifest(
            study="BAD",
            code_commit=commit,
            evidence_path="e",
            m_global_archived=0,
        )


def test_gap_block_indices_match_v2_metrics_and_paired_breakeven_and_track_b_hold_manifest(
    tmp_path,
):
    from quant_research.v2.metrics import block_indices
    from quant_research.v2.r21_eval import _gap_block_indices

    # 1. Verify gap-respecting block indices NEVER bridge gaps and match v2/metrics.py exactly.
    dates = np.array(
        [S + i * DAY for i in range(10)] + [S + (15 + i) * DAY for i in range(12)], dtype=np.int64
    )
    ours = np.vstack(list(_gap_block_indices(dates, block_days=5, replicates=128, seed=None)))
    theirs = np.vstack(list(block_indices(dates, block_days=5, replicates=128)))
    assert np.array_equal(ours, theirs)
    assert (ours[:, :10] < 10).all() and (ours[:, 10:] >= 10).all()

    # 2. Track B missing-mark hold is caught by check_open_risk_gaps BEFORE intersection!
    end_ms = S + 4 * DAY
    m_b = _track_b_market(S, end_ms)
    bd_ok = run_track_b(m_b, PolicyB.BD)
    broken_marks = tuple(m for m in m_b.marks if m.time_ms != S + 2 * DAY)
    bd_hold = run_track_b(replace(m_b, marks=broken_marks), PolicyB.BD)
    assert bd_hold.status == "HOLD"
    gap_rep = check_open_risk_gaps({"BD_OK": bd_ok.daily, "BD_HOLD": bd_hold.daily})
    assert gap_rep.has_open_risk_gap is True
    assert "BD_HOLD" in gap_rep.affected_series
    cal = intersect_daily_calendars({"BD_OK": bd_ok.daily, "BD_HOLD": bd_hold.daily})
    assert cal.valid_for_comparison is False and cal.common_dates == ()

    # 3. Paired break-even cost multiplier (candidate vs comparator, with and without scaling comparator).
    cand_s = _daily_series([0.004], fee=6.0, slip=4.0)  # drag=0.001, pre_cost=0.005
    comp_s = _daily_series([0.002], fee=3.0, slip=2.0)  # drag=0.0005, pre_cost=0.0025
    # Only candidate costs scaled: (0.005 - 0.002) / 0.001 = 3.0
    be_one = break_even_cost_multiplier(cand_s, comparator=comp_s, scale_comparator_costs=False)
    assert be_one.supported is True and isclose(be_one.multiplier, 3.0, rel_tol=1e-12)
    # Both scaled: (0.005 - 0.0025) / (0.001 - 0.0005) = 0.0025 / 0.0005 = 5.0
    be_both = break_even_cost_multiplier(cand_s, comparator=comp_s, scale_comparator_costs=True)
    assert be_both.supported is True and isclose(be_both.multiplier, 5.0, rel_tol=1e-12)

    # 4. All Blueprint §5 contrast kinds verified analytically.
    c_dates = [S, S + DAY]
    c_cand = [0.02, -0.03]
    c_comp = [0.01, -0.05]
    c_loss = paired_contrast(c_dates, c_cand, c_comp, kind="excess_loss_reduction")
    # l(comp) = [0, 0.04], l(cand) = [0, 0.02] -> diff = [0, +0.02] -> mean = +0.01.
    assert isclose(c_loss.mean_diff, 0.01, rel_tol=1e-12)
    c_util = paired_contrast(c_dates, c_cand, c_comp, kind="utility_diff")
    # U(cand) = [0.02, -0.05], U(comp) = [0.01, -0.09] -> diff = [0.01, 0.04] -> mean = 0.025.
    assert isclose(c_util.mean_diff, 0.025, rel_tol=1e-12)

    # 5. Manifest binds Track B BL fold model hashes (including Duan smearing).
    m_bl = _track_b_market(S - 20 * DAY, S + 5 * DAY)
    bl_run = run_track_b(m_bl, PolicyB.BL)
    assert bl_run.folds and bl_run.bl_models[0].bl_model_hash is not None
    man = build_r21_manifest(
        study="B-BTC",
        code_commit="f479bc34fb72d35bf0413daa1955cf2529d4d235",
        evidence_path=str(tmp_path / "ev"),
        track_b_runs=[bl_run],
    )
    assert len(man.fold_fit_digests) == 1
    assert len(man.fold_fit_digests[0][1]) == 1


def test_r2_p1_01_standalone_append_validates_before_disk_write(tmp_path):
    commit = "8e8d5b618b8f4c4f60e0370f167e9dd11d2a5560"
    exp_row_1 = build_r21_ledger_row(
        seq=1,
        recorded_at_utc="2026-12-13T10:00:00Z",
        record_type="EXPLORATION",
        data_pool=Pool.L1,
        strategy_id="R21_TRACK_B",
        variant_id="BD_EXPLORE_1",
        spec_hash="a" * 64,
        code_commit=commit,
        m_delta=0,
        m_after=0,
        result_status="DEV_SYNTHETIC",
        evidence_path="evidence/r21/e1",
    )
    exp_row_2 = build_r21_ledger_row(
        seq=2,
        recorded_at_utc="2026-12-13T10:05:00Z",
        record_type="EXPLORATION",
        data_pool=Pool.L1,
        strategy_id="R21_TRACK_B",
        variant_id="BD_EXPLORE_2",
        spec_hash="b" * 64,
        code_commit=commit,
        m_delta=0,
        m_after=0,
        result_status="DEV_SYNTHETIC",
        evidence_path="evidence/r21/e2",
    )
    frozen_row_2 = build_r21_ledger_row(
        seq=2,
        recorded_at_utc="2026-12-13T10:10:00Z",
        record_type="FROZEN_VERIFY",
        data_pool=Pool.L3,
        strategy_id="R21_TRACK_B",
        variant_id="BD_FROZEN",
        spec_hash="c" * 64,
        code_commit=commit,
        m_delta=1,
        m_after=1,
        result_status="VERIFIED_SYN",
        evidence_path="evidence/r21/f1",
    )

    # 1. Non-existent file: rejected standalone append MUST NOT create the file!
    missing = tmp_path / "never_created.jsonl"
    with pytest.raises(ResearchError, match="below required minimum"):
        append_r21_ledger_shard_row(missing, exp_row_1, require_m_2_0_min=1)
    assert not missing.exists()

    # 2. Existing file: rejected standalone append MUST leave file bytes byte-for-byte unchanged!
    existing = tmp_path / "standalone.jsonl"
    assert append_r21_ledger_shard_row(existing, exp_row_1, require_m_2_0_min=0) == (0, 1)
    bytes_before = existing.read_bytes()
    with pytest.raises(ResearchError, match="below required minimum"):
        append_r21_ledger_shard_row(existing, exp_row_2, require_m_2_0_min=1)
    assert existing.read_bytes() == bytes_before
    assert len(ledger.read(existing)) == 1

    # 3. Accepted standalone append meeting require_m_2_0_min=1 succeeds cleanly via ledger.append.
    assert append_r21_ledger_shard_row(existing, frozen_row_2, require_m_2_0_min=1) == (1, 1)
    assert len(ledger.read(existing)) == 2


def test_r2_p1_03_manifest_scaled_parent_comparator_binding_order_independence_and_collision():
    commit = "8e8d5b618b8f4c4f60e0370f167e9dd11d2a5560"
    end_ms = S + 6 * DAY
    m_b = _track_b_market(S, end_ms)
    bd = run_track_b(m_b, PolicyB.BD)
    bt = run_track_b(m_b, PolicyB.BT)
    m_ctrl = run_track_b(m_b, PolicyB.M)

    # Two distinct SCALED_PARENT controls: BT->BD and BD->M.
    s_bt_bd = run_scaled_parent(m_b, candidate=bt, parent=bd)
    s_bd_m = run_scaled_parent(m_b, candidate=bd, parent=m_ctrl)

    man_12 = build_r21_manifest(
        study="B-BTC",
        code_commit=commit,
        evidence_path="evidence/PKG-R21-WP3-B-C/r2",
        track_b_runs=[s_bt_bd, s_bd_m],
    )
    man_21 = build_r21_manifest(
        study="B-BTC",
        code_commit=commit,
        evidence_path="evidence/PKG-R21-WP3-B-C/r2",
        track_b_runs=[s_bd_m, s_bt_bd],
    )
    # Both distinct SCALED_PARENT controls retained, order-independent manifest_digest!
    assert len(man_12.attempt_hashes) == 2
    assert len(man_12.policy_hashes) == 4  # 2 rule + 2 config
    assert man_12 == man_21
    assert man_12.manifest_digest == man_21.manifest_digest
    att_keys = {k for k, _ in man_12.attempt_hashes}
    assert any("BT->BD" in k for k in att_keys)
    assert any("BD->M" in k for k in att_keys)

    # Duplicate Track B keys MUST raise ResearchError (no silent overwrite).
    with pytest.raises(ResearchError, match="Duplicate Track B run key"):
        build_r21_manifest(
            study="B-BTC",
            code_commit=commit,
            evidence_path="evidence/PKG-R21-WP3-B-C/r2",
            track_b_runs=[bd, bd],
        )
    with pytest.raises(ResearchError, match="Duplicate Track B run key"):
        build_r21_manifest(
            study="B-BTC",
            code_commit=commit,
            evidence_path="evidence/PKG-R21-WP3-B-C/r2",
            track_b_runs=[s_bt_bd, s_bt_bd],
        )

    # Pre-populated colliding policy_hashes key MUST also raise ResearchError.
    bd_key = "B:BTCUSDT:BD:S1:band"
    with pytest.raises(ResearchError, match="Duplicate Track B run key"):
        build_r21_manifest(
            study="B-BTC",
            code_commit=commit,
            evidence_path="evidence/PKG-R21-WP3-B-C/r2",
            policy_hashes={f"{bd_key}:rule": "0" * 64},
            track_b_runs=[bd],
        )


def test_r2_c01_studentized_recentered_calibration_and_optional_undefined_cap():
    dates = [S + i * DAY for i in range(60)]
    rng = np.random.default_rng(20261213)

    # 1. Heavily skewed series to verify studentized recentered rejection rate uses replicate b_se.
    skewed = rng.exponential(scale=0.01, size=60) - 0.01
    alpha = 0.05
    b_null = block_bootstrap_bounds(
        dates,
        skewed,
        block_days=5,
        alpha=alpha,
        null_margin=0.0,
        replicates=800,
        seed=31415,
        include_doubled=False,
        recenter_mean=0.0,
    )
    assert b_null.studentized_supported is True
    assert b_null.recentered_rejection_rate_studentized is not None
    # Under exact null (recenter_mean == null_margin), fraction of finite studentized pivots > Q_{1-alpha}
    # must equal alpha (within 1/replicates discretization).
    assert abs(b_null.recentered_rejection_rate_studentized - alpha) <= 0.01

    # Under a strong positive alternative (recenter_mean >> null_margin), rejection rate approaches 1.
    b_alt = block_bootstrap_bounds(
        dates,
        skewed,
        block_days=5,
        alpha=alpha,
        null_margin=0.0,
        replicates=800,
        seed=31415,
        include_doubled=False,
        recenter_mean=0.02,
    )
    assert b_alt.recentered_rejection_rate_studentized is not None
    assert b_alt.recentered_rejection_rate_studentized > 0.90

    # 2. Rare-event fixture (59 zeros + 1 spike) yields significant undefined_studentized_frac.
    rare = np.zeros(60, dtype=np.float64)
    rare[17] = 0.05
    dense = rng.normal(0.002, 0.005, size=60)

    # Default max_undefined_frac=None preserves uncapped behavior while reporting exact undefined_frac.
    b_rare_default = block_bootstrap_bounds(
        dates, rare, block_days=5, alpha=0.025, replicates=400, seed=7, include_doubled=False
    )
    assert 0.05 < b_rare_default.undefined_studentized_frac < 1.0
    assert b_rare_default.studentized_supported is True
    assert b_rare_default.lb_studentized is not None

    # Explicit max_undefined_frac=0.05 fails closed!
    b_rare_capped = block_bootstrap_bounds(
        dates,
        rare,
        block_days=5,
        alpha=0.025,
        replicates=400,
        seed=7,
        include_doubled=False,
        max_undefined_frac=0.05,
    )
    assert b_rare_capped.undefined_studentized_frac == b_rare_default.undefined_studentized_frac
    assert b_rare_capped.studentized_supported is False
    assert b_rare_capped.lb_studentized is None
    assert b_rare_capped.studentized_reason == "EXCESSIVE_UNDEFINED_BOOTSTRAP_SE"

    # Simultaneous block maxima exposes per-contrast & joint undefined fractions and optional cap.
    c_rare = paired_contrast(dates, rare, name="RARE")
    c_dense = paired_contrast(dates, dense, name="DENSE")

    sim_default = simultaneous_block_maxima(
        [c_rare, c_dense], block_days=5, alpha=0.025, replicates=400, seed=7, include_doubled=False
    )
    assert sim_default.n_estimable == 2
    assert 0.05 < sim_default.bounds[0].undefined_studentized_frac < 1.0
    assert sim_default.bounds[1].undefined_studentized_frac == 0.0
    assert isclose(
        sim_default.joint_undefined_studentized_frac,
        sim_default.bounds[0].undefined_studentized_frac,
        rel_tol=1e-12,
    )

    # With explicit cap 0.05: RARE fails closed with EXCESSIVE_UNDEFINED_BOOTSTRAP_SE, DENSE stays estimable.
    sim_capped = simultaneous_block_maxima(
        [c_rare, c_dense],
        block_days=5,
        alpha=0.025,
        replicates=400,
        seed=7,
        include_doubled=False,
        max_undefined_frac=0.05,
    )
    assert sim_capped.n_estimable == 1
    assert sim_capped.bounds[0].estimable is False
    assert sim_capped.bounds[0].simultaneous_lb_studentized is None
    assert sim_capped.bounds[0].reason == "EXCESSIVE_UNDEFINED_BOOTSTRAP_SE"
    assert sim_capped.bounds[1].estimable is True

    # Single rare contrast with explicit cap fails entire family closed while preserving exact joint frac.
    sim_rare_only = simultaneous_block_maxima(
        [c_rare],
        block_days=5,
        alpha=0.025,
        replicates=400,
        seed=7,
        include_doubled=False,
        max_undefined_frac=0.05,
    )
    assert sim_rare_only.n_estimable == 0
    assert sim_rare_only.critical_value_studentized is None
    assert isclose(
        sim_rare_only.joint_undefined_studentized_frac,
        sim_rare_only.bounds[0].undefined_studentized_frac,
        rel_tol=1e-12,
    )

    # Invalid max_undefined_frac values raise ResearchError.
    for bad_cap in (-0.01, 1.0, 1.5):
        with pytest.raises(ResearchError):
            block_bootstrap_bounds(dates, dense, max_undefined_frac=bad_cap, include_doubled=False)
        with pytest.raises(ResearchError):
            simultaneous_block_maxima([c_dense], max_undefined_frac=bad_cap, include_doubled=False)
