"""Fabricated records. No production feeds, policy fits or account data."""

from dataclasses import replace
from decimal import localcontext

import pytest
from quant_research._common import DAY, ZERO, D, ResearchError, exact
from quant_research.ml_research.empirical.contracts import EXEC_FRAME_MS as W
from quant_research.r22.lifecycle import (
    Cancel,
    Execution,
    Intent,
    Observation,
    Record,
    Terms,
    replay,
)
from quant_research.v2.economics import Fill, Mark, Settlement, reduce_events

T = 10 * DAY
TERMS = Terms(D(".01"), D(".1"), D(".1"), D(".05"), 1, 3)
FREE = Execution(ZERO, ZERO, ZERO)
COST = Execution(D(".001"), D(".002"), D(".03"))
PF, FF = "PROTECTIVE_FIRST", "FUNDING_FIRST"


def point(
    t,
    mark=100,
    trade=None,
    size=0,
    *,
    rate=None,
    sequence=None,
    start=None,
    available=None,
    source=None,
    terminal=False,
):
    value = Observation(
        D(mark),
        None if trade is None else D(trade),
        D(size),
        None if rate is None else D(rate),
        sequence,
    )
    return Record(
        "ETHUSDT",
        source or f"p{t}",
        t,
        t if available is None else available,
        value,
        "synthetic:test",
        start,
        terminal=terminal,
    )


def end(t, price=100):
    return point(t, price, price, terminal=True)


def enter(q=10, stop=90, key="in"):
    return Intent(key, D(q), D(stop))


def run(rows, actions, *, cash=1000, execution=FREE, schedule=(), scenario=FF, terms=TERMS):
    policy = actions if callable(actions) else lambda row, state: actions.get(row.source, ())
    steps = replay(
        rows,
        policy,
        cash=D(cash),
        terms=terms,
        execution=execution,
        funding_times=schedule,
        scenario=scenario,
    )
    reconcile(steps, cash)
    return steps


@exact
def reconcile(steps, cash):
    # Independent conservation check on every posting and returned state.
    balance, qty = D(cash), ZERO
    for step in steps:
        for p in step.postings:
            if p.delta:
                balance -= p.delta * p.price + p.fee
                qty += p.delta
            if p.rate is not None:
                assert p.funding == -qty * p.mark.price * p.rate
                balance += p.funding
            assert (p.cash, p.quantity, p.nav) == (balance, qty, balance + qty * p.mark.price)
        s = step.state
        assert (s.cash, s.quantity, s.nav) == (balance, qty, balance + qty * step.record.value.mark)
        assert s.protected == abs(qty)
    assert not qty


@pytest.mark.parametrize("side", [1, -1])
@pytest.mark.parametrize("rate", [".01", "-.01"])
def test_wp1_decimal_posting_parity(side, rate):
    start, close = T + W, T + 2 * W
    rows = [
        point(T),
        point(start, 100, 100, 2),
        point(close, 110, 110, 2, rate=rate, sequence=FF),
        end(close + W, 110),
    ]
    actions = {
        f"p{T}": [enter(2 * side, 100 - side * 20)],
        f"p{start}": [Intent("out", D(-2 * side))],
    }
    with localcontext() as ctx:
        ctx.prec = 4
        steps = run(rows, actions, execution=COST, schedule=[close])
    buy, sell = D("1.002"), D(".998")
    entry, exit_ = (buy, sell) if side == 1 else (sell, buy)
    entry *= 100
    exit_ *= 110
    tape = [
        Mark(T, T, D(100), f"p{T}"),
        Mark(start, start, D(100), f"p{start}"),
        Fill(start, "OPEN", D(2 * side), D(100), entry, entry * D(".002"), f"p{start}:OPEN:in"),
        Mark(close, close, D(110), f"p{close}"),
        Settlement(close, D(rate), f"p{close}"),
        Fill(close, "EXIT", D(-2 * side), D(110), exit_, exit_ * D(".002"), f"p{close}:EXIT:out"),
        Mark(close + W, close + W, D(110), f"p{close + W}"),
    ]
    oracle = reduce_events(
        tape,
        initial_cash=D(1000),
        start_ms=T,
        end_ms=T + DAY,
        funding_times=[close],
        tick=TERMS.tick,
        lot_step=TERMS.lot,
    )
    assert [p for step in steps for p in step.postings] == [
        p for p in oracle if p.phase != "SNAPSHOT"
    ]


