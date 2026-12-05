from dataclasses import replace
from decimal import localcontext

import pytest

from quant_research._common import FRAMES, HOUR, D, ResearchError
from quant_research.costs import CostModel, fill
from quant_research.exit_attribution import (
    ExitRejection,
    attribute_funnel_attrition,
    forward_horizon_scorecard,
)
from quant_research.exit_study_v2 import (
    ExitCohort,
    MatchedEpisode,
    attribute_blocker_cooccurrence,
    evaluate_exit_study,
)
from quant_research.interfaces import EntrySignal
from quant_research.records import Kline

M5 = FRAMES["5m"]
H4 = FRAMES["4h"]
CUT = 40 * H4


def bar(start, prices, *, frame="5m", symbol="BTCUSDT", short=False):
    opened, high, low, close = map(D, prices)
    if short:
        opened, high, low, close = (200 - opened, 200 - low, 200 - high, 200 - close)
    end = start + FRAMES[frame]
    return Kline(symbol, frame, start, end, end, opened, high, low, close, D(1))


def tape(*prices, cut=CUT, symbol="BTCUSDT", short=False):
    return tuple(bar(cut + i * M5, row, symbol=symbol, short=short) for i, row in enumerate(prices))


def structure(*, peaks=None, cut=CUT, symbol="BTCUSDT", short=False, future=0):
    peaks = {3: 110, 8: 120, 13: 130} if peaks is None else peaks
    return tuple(
        bar(
            cut + (i - 32) * H4,
            (99, peaks.get(i, 100), 98, 99),
            frame="4h",
            symbol=symbol,
            short=short,
        )
        for i in range(32 + future)
    )


def episode(bars=None, *, cut=CUT, short=False, symbol="BTCUSDT", episode_id="episode", **changes):
    signal = EntrySignal(
        "test-signal",
        symbol,
        cut,
        "SHORT" if short else "LONG",
        "B2",
        "TREND",
        D(98),
        D(102),
        cut + HOUR,
    )
    return replace(
        MatchedEpisode(
            episode_id,
            signal,
            True,
            D(100),
            D(110 if short else 90),
            D(2),
            D("0.01"),
            cut + 121 * HOUR,
            cut + 6 * HOUR,
            tape((100, 101, 99, 100), cut=cut, symbol=symbol, short=short)
            if bars is None
            else bars,
            structure(cut=cut, symbol=symbol, short=short),
        ),
        **changes,
    )


def evaluate(row, cohort=ExitCohort.FAITHFUL_B2):
    (result,) = evaluate_exit_study((row,), cohort=cohort)
    return result


@pytest.mark.parametrize("short", [False, True])
def test_matched_entry_risk_and_staged_quantity_parity(short):
    prices = [(100, 132, 99, 100)] * 12
    row = episode(tape(*prices, short=short), short=short, data_through_ms=CUT + HOUR)
    result = evaluate(row)
    a, b, c, d = result.arms
    assert [arm.arm for arm in result.arms] == list("ABCD")
    assert result.opened.time_ms == CUT and result.opened.reference_price == D(100)
    assert result.opened.quantity == row.quantity and result.initial_stop == row.hard_stop
    stop = fill(
        CostModel(),
        time_ms=CUT,
        sign=row.signal.sign,
        quantity=row.quantity,
        reference_price=row.hard_stop,
        reason="HARD_STOP",
    )
    assert result.initial_risk == (
        row.signal.sign * (result.opened.price - stop.price) * row.quantity
        + result.opened.fee
        + stop.fee
    )
    expected_fixed = (D("112.50"), D("118.50"), D("126.00"))
    assert tuple(target.price for target in a.targets) == (
        tuple(200 - price for price in expected_fixed) if short else expected_fixed
    )
    assert c.targets == a.targets and d.targets == b.targets and b.targets != a.targets
    for arm in result.arms:
        assert arm.status == "COMPLETE"
        assert [leg.reason for leg in arm.exits] == ["TP1", "TP2", "TP3"]
        assert [leg.quantity for leg in arm.exits] == [D(1), D("0.6"), D("0.4")]
        pnl = (
            sum(
                row.signal.sign * (leg.price - result.opened.price) * leg.quantity - leg.fee
                for leg in arm.exits
            )
            - result.opened.fee
        )
        with localcontext() as ctx:
            ctx.prec = 40
            assert arm.net_r == pnl / result.initial_risk
            assert arm.forward[0].modeled_exit_return == pnl / (result.opened.price * row.quantity)
        assert arm.forward[0].hold_duration_ms == M5
        assert [obs.horizon_hours for obs in arm.forward] == [1, 4, 6, 12, 24, 48, 72, 96, 120]
        assert (arm.forward[0].mfe, arm.forward[0].mae, arm.forward[0].forward_return) == (
            a.forward[0].mfe,
            a.forward[0].mae,
            a.forward[0].forward_return,
        )
    with localcontext() as ctx:
        ctx.prec = 6
        assert evaluate(row) == result


