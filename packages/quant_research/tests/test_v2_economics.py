"""Ordered, fabricated executions only. The foundation oracle resolves bars and ties."""

from dataclasses import replace
from decimal import localcontext

import pytest
from quant_research._common import DAY, D, ResearchError
from quant_research.ml_research.empirical.contracts import (
    EXEC_FRAME_MS as W,
)
from quant_research.ml_research.empirical.contracts import (
    HOLDOUT_CUTOFF_MS,
    SECONDARY_EXIT_ID,
)
from quant_research.ml_research.empirical.replay import (
    FillEvent,
    build_synthetic_daily_mtm_panel,
    build_synthetic_market_series,
    replay_synthetic_candidate,
)
from quant_research.v2.economics import Fill, Mark, Settlement, episode_fill, reduce_events

T = 10 * DAY
ENTRY = T - W
STEP = D("0.001")
CASH = D(1000)


def mark(t, price="100"):
    return Mark(t, t, D(price), "SYNTHETIC_MARK")


def fill(t, phase, delta, reference, source, price=None, fee="0"):
    return Fill(t, phase, D(delta), D(reference), D(price or reference), D(fee), source)


def book(events, schedule=(), **overrides):
    args = {
        "initial_cash": CASH,
        "start_ms": T - DAY,
        "end_ms": T + DAY,
        "tick": D("0.01"),
        "lot_step": STEP,
        "funding_times": schedule,
    }
    return reduce_events(events, **(args | overrides))


def episode(event, side=1, source="entry", scale="4"):
    return episode_fill(event, side=side, source=source, usdt_per_r=D(scale), lot_step=STEP)


def round_trip(side, rate, *, friction=False):
    buy, sell = (D("1.00015"), D("0.99985")) if friction else (D(1), D(1))
    entry, exit_ = (buy, sell) if side == 1 else (sell, buy)
    entry *= 100
    exit_ *= 110
    fee = D("0.0005") if friction else D(0)
    target = [
        mark(ENTRY),
        fill(ENTRY, "OPEN", 2 * side, 100, "in", entry, 2 * entry * fee),
        mark(T, "110"),
        Settlement(T, D(rate), "coupon"),
        fill(T, "EXIT", -2 * side, 110, "out", exit_, 2 * exit_ * fee),
    ]
    relative = target.copy()
    relative[1] = episode(
        FillEvent(ENTRY, 0.5, 100.0, float(entry), float(entry * fee / 2), "ENTRY"), side, "in"
    )
    relative[-1] = episode(
        FillEvent(T, -0.5, 110.0, float(exit_), float(exit_ * fee / 2), "TIME_EXIT", False),
        side,
        "out",
    )
    trace = book(target, [T])
    assert trace == book(relative, [T])
    return trace


@pytest.mark.parametrize(
    ("side", "rate", "terminal"),
    [
        (1, "0.01", "1017.80"),
        (-1, "0.01", "982.20"),
        (1, "-0.01", "1022.20"),
        (-1, "-0.01", "977.80"),
    ],
)
def test_signed_funding_equal_paths_and_daily_conservation(side, rate, terminal):
    for friction in (False, True):
        trace = round_trip(side, rate, friction=friction)
        _, opened, _, funding, midnight, closed, end = trace
        assert [p.phase for p in trace] == [
            "MARK",
            "OPEN",
            "MARK",
            "FUNDING",
            "SNAPSHOT",
            "EXIT",
            "SNAPSHOT",
        ]
        assert opened.quantity == 2 * side
        assert funding.funding == -2 * side * D(110) * D(rate)
        assert midnight.nav == opened.cash + 220 * side + funding.funding
        assert closed.quantity == 0 and closed.nav == end.cash == end.nav
        slip = sum(p.delta * (p.price - p.reference) for p in (opened, closed))
        fees = opened.fee + closed.fee
        assert slip == (D("0.063") if friction else 0)
        assert fees == (D("0.21") - side * D("0.0000015") if friction else 0)
        assert end.nav == D(terminal) - slip - fees
        assert end.nav - CASH == (midnight.nav - CASH) + (closed.nav - midnight.nav)


def test_partial_before_funding_gap_at_open_reversal_and_costly_terminal():
    terminal = T + DAY - 2 * W
    events = [
        mark(ENTRY),
        fill(ENTRY, "OPEN", 3, 100, "long"),
        mark(T, "110"),
        fill(T, "PROTECTIVE", -1, 112, "partial"),
        Settlement(T, D("0.01"), "midnight"),
        fill(T, "EXIT", -2, 95, "gap"),
        fill(T, "OPEN", -1, 95, "short"),
        mark(terminal, "90"),
        fill(terminal, "EXIT", 1, 90, "flatten", "90.02", "0.05"),
    ]
    trace = book(events, [T])
    relative = [
        events[0],
        episode(FillEvent(ENTRY, 0.75, 100, 100, 0, "ENTRY"), 1, "long"),
        events[2],
        episode(FillEvent(T, -0.25, 112, 112, 0, "TP1"), 1, "partial"),
        events[4],
        episode(FillEvent(T, -0.5, 95, 95, 0, "STOP_GAP", False), 1, "gap"),
        episode(FillEvent(T, 0.25, 95, 95, 0, "ENTRY"), -1, "short"),
        events[7],
        episode(FillEvent(terminal, -0.25, 90, 90.02, 0.0125, "END", False), -1, "flatten"),
    ]
    assert trace == book(iter(relative), iter([T]))
    partial, funding, snapshot, gap, short = trace[3:8]
    assert partial.quantity == 2 and partial.cash == 812
    assert funding.funding == D("-2.20") and snapshot.nav == D("1029.80")
    assert gap.nav == D("999.80") and short.quantity == -1 and short.nav == D("984.80")
    assert trace[-1].nav == D("1004.73")
    assert snapshot.nav - CASH + (trace[-1].nav - snapshot.nav) == D("4.73")
    with pytest.raises(ResearchError, match="order|increase"):
        book(events[:5] + [events[6], events[5]] + events[7:], [T])