def test_partial_race_prefix_availability_and_protected_residual():
    # Decision available at 3, effective at 4. Interval ending at 5 began too early.
    prefix = [
        point(1, available=3),
        point(5, 100, 95, 10, start=3),
        point(6, 100, 100, 2),
        point(8, 101, 101, 2),
        point(9, 102, 102, 6),
        point(10, 105, rate=".01"),
    ]
    actions = {"p1": [enter()], "p6": [Cancel("in")]}
    a = run(prefix + [point(11, 95, 88, 4), end(12)], actions, schedule=[10], execution=COST)
    b = run(prefix + [end(11, 120)], actions, schedule=[10], execution=COST)
    assert a[:6] == b[:6]
    assert a[1].state.orders[0].active_ms == 4 and a[1].state.quantity == 0
    first = a[2].state
    assert first.orders[0].cancel_ms == 9 and first.orders[0].remaining == 8
    assert first.reserved == D("82.4016") and first.reserved_risk == D("81.6")
    assert a[3].state.quantity == 4 and a[3].state.orders[0].remaining == 6
    (cancelled,) = a[4].finished
    assert (cancelled.status, cancelled.filled, cancelled.remaining) == ("CANCELLED", 4, 6)
    state = a[4].state
    assert state.protected == 4 and state.stop == 90 and not state.orders
    assert state.reserved == state.reserved_risk == 0
    assert (state.planned, state.filled, state.peak) == (102, D("42.804"), D("110.016"))
    assert a[5].postings[-1].funding == D("-4.2")
    assert a[6].postings[-1].phase == "PROTECTIVE"
    assert a[6].postings[-1].delta == -4 and a[6].postings[-1].price == D("87.824")
    assert a[-1].state.nav == D("943.5379")


def test_competing_orders_target_and_risk_through_add_and_reduction():
    def policy(row, s):
        if row.time_ms == 1:
            return [enter(5), enter(6, key="too-big")]
        if row.time_ms == 2:
            assert s.target("noop", D(5), D(90)) is None
            return [s.target("add", D(8), D(90))]
        if row.time_ms == 3:
            return [s.target("halve", D(4))]
        return ()

    steps = run(
        [
            point(1),
            point(2, 100, 100, 2),
            point(3, 102, 102, 6),
            point(4, 105, 105, 4),
            end(5, 106),
        ],
        policy,
        cash=100,
    )
    assert steps[0].finished[0].status == "REJECTED"
    assert steps[0].state.reserved == 50
    assert steps[1].state.reserved == 60 and steps[1].state.margin == 20
    assert steps[1].state.peak == 80 and steps[1].state.filled == 20
    assert [p.delta for p in steps[2].postings] == [0, 3, 3]
    assert steps[2].state.peak == steps[2].state.filled == 92
    assert steps[3].state.open_risk == 46 and steps[3].state.peak == 92
    assert all(s.state.planned == 50 for s in steps)
    assert steps[-1].state.nav == 132 and steps[-1].state.open_risk == 0


def test_recheck_after_price_move_and_fee_reservation():
    rows = [point(1), point(2, 110, 110, 10), end(3)]
    steps = run(rows, {"p1": [enter()]}, cash=100)
    assert steps[1].finished[0].status == "REJECTED"
    assert steps[1].state.filled == 0 and steps[-1].state.nav == 100
    steps = run(rows, {"p1": [enter()]}, cash=100, execution=COST)
    assert steps[0].finished[0].status == "REJECTED" and not steps[0].state.reserved


@pytest.mark.parametrize("sequence", [PF, FF, "UNKNOWN"])
@pytest.mark.parametrize("scenario", [PF, FF])
def test_protection_and_settlement_partial_residual(sequence, scenario):
    rows = [
        point(1),
        point(2, 100, 100, 4),
        point(7, 95, 89, 3, rate=".01", sequence=sequence),
        point(8, 100, 99, 10),
        end(9),
    ]
    steps = run(rows, {"p1": [enter(4)]}, schedule=[7], scenario=scenario)
    early = (scenario if sequence == "UNKNOWN" else sequence) == PF
    posts = steps[2].postings[1:]
    assert [p.phase for p in posts] == (
        ["PROTECTIVE", "FUNDING"] if early else ["FUNDING", "PROTECTIVE"]
    )
    assert sum(p.funding for p in posts) == (D("-.95") if early else D("-3.8"))
    assert steps[2].state.triggered and steps[2].state.protected == 1
    assert steps[3].postings[-1].delta == -1
    assert steps[-1].state.nav == (D("965.05") if early else D("962.2"))


@pytest.mark.parametrize("scenario", [PF, FF])
def test_known_off_grid_exit_precedes_coupon_and_open_follows(scenario):
    rows = [
        point(1),
        point(2, 100, 100, 4),
        point(6, 100, 100, 4),
        point(7, 100, 100, 3, rate=".01", sequence=PF),
        end(8),
    ]
    steps = run(
        rows,
        {"p1": [enter(4)], "p2": [Intent("out", D(-4))], "p6": [enter(-3, 110, "short")]},
        schedule=[7],
        scenario=scenario,
    )
    assert [p.phase for p in steps[3].postings] == ["MARK", "FUNDING", "OPEN"]
    assert steps[3].postings[1].funding == 0 and steps[-1].state.nav == 1000
    assert steps[-1].state.planned == 30