@pytest.mark.parametrize(
    ("peaks", "expected"),
    [
        ({}, "NO_TARGET"),
        ({3: 110, 8: 120}, "NO_TARGET"),
        ({3: "100.01", 8: "100.02", 13: "100.01"}, "WRONG_SIDE_TARGET"),
        ({3: "100.03", 8: 120, 13: 130}, "WRONG_SIDE_TARGET"),
    ],
)
def test_structure_targets_fail_closed_and_do_not_change_fixed_arms(peaks, expected):
    row = episode(tape((100, 130, 99, 100)), structure_bars=structure(peaks=peaks))
    result = evaluate(row)
    a, b, c, d = result.arms
    assert a.status == c.status == "COMPLETE"
    for arm in (b, d):
        assert arm.status == expected
        assert not arm.targets and not arm.exits
        assert arm.net_r is None and arm.censor_reason is None
        assert arm.forward[0].modeled_exit_return is None


def test_structure_uses_only_closed_contiguous_confirmations_at_the_cut():
    unconfirmed = structure(peaks={3: 110, 8: 120, 31: 130}, future=2)
    row = episode(structure_bars=unconfirmed)
    assert evaluate(row) == evaluate(replace(row, structure_bars=unconfirmed[:32]))
    assert evaluate(row).arms[1].status == "NO_TARGET"
    confirmed = structure(peaks={3: 110, 8: 120, 29: 130})
    assert len(evaluate(replace(row, structure_bars=confirmed)).arms[1].targets) == 3
    assert evaluate(replace(row, structure_bars=confirmed[:21] + confirmed[22:])).arms[
        1
    ].status == ("NO_TARGET")


@pytest.mark.parametrize("short", [False, True])
def test_stop_first_even_when_all_targets_are_touched_and_gap_prices_are_adverse(short):
    same_bar = episode(tape((100, 138, 89, 100), short=short), short=short)
    result = evaluate(same_bar)
    for arm in result.arms:
        (exit_fill,) = arm.exits
        assert exit_fill.reason == "HARD_STOP" and exit_fill.reference_price == result.initial_stop
        assert exit_fill.time_ms == CUT + M5 and arm.net_r == -1
    gap = episode(tape((100, 101, 99, 100), (88, 138, 87, 100), short=short), short=short)
    for arm in evaluate(gap).arms:
        (exit_fill,) = arm.exits
        assert exit_fill.reference_price == D(112 if short else 88)
        assert exit_fill.time_ms == CUT + M5 and arm.net_r < -1


def test_breakeven_applies_on_the_next_bar_and_d_has_no_breakeven_step():
    row = episode(tape((100, 113, 95, 101), (99, 110, 95, 101)))
    a, b, c, d = evaluate(row).arms
    assert [leg.reason for leg in c.exits] == ["TP1", "BREAKEVEN_STOP"]
    assert c.exits[-1].time_ms == CUT + M5 and c.exits[-1].reference_price == D(99)
    assert c.exits[-1].quantity == D(1)
    for arm in (a, b, d):
        assert [leg.reason for leg in arm.exits] == ["TP1"]
        assert arm.status == "CENSORED"