def test_delayed_entry_pays_no_prior_coupon_and_future_does_not_size_it():
    opened = T + 3 * W
    prefix = [
        mark(T),
        Settlement(T, D("0.1"), "old"),
        mark(opened, "103"),
        Settlement(opened, D("-0.02"), "due"),
        fill(opened, "OPEN", 2, 103, "delayed"),
    ]

    def run(px):
        return book(
            prefix + [mark(opened + W, px), fill(opened + W, "EXIT", -2, px, "expiry")], [T, opened]
        )

    a, b = run("98"), run("112")
    assert a[:-3] == b[:-3] and a[-3].quantity == b[-3].quantity == 2
    assert [p.funding for p in a if p.phase == "FUNDING"] == [0, 0]
    assert a[-4].time_ms == opened and a[-4].cash == 794
    assert a[-1].nav == 990 and b[-1].nav == 1018


def test_flat_days_need_no_market_proxy_and_cutoff_is_exclusive():
    end = HOLDOUT_CUTOFF_MS
    trace = book([], start_ms=end - 3 * DAY, end_ms=end)
    assert [(p.time_ms, p.nav, p.mark) for p in trace] == [
        (end - 2 * DAY, CASH, None),
        (end - DAY, CASH, None),
        (end, CASH, None),
    ]
    with pytest.raises(ResearchError, match="cutoff"):
        book([mark(end)], start_ms=end - DAY, end_ms=end)
    with pytest.raises(ResearchError, match="cutoff"):
        book([], end_ms=end + DAY)


OPEN = fill(ENTRY, "OPEN", 2, 100, "entry")
EXIT = fill(T, "EXIT", -2, 100, "exit")
DUE = Settlement(T, D("0.01"), "due")


@pytest.mark.parametrize(
    ("events", "schedule", "error"),
    [
        ([OPEN], (), "Missing"),
        ([mark(ENTRY), OPEN, EXIT], (), "stale"),
        ([mark(ENTRY), OPEN, DUE], (T,), "settlement mark"),
        ([mark(ENTRY), OPEN, mark(T + W)], (), "stale"),
        ([Mark(T, T - W, D(100), "old")], (), "Stale"),
        ([Mark(T, T + W, D(100), "future")], (), "unavailable"),
        ([Mark(T, T - 1, D(100), "not closed")], (), "5m"),
        ([mark(T, "0")], (), "Invalid mark"),
        ([replace(mark(T), source="LAST_CLOSED_5M_PROXY")], (), "proxy"),
        ([mark(T), mark(T)], (), "Duplicate"),
        ([mark(T), mark(ENTRY)], (), "order"),
        ([mark(ENTRY), OPEN, OPEN], (), "Duplicate"),
        ([mark(T), DUE, DUE], (T,), "Duplicate"),
        ([mark(T), DUE], (), "unscheduled"),
        ([mark(T), replace(DUE, rate=D("NaN"))], (T,), "finite"),
        ([], (T,), "Missing scheduled"),
        ([mark(ENTRY), OPEN, mark(T), EXIT], (T,), "Missing scheduled"),
        ([], (T, T), "schedule"),
        ([], (T, ENTRY), "schedule"),
        ([mark(ENTRY), OPEN, mark(T), DUE, replace(EXIT, phase="PROTECTIVE")], (T,), "order"),
        ([mark(ENTRY), OPEN, mark(T), replace(EXIT, delta=D(-3))], (), "crossing"),
        ([mark(ENTRY), OPEN], (), "terminal"),
        ([mark(ENTRY), replace(OPEN, time_ms=ENTRY + 1)], (), "Off-grid"),
        ([mark(ENTRY), replace(OPEN, time_ms=T + DAY - W)], (), "cutoff"),
        ([mark(ENTRY), replace(OPEN, time_ms=T + DAY - 2 * W)], (), "terminal"),
    ],
)
def test_fail_closed(events, schedule, error):
    with pytest.raises(ResearchError, match=error):
        book(events, schedule)


