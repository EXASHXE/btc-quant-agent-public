"""Synthetic closed frames, independent calendars and in-memory WP1 tapes only."""

from dataclasses import FrozenInstanceError, replace
from decimal import localcontext

import pytest
from quant_research._common import CONTEXT, DAY, HOUR, MINUTE, ZERO, D, ResearchError
from quant_research.v2.economics import Mark, Settlement, reduce_events
from quant_research.v2.r21_learner import SCORE_START_MS, FitStatus
from quant_research.v2.r21_track_a import (
    BTC,
    CAPITAL,
    ETH,
    STEP,
    TRAIN_START,
    Arm,
    DecisionBar,
    ExecutionBar,
    Market,
    Opportunity,
    OpportunityTape,
    Scenario,
    bracket,
    build_opportunity_tape,
    exit_spec,
    feature_names,
    order_quantity,
    reconcile,
    rule_hash,
    run_track_a,
)

S = SCORE_START_MS
O = S + 15 * MINUTE
P = D(100)
ATR = D(".002")
END = S + 4 * DAY


def frame(t, price=100, **fields):
    p = D(price)
    return replace(
        DecisionBar(
            t,
            t,
            p,
            p - 2,
            p + 2,
            ATR,
            D(".35"),
            D(".30"),
            D(1),
            D(".2"),
            vol_compression_ratio_6_60=D(".7"),
        ),
        **fields,
    )


def eth_frames(s=1):
    return [
        frame(S - 2 * HOUR),
        frame(S - HOUR, 100 - s, ema_slope_20_atr=D(".35") * s),
        frame(S, 100 + s, rel_trade_count_20=D("1.01")),
    ]


def btc_frames(s=-1):
    basis = [-1, 1] * 21 + [-1, -3 * s]
    return [
        frame(
            S + (i - 43) * 4 * HOUR,
            mark_index_basis_bps=D(b),
            funding_event_carry_bps_day=D(3),
            funding_ms=S - 8 * HOUR,
            funding_available_ms=S,
        )
        for i, b in enumerate(basis)
    ]


def signal(t=S, side=1, symbol=BTC, **kwargs):
    return replace(
        Opportunity(
            rule_hash(symbol),
            symbol,
            t,
            side,
            P,
            ATR,
            (D(3),) if symbol == BTC else (D(".35"), D(".30")),
            None if symbol == BTC else P - side * D(3),
            D(".25"),
            D(".6"),
            D(".3"),
        ),
        **kwargs,
    )


def bar(t, price=P, **kwargs):
    return replace(ExecutionBar(t, price, price, price), **kwargs)


def tape(*events):
    return OpportunityTape(events[0].symbol, events, ())