def test_high_volatility_adaptive_atr_trails_later_than_the_fixed_atr():
    calm = [(100, 101, 99, 100)] * 31
    path = tape(*calm, (100, 116, 99, 110), ("109.5", 110, 109, "109.5"), (105, 109, 104, 105))
    a, b, c, d = evaluate(episode(path)).arms
    assert [leg.reason for leg in c.exits] == ["TP1", "TRAILING_STOP"]
    assert [leg.reason for leg in d.exits] == ["TP1", "TRAILING_STOP"]
    assert c.exits[-1].reference_price == D("109.5")
    assert c.exits[-1].time_ms == CUT + 32 * M5
    assert d.exits[-1].reference_price == D(105)
    assert d.exits[-1].time_ms == CUT + 33 * M5
    assert a.status == b.status == "CENSORED"


def test_adaptive_stop_cannot_loosen_when_atr_rises_without_a_new_watermark():
    calm = [(100, 101, 99, 100)] * 31
    path = tape(
        *calm,
        (100, 116, 99, 115),
        (115, "115.5", 109, 115),
        ("108.2", 110, 108, 109),
    )
    d = evaluate(episode(path)).arms[3]
    assert [leg.reason for leg in d.exits] == ["TP1", "TRAILING_STOP"]
    assert d.exits[-1].reference_price == D("108.2")
    assert d.exits[-1].time_ms == CUT + 33 * M5


def test_horizon_returns_censoring_and_held_to_cap_have_separate_denominators():
    flat = (100, 101, 99, 100)
    complete = episode(tape(*([flat] * 72)), data_through_ms=CUT + 6 * HOUR)
    finished = evaluate(complete).arms[0]
    assert finished.exits[-1].reason == "TIME_EXIT"
    assert not finished.forward[0].expired and finished.forward[2].expired
    assert finished.forward[2].hold_duration_ms == 6 * HOUR
    assert finished.forward[3].censor_reason == "OBSERVATION_END"
    assert finished.forward[3].modeled_exit_return == finished.net_return

    partial = (100, 113, 99, 100)
    short_tape = episode(tape(partial), data_through_ms=CUT + M5)
    stopped_tape = replace(short_tape, bars=tape((100, 113, 89, 100)))
    for candidate, reason in (
        (short_tape, "OBSERVATION_END"),
        (replace(short_tape, data_through_ms=CUT + HOUR), "DATA_GAP"),
    ):
        censored = evaluate(candidate).arms[0]
        assert censored.status == "CENSORED" and censored.censor_reason == reason
        assert len(censored.exits) == 1 and censored.exits[0].reason == "TP1"
        assert censored.net_r is None and censored.forward[0].modeled_exit_return is None
        assert censored.forward[0].censor_reason == reason
    stopped = evaluate(stopped_tape).arms[0]
    summary = forward_horizon_scorecard(stopped.forward)["1h"]
    assert summary["censored_count"] == summary["modeled_exit_count"] == 1
    assert summary["mean_mfe"] is None and summary["mean_modeled_exit_return"] == stopped.net_return
    skipped = evaluate(replace(complete, window_end_ms=CUT + 6 * HOUR))
    assert skipped.status == "PLANNED_BOUNDARY_EXCLUSION" and not skipped.arms


def test_forward_bar_closing_on_the_window_edge_is_excluded():
    flat = (100, 101, 99, 100)
    bars = tape(*([flat] * 143), (100, 150, 50, 140))
    row = episode(bars, window_end_ms=CUT + 12 * HOUR, data_through_ms=CUT + 12 * HOUR)
    a = evaluate(row).arms[0]
    assert a.status == "COMPLETE" and a.exits[-1].reason == "TIME_EXIT"
    assert a.forward[3].censor_reason == "OBSERVATION_END"
    assert a.forward[3].observed_duration_ms == 143 * M5
    assert a.forward[3].mfe == a.forward[2].mfe
    assert a.forward[3].modeled_exit_return == a.net_return