@pytest.mark.parametrize(
    "field,value",
    [
        ("reference", "100.001"),
        ("delta", "1.0001"),
        ("delta", "0"),
        ("fee", "-1"),
        ("price", "0"),
        ("fee", "NaN"),
        ("price", "Infinity"),
    ],
)
def test_invalid_money_or_geometry(field, value):
    with pytest.raises(ResearchError, match="tick|finite"):
        book([mark(ENTRY), replace(OPEN, **{field: D(value)})])


def test_off_grid_settlement_needs_recent_available_mark_and_unambiguous_order():
    off = T + W - 1
    coupon = replace(DUE, time_ms=off)
    events = [mark(ENTRY), OPEN, replace(mark(T, "111"), time_ms=T + 1), coupon, mark(T + W)]
    # A mark first delivered after midnight cannot value a position at midnight.
    with pytest.raises(ResearchError, match="stale"):
        book(events, [off])
    events[2] = mark(T, "111")
    trace = book(events + [replace(EXIT, time_ms=T + W)], [off])
    assert trace[-1].cash == D("997.78")
    with pytest.raises(ResearchError, match="Ambiguous"):
        book(events + [replace(EXIT, time_ms=T + W, phase="PROTECTIVE")], [off])


def test_float_serialization_recovers_only_the_exact_normalized_lot():
    base = FillEvent(T, 1 / 1.2, 100.0, 100.015, 0.02, "ENTRY")
    with localcontext() as ctx:
        ctx.prec = 5
        actual = episode(base, -1, scale="2.4")
    assert (actual.delta, actual.fee, actual.price) == (D(-2), D("0.048"), D("100.015"))
    with pytest.raises(ResearchError, match="lot"):
        episode(replace(base, qty_delta=0.83332), scale="2.4")
    with pytest.raises(ResearchError, match="side"):
        episode(base, True)
    with pytest.raises(ResearchError, match="timing"):
        episode(replace(base, before_settlement=None), scale="2.4")


@pytest.mark.parametrize("case", ["tie", "gap", "staged"])
@pytest.mark.parametrize("side", [1, -1])
def test_foundation_synthetic_oracle(case, side):
    # The original replay chooses the stop, gap price and partial. Only its resulting
    # events enter the reducer. Use 2 USDT distance and a fixed 4 USDT per R.
    gap = case == "gap"
    staged = case == "staged"
    second = 100 - 3 * side if gap else 100 + 2 * side if staged else 100
    extremes = {
        "tie": (105, 95),
        "gap": (100, 100),
        "staged": (103, 100) if side == 1 else (100, 97),
    }[case]
    series = build_synthetic_market_series(
        "ETHUSDT",
        open_ms=[ENTRY, T],
        close_ms=[T, T + W],
        open_px=[100, second],
        high_px=[extremes[0], max(second, 100)],
        low_px=[extremes[1], min(second, 100)],
        close_px=[100, second],
        mark_close_ms=[T, T + W],
        mark_close_px=[101.2, 100],
        funding_time_ms=[T],
        funding_rate=[0.001],
    )
    event = {
        "event_id": "SYNTH:oracle",
        "symbol": series.symbol,
        "direction": side,
        "decision_ms": ENTRY - W,
        "actionable_ms": ENTRY,
        "next_eligible_5m_open_ms": ENTRY,
        "atr_pct_14": "0.01",
    }
    kwargs = {"exit_contract_id": SECONDARY_EXIT_ID} if staged else {}
    trade = replay_synthetic_candidate(event, series, **kwargs)
    assert trade.ambiguous_intrabar_tie == (case == "tie")
    assert trade.exit_raw_price == (second if gap else 100 + side if staged else 100 - 2 * side)
    fills = [episode(f, side, str(i)) for i, f in enumerate(trade.fills)]
    events = [mark(ENTRY), fills[0], mark(T, "101.2")]
    if not gap:
        events.append(fills[1])
    events.append(Settlement(T, D("0.001"), "midnight"))
    if gap:
        events.append(fills[1])
    if staged:
        events.extend([mark(T + W), fills[-1]])
    trace = book(events, [T])
    assert float((trace[-1].nav - CASH) / 4) == pytest.approx(trade.net_r, abs=1e-12)
    assert float(sum(p.funding for p in trace) / 4) == pytest.approx(trade.funding_r, abs=1e-12)
    assert float(sum(p.fee for p in trace) / 4) == pytest.approx(
        trade.entry_fee_r + trade.exit_fee_r, abs=1e-12
    )
    panel = build_synthetic_daily_mtm_panel(
        [trade], {series.symbol: series}, start_ms=T - DAY, end_ms=T + DAY
    )
    midnight, end = [p.nav for p in trace if p.phase == "SNAPSHOT"]
    days = [float((midnight - CASH) / 4), float((end - midnight) / 4)]
    if gap:
        # Foundation assigns even an open gap to the prior day. WP1 prices that
        # day at its closed mark, then posts the new opening execution.
        assert days[1] != 0 and panel.daily_mtm_r[1] == 0
        assert sum(days) == pytest.approx(sum(panel.daily_mtm_r), abs=1e-12)
    else:
        assert days == pytest.approx(panel.daily_mtm_r, abs=1e-12)