def market(events, bars=(), settlements=(), *, start=S, end=END, prices=None):
    marks = (
        {b.open_ms for b in bars}
        | {b.open_ms + STEP for b in bars}
        | {e.decision_ms for e in events}
    )
    marks.update(s.time_ms // STEP * STEP for s in settlements)
    return Market(
        events[0].symbol,
        start,
        end,
        tuple(bars),
        tuple(Mark(t, t, (prices or {}).get(t, P), "closed") for t in sorted(marks) if t < end),
        tuple(settlements),
        tuple(s.time_ms for s in settlements),
    )


def hit(t, win=True, **changes):
    return bar(t, **({"high": D(104)} if win else {"low": D(96)}), **changes)


def run(events, bars, arm=Arm.A0, **kwargs):
    return run_track_a(tape(*events), market(events, bars), arm, **kwargs)


def reasons(result):
    return [d.reason for d in result.decisions]


@pytest.mark.parametrize("s", [1, -1])
def test_eth_recovery_sides_exact_thresholds_context_and_prefix(s):
    rows = eth_frames(s)
    raw = build_opportunity_tape(ETH, rows)
    (op,) = raw.opportunities
    assert op.event_id == (rule_hash(ETH), ETH, S, s)
    assert op.invalidation == (rows[-2].low if s > 0 else rows[-2].high)
    assert op.features() == (s, D(".2"), D(".35"), D(".30"), D(".2") * s, D(".7"), s * D(".35"))
    assert raw.masks[-1].common_complete
    assert build_opportunity_tape(ETH, rows + [frame(S + HOUR, 1000000)]).opportunities[0] == op
    with pytest.raises(FrozenInstanceError):
        op.close = D(1)
    for i, fields in [
        (1, {"ema_slope_20_atr": s * D(".349")}),
        (1, {"trend_efficiency_20": D(".299")}),
        (2, {"rel_trade_count_20": D(1)}),
        (1, {"close": P}),
        (2, {"close": P}),
    ]:
        changed = rows.copy()
        changed[i] = replace(changed[i], **fields)
        assert not build_opportunity_tape(ETH, changed).opportunities
    outcome = run_track_a(raw, market([op], [hit(O)]), Arm.AD)
    assert reasons(outcome) == (["FILLED"] if s > 0 else ["DECLINED"])


def test_missing_trigger_gap_delayed_frames_and_arm_masks():
    a, b, c = eth_frames()
    for bad in [
        replace(b, ema_slope_20_atr=None),
        replace(b, available_ms=b.close_ms + 1),
        replace(b, valid=False),
        replace(b, low=D("NaN")),
    ]:
        raw = build_opportunity_tape(ETH, [a, bad, c])
        assert raw.masks[-1].missing_trigger and not raw.opportunities
    assert not build_opportunity_tape(
        ETH, [replace(a, close_ms=a.close_ms - HOUR, available_ms=a.close_ms - HOUR), b, c]
    ).opportunities
    for missing, flags in [
        ("atr_pct_14", (True, True, True)),
        ("taker_buy_imbalance", (False, True, True)),
        ("ema_slope_20_atr", (False, False, True)),
        ("vol_compression_ratio_6_60", (False, False, True)),
    ]:
        raw = build_opportunity_tape(ETH, [a, b, replace(c, **{missing: None})])
        mask = raw.masks[-1]
        assert (mask.missing_a0, mask.missing_ad, mask.missing_al) == flags
        assert not mask.common_complete and len(raw.opportunities) == 1
        m = market(raw.opportunities, [hit(O)])
        for arm, blocked in zip((Arm.A0, Arm.AD, Arm.AL), flags):
            assert bool(run_track_a(raw, m, arm).eligible_ids) is not blocked


@pytest.mark.parametrize("side", [-1, 1])
def test_btc_two_robust_windows_first_cross_and_published_carry(side):
    rows = btc_frames(side)
    raw = build_opportunity_tape(BTC, rows)
    (op,) = raw.opportunities
    assert op.side == side and op.invalidation is None
    assert float(op.strength[0]) == pytest.approx(3 / 1.4826)
    assert op.features()[3:] == (-side * 3, D(".7"), side * D(".35"))
    assert len(op.features()) == len(feature_names(BTC)) == 6
    assert reasons(run_track_a(raw, market([op], [hit(O)]), "AD")) == (
        ["FILLED"] if side < 0 else ["DECLINED"]
    )
    for change in [
        {"funding_available_ms": S + 1},
        {"funding_ms": S + 1},
        {"funding_ms": S - 8 * HOUR - MINUTE - 1},
        {"funding_event_carry_bps_day": None},
    ]:
        partial = build_opportunity_tape(BTC, [*rows[:-1], replace(rows[-1], **change)])
        assert partial.opportunities[0].event_id == op.event_id
        assert partial.masks[-1].missing_ad and not partial.masks[-1].missing_a0
        assert reasons(run_track_a(partial, market([op], [hit(O)]), "AD")) == ["MISSING_AD"]
    assert not build_opportunity_tape(BTC, rows[1:]).opportunities
    shifted = [*rows[:-2], replace(rows[-2], mark_index_basis_bps=ZERO), rows[-1]]
    z = build_opportunity_tape(BTC, shifted).opportunities[0].strength[0]
    assert float(z) == pytest.approx(abs(-3 * side - 0.5) / (0.5 * 1.4826))
    assert not build_opportunity_tape(
        BTC, [*rows[:-2], replace(rows[-2], mark_index_basis_bps=D(4)), rows[-1]]
    ).opportunities
    assert not build_opportunity_tape(
        BTC, [replace(r, mark_index_basis_bps=ZERO) for r in rows]
    ).opportunities
    assert not build_opportunity_tape(BTC, [*rows[:4], *rows[5:]]).opportunities
    with pytest.raises(ResearchError, match="closed"):
        build_opportunity_tape(BTC, rows, rule_id="F5_B_96H")
    with pytest.raises(ResearchError):
        run([replace(op, rule_hash="F5_B_96H")], [hit(O)])


def test_btc_strict_prior_and_basis_sign():
    rows = btc_frames()
    # Exactly two robust scales on the current comparison.
    rows[-1] = replace(rows[-1], mark_index_basis_bps=D("2.9652"))
    assert build_opportunity_tape(BTC, rows).opportunities[0].strength == (D(2),)
    wrong = [replace(r, mark_index_basis_bps=r.mark_index_basis_bps - 10) for r in rows]
    assert not build_opportunity_tape(BTC, wrong).opportunities
    rows[-2] = replace(rows[-2], mark_index_basis_bps=D("2.9652"))
    rows[-1] = replace(rows[-1], mark_index_basis_bps=D(10))
    assert not build_opportunity_tape(BTC, rows).opportunities


@pytest.mark.parametrize("side,stop,target", [(1, "99.30", "101.50"), (-1, "100.70", "98.60")])
def test_outward_tick_unrounded_open_sizing_and_reserve(side, stop, target):
    op = signal(side=side, invalidation=P + side)
    assert op.stop_fraction == D(".0065")
    assert replace(op, atr_pct_14=D(".008")).stop_fraction == D(".016")
    assert order_quantity(CAPITAL, P, op.stop_fraction, D(".001")) == D("76.923")
    assert order_quantity(CAPITAL, P, D(".016"), D(".001")) == D("31.25")
    price = D("100.01")
    b = bracket(price, side, op.stop_fraction, D(".10"))
    assert b.stop == D(stop) and b.distance == abs(price - D(stop)) and b.target == D(target)
    m = market([op], [bar(O, price, high=D(105), low=D(95))])
    result = run_track_a(tape(op), m, "A0")
    (trade,) = result.trades
    assert trade.entry.reference == price and trade.entry.delta == side * D("76.923")
    assert trade.bracket == b and trade.exit.reference == b.stop
    assert trade.reason == "STOP" and trade.exit.phase == "PROTECTIVE"
    assert result.ambiguous_tie_count == 1
    assert (
        trade.gross_price_pnl - trade.fee_cost - trade.slip_cost + trade.funding_pnl
        == trade.net_pnl
    )
    assert reasons(run_track_a(tape(op), replace(m, price_grid_tick=D(".10")), "A0")) == [
        "INVALID_OPEN"
    ]
    assert reasons(run([op], [bar(O, D(130))])) == ["INVALID_OPEN"]
    assert reasons(run([replace(op, close=D(20000000))], [hit(O)])) == ["SIZE_OR_RESERVE"]


@pytest.mark.parametrize("side", [1, -1])
def test_structural_veto_both_clocks_distinct_from_stop(side):
    op = signal(symbol=ETH, side=side, invalidation=P - D(".2") * side)
    assert reasons(run([replace(op, close=op.invalidation)], [hit(O)])) == ["INVALIDATED_DECISION"]
    assert reasons(run([op], [bar(O, op.invalidation), hit(O + STEP)])) == ["INVALIDATED_OPEN"]
    (t,) = run([op], [bar(O, high=D(101), low=D(99))]).trades
    assert t.bracket.stop == P - D(".65") * side and t.reason == "STOP"


def test_operating_window_reservations_and_missed_open_no_catch_up():
    events = [signal(S + 15 * HOUR + i * MINUTE) for i in (0, 5, 15, 20, 45, 60)]
    start = S + 15 * HOUR + 15 * MINUTE
    bars = [bar(start, valid_open=False), hit(start + STEP), hit(start + 20 * MINUTE)]
    result = run(events, bars)
    assert reasons(result) == [
        "INVALID_OPEN",
        "PENDING",
        "PENDING",
        "FILLED",
        "OFF_HOURS",
        "OFF_HOURS",
    ]
    assert result.decisions[0].reserved_qty == D("76.923")
    missed = run(events[:2], bars[1:])
    assert reasons(missed) == ["MISSED_OPEN", "PENDING"] and not missed.trades
    assert reasons(run([events[-2]], [hit(S + 15 * HOUR + 50 * MINUTE)], scenario="LEGACY")) == [
        "FILLED"
    ]
    for flag in ("margin_safe", "protection_ok"):
        assert reasons(run([signal()], [bar(O, **{flag: False})])) == ["INVALID_OPEN"]


def test_occupied_at_decision_exit_before_scheduled_open_and_around_clock_protection():
    events = [signal(), signal(O + STEP), signal(O + 2 * STEP)]
    r = run(events, [bar(O), hit(O + STEP), hit(O + 5 * STEP)])
    assert reasons(r) == ["FILLED", "OCCUPIED", "FILLED"]
    assert r.trades[1].entry.delta != r.trades[0].entry.delta
    assert reasons(run([signal(), signal(O + STEP)], [bar(O), bar(O + STEP, D(98))])) == [
        "FILLED",
        "OCCUPIED",
    ]
    off = S + 16 * HOUR
    r = run(
        [signal(off - 20 * MINUTE), signal(off, atr_pct_14=None)],
        [bar(off - STEP), hit(off, False)],
    )
    assert r.trades[0].exit.time_ms == off + STEP and r.trades[0].reason == "STOP"


def test_gap_stop_and_target_no_improvement_and_expiry_bar_not_inspected():
    for side in (1, -1):
        op = signal(side=side)
        (stop,) = run([op], [bar(O), bar(O + STEP, P - 4 * side)]).trades
        assert stop.reason == "GAP_STOP" and stop.exit.reference == P - 4 * side
        (target,) = run([op], [bar(O), bar(O + STEP, P + 4 * side)]).trades
        assert target.exit.reference == target.bracket.target
        assert target.exit.phase == "EXIT" and target.reason == "TARGET"
    bars = [bar(t) for t in range(O, O + DAY, STEP)] + [
        bar(O + DAY, D("100.01"), high=D(110), low=D(90))
    ]
    (exp,) = run([signal()], bars).trades
    assert (
        exp.exit.time_ms == O + DAY and exp.reason == "EXPIRY" and exp.exit.reference == D("100.01")
    )


def test_btc_exact_horizon_signed_funding_conservation_daily_attribution():
    op = signal()
    bars = [bar(t) for t in range(O, O + DAY + STEP, STEP)]
    funding = [Settlement(S + i * 8 * HOUR, D(".0001"), "sched") for i in (1, 2, 3)]
    m = market([op], bars, funding, prices={S + DAY: D(101)})
    r = run_track_a(tape(op), m, "A0")
    (trade,) = r.trades
    assert trade.exit.time_ms - trade.entry.time_ms == exit_spec(BTC).max_hold_ms == DAY
    assert trade.funding_pnl == -trade.entry.delta * D(301) * D(".0001")
    assert trade.net_pnl < 0 and sum(r.daily.gross_price_pnl) == 0
    assert r.daily.funding_pnl == (trade.funding_pnl, ZERO, ZERO, ZERO)
    assert r.daily.open_risk_on_day == (True, True, False, False)
    assert r.daily.valid_date == (True,) * 4 and r.daily.daily_return[-1] == 0
    assert r.daily.nav_end[-1] == CAPITAL + trade.net_pnl
    assert r.daily.daily_turnover[0] == abs(trade.entry.delta * trade.entry.price) / CAPITAL
    with localcontext(CONTEXT):
        assert r.daily.daily_return[1] == r.daily.nav_end[1] / r.daily.nav_start[1] - 1
    for p in r.postings:
        assert p.nav == p.cash + p.quantity * (p.mark.price if p.mark else ZERO)
    for i in range(4):
        d = r.daily
        assert (
            d.nav_end[i] - d.nav_start[i]
            == d.gross_price_pnl[i] + d.funding_pnl[i] - d.fee_cost[i] - d.slip_cost[i]
        )
    events = sorted([*m.marks, *funding, trade.entry, trade.exit], key=lambda e: e.time_ms)
    assert r.postings == reduce_events(
        events,
        initial_cash=CAPITAL,
        start_ms=S,
        end_ms=END,
        funding_times=m.funding_times,
        tick=D(".01"),
        lot_step=D(".001"),
    )


def test_admission_longest_delay_terminal_flatten_fees_and_eth_horizon():
    # Raw cutoff is 23:20 and outside the operating window. Exercise equality in isolation.
    t = END - DAY - 40 * MINUTE
    events = [signal(t), signal(t + STEP)]
    bars = [bar(i) for i in range(t + 30 * MINUTE, END - STEP, STEP)]
    r = run(events, bars, scenario="SLOW", diagnostic_24_7=True)
    assert not r.trades
    (trade,) = r.diagnostic_24_7.trades
    assert (
        trade.reason == "TERMINAL" and trade.exit.time_ms == END - 2 * STEP and trade.exit.fee > 0
    )
    assert reasons(run([events[1]], bars, diagnostic_24_7=True).diagnostic_24_7) == ["CUTOFF"]
    assert exit_spec(ETH).max_hold_ms == 48 * HOUR


@pytest.mark.parametrize("offset", [1, 31])
def test_nb04_midnight_exit_before_actual_offgrid_settlement(offset):
    midnight = S + DAY
    bars = [bar(t) for t in range(O, midnight, STEP)] + [bar(midnight, D("98.01"))]
    settlement = Settlement(midnight + offset, D(".01"), "actual")
    op = signal()
    m = market([op], bars, [settlement])
    r = run_track_a(tape(op), m, "A0")
    assert r.trades[0].reason == "GAP_STOP" and r.status == "OK"
    posts = [p for p in r.postings if midnight <= p.time_ms <= midnight + offset]
    assert [p.phase for p in posts] == ["MARK", "SNAPSHOT", "EXIT", "FUNDING"]
    assert posts[-1].time_ms == midnight + offset and posts[-1].quantity == posts[-1].funding == 0
    exact = replace(settlement, time_ms=midnight)
    tied = run_track_a(tape(op), market([op], bars, [exact]), "A0")
    assert tied.daily.funding_pnl[0] < 0 and tied.daily.funding_pnl[1] == 0


def test_nb02_only_real_protective_collision_holds_never_splice_loss():
    op = signal()
    pay = Settlement(O + 17, D(".0001"), "actual")
    m = market([op], [hit(O, False)], [pay])
    r = run_track_a(tape(op), m, "A0")
    (hold,) = r.holds
    assert r.status == "HOLD" and hold.reason == "AMBIGUOUS_OFFGRID_FUNDING"
    assert (hold.start_ms, hold.end_ms) == (O, O + STEP) and hold.event_id == op.event_id
    assert hold.fills[1].phase == "PROTECTIVE" and hold.fills[1].reference < P
    assert reasons(r) == ["HOLD"] and not any(r.daily.valid_date)
    assert r.daily.daily_return == (None,) * 4
    assert r.daily.open_risk_on_day == (True, False, False, False)
    assert r.daily.invalid_reason == (hold.reason, *("UNRESOLVED_AFTER_HOLD",) * 3)
    safe = run_track_a(tape(op), market([op], [bar(O), hit(O + STEP, False)], [pay]), "A0")
    assert safe.status == "OK" and safe.trades[0].net_pnl < 0 and safe.trades[0].funding_pnl < 0
    assert safe.trades[0].entry == hold.fills[0]


def test_gap_and_missing_schedule_are_not_zero_returns():
    op = signal()
    r = run([op], [bar(O)])
    assert r.holds[0].reason == "MISSING_EXECUTION_OPEN" and r.daily.daily_return[0] is None
    m = replace(market([op], [hit(O)]), funding_times=(O + 1,))
    assert run_track_a(tape(op), m, "A0").holds[0].reason == "Missing scheduled funding"
    m = market([op], [hit(O)])
    missing = replace(m, marks=m.marks[:-1])
    assert "mark" in run_track_a(tape(op), missing, "A0").holds[0].reason


def learned_fixture():
    earlier = [
        signal(S - days * DAY, confirmation=D(confirm))
        for days, confirm in [(9, 1), (7, -1), (5, 1), (3, -1), (1, 1)]
    ]
    # Last early winner matures only at S+15m. Scoring event 2 replaces event 1.
    samples = [
        signal(confirmation=D(-1)),
        signal(S + 20 * MINUTE, confirmation=D(1)),
        signal(S + 25 * MINUTE),
        signal(S + 40 * MINUTE, confirmation=D(1)),
    ]
    events = earlier + samples
    bars = [hit(e.decision_ms + 15 * MINUTE, e.confirmation > 0) for e in earlier]
    bars.extend(
        [bar(O), bar(O + STEP), hit(O + 2 * STEP, False), hit(O + 4 * STEP), hit(O + 8 * STEP)]
    )
    return tape(*events), market(events, bars, start=S - 10 * DAY)


def test_chronological_prefilter_parity_replacement_purge_and_isolation():
    raw, m = learned_fixture()
    result = run_track_a(raw, m, "AL")
    assert reasons(result) == ["PRE_FIT"] * 5 + ["DECLINED", "FILLED", "PENDING", "FILLED"]
    assert result.eligible_ids == tuple(label.event_id for label in result.labels)
    assert result.labels[4].horizon_ms == O and result.labels[4].available_ms < S
    assert result.labels[4].net_r > 0 and result.labels[5].net_r < 0
    (fold,) = result.folds
    assert (fold.n_raw, fold.n_mature, fold.disjoint_episodes) == (5, 4, 4)
    assert fold.kept_features == ("signed_confirmation",) and fold.status == FitStatus.OK
    assert result.decisions[5].model_hash == fold.model_hash and result.decisions[5].prediction < 0
    assert result.daily.nav_start[0] == CAPITAL and result.trades[0].entry.delta == D("76.923")
    assert result.trades[1].entry.delta > result.trades[0].entry.delta
    assert all(p.time_ms >= S for p in result.postings)
    with localcontext(CONTEXT):
        assert result.labels[6].net_r == result.trades[0].net_r
        assert result.labels[6].net_r == result.trades[0].net_pnl / (D("76.923") * D(".7"))
    ref = run_track_a(raw, m, "A0")
    summary = reconcile(ref, result)
    assert summary.skipped == (raw.opportunities[5].event_id,)
    assert summary.replacements == (raw.opportunities[6].event_id,)
    assert summary.blocked == (raw.opportunities[7].event_id,)
    assert summary.shared == (raw.opportunities[8].event_id,)
    assert summary.replacements[0] in summary.occupied[0]
    assert summary.trades == (ref.trades, result.trades) and summary.daily[1] == result.daily
    assert result == run_track_a(raw, m, Arm.AL)
    assert result.config_hash != ref.config_hash and result.rule_hash == ref.rule_hash


def test_compared_prefix_invariance_future_and_early_winner_cannot_change_fit():
    raw, m = learned_fixture()
    result = run_track_a(raw, m, "AL")
    edited = replace(
        m,
        bars=tuple(
            hit(b.open_ms, False) if b.open_ms in (O - DAY, O + 8 * STEP) else b for b in m.bars
        ),
    )
    changed = run_track_a(raw, edited, "AL")
    assert result.labels[4].net_r != changed.labels[4].net_r
    assert changed.models == result.models and changed.folds == result.folds
    assert changed.decisions == result.decisions and changed.trades[0] == result.trades[0]
    assert changed.trades[-1].net_pnl < 0 < result.trades[-1].net_pnl


def test_pre_2022_march_cent_opens_in_reference_training():
    op = signal(TRAIN_START)
    price = D("100.01")
    bars = [bar(TRAIN_START + 15 * MINUTE, price, high=D(104))]
    r = run_track_a(tape(op), market([op], bars, start=TRAIN_START), "AL")
    assert reasons(r) == ["PRE_FIT"] and not r.trades
    assert r.folds[0].status == FitStatus.OK
    with localcontext(CONTEXT):
        q = D("76.923")
        buy = price * D("1.00015")
        sell = D("101.5") * D(".99985")
        assert r.labels[0].net_r == (q * (sell - buy) - q * (sell + buy) * D(".0005")) / (
            q * D(".71")
        )


def test_no_fit_no_risk_and_no_labels_for_missed_invalid_off_hours_cutoff():
    events = [
        signal(),
        signal(S + HOUR),
        signal(S + 2 * HOUR),
        signal(S + 3 * HOUR, compression=None),
        signal(S + 16 * HOUR),
        signal(END - DAY),
    ]
    result = run(events, [hit(O), bar(O + 2 * HOUR, protection_ok=False)], "AL")
    assert reasons(result) == [
        "UNSUPPORTED_INSUFFICIENT_SPANS",
        "MISSED_OPEN",
        "INVALID_OPEN",
        "MISSING_AL",
        "OFF_HOURS",
        "CUTOFF",
    ]
    assert result.eligible_ids == (events[0].event_id,) == tuple(r.event_id for r in result.labels)
    assert not result.trades and result.daily.nav_end == (CAPITAL,) * 4


def test_failed_fit_and_nonfinite_prediction_preserve_flat_policy(monkeypatch):
    import numpy as np
    from quant_research.v2.r21_learner import FittedRidgeModel

    raw, m = learned_fixture()
    with monkeypatch.context() as patch:

        def fail(*args):
            raise np.linalg.LinAlgError

        patch.setattr(np.linalg, "solve", fail)
        result = run_track_a(raw, m, "AL")
        assert not result.trades and result.folds[0].status == FitStatus.FIT_FAILED
        assert reasons(result)[5] == "FIT_FAILED"
    monkeypatch.setattr(FittedRidgeModel, "predict", lambda *args: [float("nan")])
    result = run_track_a(raw, m, "AL")
    assert not result.trades and reasons(result)[5] == "INVALID_PREDICTION"


def test_diagnostic_24_7_isolated_no_context_refits_and_first_quarter_thinning():
    raw, m = learned_fixture()
    extra = signal(S + 17 * HOUR, confirmation=D(1))
    events = [*raw.opportunities, extra]
    raw = tape(*events)
    m = market(events, [*m.bars, hit(O + 17 * HOUR)], start=m.start_ms)
    normal = run_track_a(raw, m, "AL")
    full = run_track_a(raw, m, "AL", diagnostic_24_7=True)
    assert replace(full, diagnostic_24_7=None) == normal and reasons(normal)[-1] == "OFF_HOURS"
    assert reasons(full.diagnostic_24_7)[-1] == "FILLED"
    assert full.diagnostic_24_7.models == normal.models and not full.diagnostic_24_7.labels
    assert not full.diagnostic_only and full.diagnostic_24_7.diagnostic_only
    with pytest.raises(ResearchError, match="Matching"):
        run_track_a(raw, m, "AL", scenario="S2", base=full.diagnostic_24_7)
    with pytest.raises(ResearchError, match="Matching"):
        run_track_a(raw, replace(m, order_tick=D(".01")), "AL", scenario="S2", base=normal)
    ablation = run_track_a(raw, m, "AL_NO_CONTEXT")
    assert ablation.folds[0].kept_features == ()
    assert ablation.models[0].feature_names == feature_names(BTC, context=False)
    assert (
        ablation.folds[0].model_hash != normal.folds[0].model_hash
        and reasons(ablation)[5] == "FILLED"
    )
    thinned = run_track_a(raw, m, "A0_THINNED", base=normal)
    assert thinned.trades == run_track_a(raw, m, "A0").trades
    assert ablation.diagnostic_only and thinned.diagnostic_only


def test_scenarios_frozen_models_recomputed_entry_occupancy_and_costs():
    raw, m = learned_fixture()
    base = run_track_a(raw, m, "AL")
    with pytest.raises(ResearchError):
        run_track_a(raw, m, "AL", scenario="SLOW")
    for scenario in list(Scenario)[1:]:
        r = run_track_a(raw, m, "AL", scenario=scenario, base=base)
        assert r.models == base.models and r.folds == base.folds and not r.labels
        assert r.config_hash != base.config_hash
        assert r.diagnostic_only
        assert r.decisions[0].prediction == base.decisions[5].prediction
        if scenario == Scenario.SLOW:
            assert "MISSED_OPEN" in reasons(r) and not r.trades
        if scenario == Scenario.LEGACY:
            assert r.trades[0].entry.time_ms == O + 2 * STEP
        if scenario == Scenario.S2:
            assert r.daily.fee_cost[0] > base.daily.fee_cost[0]
            assert r.trades[1].entry.delta < base.trades[1].entry.delta
    op = signal()
    costs = {}
    for scenario in Scenario:
        t = S + scenario.delay_ms
        events = [
            Settlement(t + STEP, D("-.001"), "credit"),
            Settlement(t + 2 * STEP, D(".0001"), "debit"),
        ]
        m = market([op], [bar(t), bar(t + STEP), hit(t + 2 * STEP)], events)
        r = run_track_a(tape(op), m, "A0", scenario=scenario)
        (trade,) = r.trades
        assert trade.entry.time_ms == t
        assert trade.entry.price == P * (1 + D(".00015") * scenario.friction_scale)
        assert (
            trade.entry.fee
            == trade.entry.delta * trade.entry.price * D(".0005") * scenario.friction_scale
        )
        expect = D("-.0001") if scenario in (Scenario.S5, Scenario.COMBINED) else D(".0009")
        assert trade.funding_pnl == expect * trade.entry.delta * P
        costs[scenario] = trade.net_pnl
    assert costs[Scenario.S1] > costs[Scenario.S2] > costs[Scenario.S5] > costs[Scenario.COMBINED]


def test_quarter_boundary_position_survives_refit_and_thinning_before_occupancy():
    april = 1680307200000
    raw, m = learned_fixture()
    last = signal(april - DAY, confirmation=D(1))
    next_event = signal(april, confirmation=D(-1))
    more = [signal(april + (i + 1) * HOUR) for i in range(12)]
    events = [*raw.opportunities, last, next_event, *more]
    entry = last.decision_ms + 15 * MINUTE
    bars = [
        *m.bars,
        *(bar(t) for t in range(entry, entry + DAY + STEP, STEP)),
        *(hit(e.decision_ms + 15 * MINUTE) for e in more),
    ]
    m = market(events, bars, start=m.start_ms, end=april + 3 * DAY)
    raw = tape(*events)
    base = run_track_a(raw, m, "AL")
    assert len(base.folds) == 2 and base.folds[1].n_mature == len(base.labels) - 1 - len(more)
    assert reasons(base)[10] == "OCCUPIED"
    assert base.trades[2].exit.time_ms == april + 15 * MINUTE and base.trades[2].reason == "EXPIRY"
    thinned = run_track_a(raw, m, "A0_THINNED", base=base)
    from quant_research._common import domain_digest

    # Q1 AL took three of four executable pre-filter opportunities.
    for d in thinned.decisions:
        if d.event_id[2] >= april:
            draw = int(domain_digest("R21_A0_THIN_V1", d.event_id), 16)
            assert (d.reason == "THINNED") == (draw * 4 >= 3 * (1 << 256))
    assert "THINNED" in reasons(thinned)


def test_input_boundaries_and_no_policy_switch():
    op = signal()
    for events in ([op, op], [signal(S + 1)], [signal(side=0)]):
        with pytest.raises(ResearchError):
            run(events, [hit(O)])
    with pytest.raises(ResearchError):
        run([op], [hit(O)], "F5_B_96H")
    with pytest.raises(ResearchError):
        run_track_a(tape(op), replace(market([op]), end_ms=1777593600000 + DAY), "A0")
    assert reasons(run([signal(confirmation=ZERO)], [hit(O)], "AD")) == ["DECLINED"]


def test_common_mask_and_reconciliation_keep_dates():
    rows = eth_frames()
    raw = build_opportunity_tape(ETH, rows)
    m = market(raw.opportunities, [hit(O)])
    a0 = run_track_a(raw, m, "A0")
    ad = run_track_a(raw, m, "AD")
    assert reconcile(a0, ad).common_complete == (raw.opportunities[0].event_id,)
    partial = build_opportunity_tape(
        ETH, [*rows[:-1], replace(rows[-1], vol_compression_ratio_6_60=None)]
    )
    other = run_track_a(partial, m, "AL")
    assert reconcile(a0, other).common_complete == ()
    assert a0.daily.calendar_dates == other.daily.calendar_dates


def test_unpriced_label_has_separate_hold_and_never_posts_to_account():
    earlier = signal(S - 3 * DAY)
    current = signal()
    events = [earlier, current]
    first = earlier.decision_ms + 15 * MINUTE
    data = market(
        events,
        [hit(first, False), hit(O)],
        [Settlement(first + 31, D(".001"), "actual")],
        start=S - 4 * DAY,
    )
    r = run_track_a(tape(*events), data, "AL")
    assert r.status == "HOLD" and r.holds[0].scope == "LABEL"
    assert r.holds[0].reason == "AMBIGUOUS_OFFGRID_FUNDING"
    assert r.folds[0].status == FitStatus.FIT_FAILED and not r.trades
    assert all(r.daily.valid_date) and all(p.nav == CAPITAL for p in r.postings)


def test_publication_at_fit_purges_mature_trade_without_changing_prices():
    raw, m = learned_fixture()

    def released(at):
        bars = (replace(m.bars[0], label_available_ms=at), *m.bars[1:])
        return run_track_a(raw, replace(m, bars=bars), "AL")

    on_time, late = released(S - 1), released(S)
    assert on_time.labels[0].net_r == late.labels[0].net_r
    assert late.labels[0].horizon_ms < S and late.labels[0].available_ms == S
    assert on_time.folds[0].n_mature == 4 and late.folds[0].n_mature == 3
    assert late.folds[0].model_hash != on_time.folds[0].model_hash


def test_actual_ambiguous_stop_first_tie_retained_on_hold():
    op = signal()
    collision = Settlement(O + 1, D(".001"), "actual")
    m = market([op], [bar(O, high=D(105), low=D(95))], [collision])
    r = run_track_a(tape(op), m, "A0")
    assert r.ambiguous_tie_count == 1 and r.holds[0].ambiguous_tie
    assert r.holds[0].fills[1].reference == D("99.30")


def test_unambiguous_prefix_is_retained_when_later_protective_fill_collides():
    events = [signal(), signal(S + DAY)]
    later = O + DAY
    data = market(events, [hit(O), hit(later, False)], [Settlement(later + 1, D(".001"), "actual")])
    r = run_track_a(tape(*events), data, "A0")
    assert r.daily.valid_date == (True, False, False, False)
    assert r.daily.nav_end[0] == CAPITAL + r.trades[0].net_pnl
    assert r.holds[0].start_ms == later