def test_faithful_and_forced_cohorts_preserve_verdict_and_execution_vetoes():
    row = episode(b2_executable=False)
    faithful = evaluate(row)
    forced = evaluate(row, ExitCohort.FORCED_ENTRY_DIAGNOSTIC)
    assert faithful.status == "B2_INELIGIBLE" and faithful.opened is None and not faithful.arms
    assert forced.status == "EVALUATED" and forced.opened is not None
    assert not forced.b2_executable and forced.cohort is ExitCohort.FORCED_ENTRY_DIAGNOSTIC
    for prices, wide_band in [
        ((103, 104, 99, 100), False),  # outside original entry zone
        ((90, 100, 89, 100), True),  # raw open already at the hard stop
        (("112.50", 114, 110, 112), True),  # adverse fill past fixed TP1
    ]:
        invalid = episode(tape(prices))
        if wide_band:
            invalid = replace(
                invalid, signal=replace(invalid.signal, entry_low=D(80), entry_high=D(120))
            )
        for cohort in ExitCohort:
            veto = evaluate(invalid, cohort)
            assert veto.status == "ENTRY_VETO" and veto.opened is None and not veto.arms
    with pytest.raises(ResearchError, match="exact B2 verdict"):
        replace(row, b2_executable=1)


def test_deduplication_precedes_eligibility_and_rejects_conflicting_receipts():
    early = episode(b2_executable=False)
    late = episode(cut=CUT + H4)
    other = episode(symbol="ETHUSDT")
    ordered = evaluate_exit_study((late, early, other, early), cohort=ExitCohort.FAITHFUL_B2)
    reversed_rows = evaluate_exit_study((other, early, late), cohort=ExitCohort.FAITHFUL_B2)
    assert ordered == reversed_rows
    assert [(row.symbol, row.decision_ms, row.status) for row in ordered] == [
        ("BTCUSDT", CUT, "B2_INELIGIBLE"),
        ("ETHUSDT", CUT, "EVALUATED"),
    ]
    with pytest.raises(ResearchError, match="Conflicting"):
        evaluate_exit_study(
            (early, late, replace(late, quantity=D(3))), cohort=ExitCohort.FAITHFUL_B2
        )


def test_blocker_overlap_keeps_tp1_and_obstacle_distinct_from_first_rejection():
    broad, friction = ExitRejection.FIXED_R_VS_FIRST_OBSTACLE, ExitRejection.FRICTION
    rows = (
        (),
        ("TP1_REWARD_RISK", "FIRST_OBSTACLE_ROOM", "TP1_REWARD_RISK"),
        (friction, "TP1_REWARD_RISK"),
        (broad, friction, "FIRST_OBSTACLE_ROOM", "TP1_REWARD_RISK"),
    )
    result = attribute_blocker_cooccurrence(rows)
    assert result == attribute_blocker_cooccurrence(tuple(reversed(row)) for row in rows)
    assert (result["assessed_count"], result["passed_count"], result["rejected_count"]) == (4, 1, 3)
    assert result["by_reason"]["TP1_REWARD_RISK"] == {
        "count": 3,
        "share_of_assessed": D("0.75"),
        "share_of_rejected": D(1),
    }
    assert result["by_pair"][("TP1_REWARD_RISK", "FIRST_OBSTACLE_ROOM")]["count"] == 2
    assert result["by_pair"][("FRICTION", "TP1_REWARD_RISK")]["count"] == 2
    assert (
        attribute_blocker_cooccurrence(())["by_reason"]["ENTRY_ZONE"]["share_of_assessed"] is None
    )
    assert (
        attribute_funnel_attrition((None, broad, friction, broad))["by_reason"][broad]["count"] == 2
    )
    with pytest.raises(ResearchError, match="Unknown"):
        attribute_blocker_cooccurrence((("UNREGISTERED",),))