@pytest.mark.parametrize("side", [1, -1])
def test_adverse_mark_before_or_after_fill_despite_recovery(side):
    actions = {"p1": [enter(9 * side, 100 - side * 30)]}
    extreme = 100 - 8 * side
    # Two possible tapes for an uncertain intrabar execution. Close alone is identical.
    before = run([point(1), point(2, extreme), point(3, 100, 100, 9), end(4)], actions, cash=100)
    after = run([point(1), point(2, 100, 100, 9), point(3, extreme), end(4)], actions, cash=100)
    assert before[-1].state.nav == 100
    assert after[2].postings[-1].phase == "FORCED"
    assert after[2].postings[-1].reference == extreme
    assert after[-1].state.nav == 28


def test_gap_deficit_includes_costs_and_never_consumes_suffix():
    def rows():
        yield point(1)
        yield point(2, 100, 100, 9)
        yield point(3, 80)
        raise AssertionError("insolvent replay advanced")

    steps = run(rows(), {"p1": [enter(9)]}, cash=100, execution=COST)
    forced = steps[-1].postings[-1]
    assert (forced.phase, forced.price, forced.fee) == ("FORCED", D("77.44"), D(".69696"))
    assert steps[-1].state.insolvent and steps[-1].state.nav == D("-106.43876")


def test_terminal_expiry_costs_and_no_double_charge():
    steps = run([point(1), point(2, 100, 100, 2), end(3, 110)], {"p1": [enter(5)]}, execution=COST)
    last = steps[-1]
    assert last.finished[0].remaining == 3 and last.finished[0].status == "EXPIRED"
    assert last.state.reserved == 0 and last.state.protected == 0
    assert [p.phase for p in last.postings] == ["MARK", "TERMINAL"]
    assert last.postings[-1].price == D("109.78") and last.postings[-1].fee == D(".21956")
    assert last.state.nav == D("1018.74004")


@pytest.mark.parametrize(
    "rows,schedule,pattern",
    [
        ([point(1), point(1), end(2)], (), "duplicate"),
        ([point(1), end(3)], (2,), "Missing"),
        ([point(1, rate=".1"), point(2, rate=".1"), end(3)], (1,), "unscheduled"),
        ([point(1, 100, 100, 1, rate=".1"), end(2)], (1,), "timing"),
        ([point(1, available=3), end(2)], (), "Overlapping"),
        ([replace(point(1), time_unit="s"), end(2)], (), "fixture"),
        ([replace(point(1), value=Observation(None)), end(2)], (), "mark"),
        ([point(1), point(2, 100, "100.001", 2), end(3)], (), "tick"),
        ([point(1), point(2, 100, 100, "1.01"), end(3)], (), "lot"),
        ([point(1), point(2, 100, 100, 1)], (), "terminal"),
    ],
)
def test_unsupported_or_duplicate_input(rows, schedule, pattern):
    with pytest.raises(ResearchError, match=pattern):
        run(rows, {"p1": [enter()]}, schedule=schedule)


def test_cancel_before_delayed_decision_and_same_ms_fill_ids():
    rows = [
        point(1),
        point(2, 100, 100, 1),
        point(2, 100, 100, 2, source="again"),
        point(4, 100, 100, 1, available=6),
        end(7),
    ]

    def policy(row, state):
        if row.source == "p1":
            return [enter()]
        if row.source == "p2":
            return [Cancel("in")]
        if row.source == "p4":
            assert not state.orders and state.reserved == 0
        return ()

    steps = run(rows, policy)
    (order,) = steps[3].finished
    assert order.status == "CANCELLED" and order.cancel_ms == 5 and order.filled == 4
    assert len({p.source for s in steps for p in s.postings if p.delta}) == 4
    with pytest.raises(ResearchError, match="Split executable interval"):
        run(rows[:3] + [point(6, 100, 100, 1, start=3), end(7)], policy)


def test_coupon_can_trigger_maintenance_and_cancel_pending():
    rows = [point(1), point(2, 100, 100, 8), point(3, 100, rate=".08"), end(4)]
    steps = run(rows, {"p1": [enter()]}, cash=100, schedule=[3])
    assert [p.phase for p in steps[2].postings] == ["MARK", "FUNDING", "FORCED"]
    assert steps[2].finished[0].status == "FORCED"
    assert not steps[2].state.reserved and steps[-1].state.nav == 36


@pytest.mark.parametrize(
    "actions,pattern",
    [
        ([enter(1, key="in")], "duplicate"),
        ([enter(-1, 110, "flip")], "reversal"),
        ([Intent("a", D(-3)), Intent("b", D(-2))], "cross flat"),
    ],
)
def test_no_duplicate_or_over_reduction(actions, pattern):
    with pytest.raises(ResearchError, match=pattern):
        run([point(1), point(2, 100, 100, 4), end(3)], {"p1": [enter(4)], "p2": actions})
