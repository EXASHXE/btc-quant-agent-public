"""Deterministic synthetic ETH/BTC study. No file or network market sources."""

from dataclasses import replace
from math import log

import pytest
from quant_research._common import DAY, HOUR, MINUTE, D, ResearchError
from quant_research.r22 import lifecycle as life
from quant_research.r22.market import DEV_CUTOFF_MS, MarketProvenance, MarketQuality, MarketRecord
from quant_research.r22.s2_learned import (
    ASSETS,
    CASH,
    HORIZON,
    Label,
    Path,
    State,
    Tape,
    Unsupported,
    decide,
    execute,
    fit,
    observe,
    score,
)
from quant_research.r22.s2_learned_eval import evaluate

END = DEV_CUTOFF_MS
START = END - 4 * DAY
CALENDAR = (START, START + 2 * DAY, START + 3 * DAY, END)
ETH, BTC = ASSETS
BASE = Path()
PROV = MarketProvenance("fixture", ("memory",), "SYNTHETIC", "ms")


def direction(hour):
    return (1, 1, 1, 0, 0, 0, -1, -1, -1, 0, 0, 0)[hour % 12]


def price(hour, asset):
    return D(100 + (1 if asset == ETH else -1) * sum(direction(i) for i in range(hour % 12)))


class Fixture:
    """One common point history. Two overlapping hours per eligible decision."""

    def __init__(self):
        self.reads = []
        self.gap = None
        self.late = None
        self.hole = None

    def get(self, asset, stream, start):
        assert START - HOUR <= start < END
        hour = (start - START) // HOUR
        self.reads.append((stream, start))
        if (stream, start) == self.gap:
            return None
        if stream == "spot_1m":
            width = MINUTE
            values = {"close": 100 + direction(hour + 1), "volume": 2, "quote_volume": 200}
        elif stream == "features_1h":
            width = HOUR
            values = {
                "atr_pct_14": 0.01,
                "log_return_1": log(price(hour + 1, asset) / price(hour, asset)),
            }
        else:
            assert stream == "oi_5m"
            width = 0
            values = {"sum_open_interest": 1000 + (start // (5 * MINUTE)) % 13}
        event = start + width
        known = event if width else event + 5 * MINUTE
        if self.late == (stream, start):
            known += 1
        assert known < END
        return MarketRecord(
            asset,
            stream,
            event,
            known,
            "ms",
            values,
            MarketQuality(True),
            PROV,
            start if width else None,
            event if width else None,
        )

    def window(self, asset, start, terminal):
        assert START <= start < terminal < END and terminal == start + HORIZON
        self.reads.append(("window", terminal))
        if self.hole and start <= self.hole <= terminal:
            raise Unsupported("missing mark")
        records, coupons = [], []
        for t in (start, start + HOUR):
            hour = (t - START) // HOUR
            for minute in (0, 1, 2, 30, 59):
                now = t + minute * MINUTE
                mark = price(hour + (minute >= 30), asset)
                size = D(0 if hour % 17 == 0 else 3 if hour % 7 == 0 else 100)
                rate = None
                if minute == 30 and hour % 8 == 0:
                    now += 5
                    coupons.append(now)
                    rate = D("0.0001")
                obs = life.Observation(mark, mark, size, rate, "UNKNOWN" if rate else None)
                records.append(
                    life.Record(asset, str(now), now, now, obs, "fixture", terminal=now == terminal)
                )
        return Tape(tuple(records), tuple(coupons))


@pytest.mark.parametrize("asset", ASSETS)
def test_chronological_native_discovery(asset):
    f = Fixture()
    result = evaluate(f, asset, BASE, CALENDAR)
    assert result == evaluate(Fixture(), asset, BASE, CALENDAR)
    assert result["generator_kind"] == "LEARNED"
    assert max(t for _, t in f.reads) == END - MINUTE
    assert result["gaps"] == {END - HOUR: "terminal stub"}
    assert [fold["rows"] for fold in result["folds"]] == [47, 71]
    assert all(fold["last_maturity"] == fold["asof"] - MINUTE for fold in result["folds"])
    assert 0 < result["moves"] < result["paired"] == 47
    assert len(result["prediction_mse"]) == 4
    rows = result["rows"]
    assert rows[0]["actions"]["learned"] == (1 if asset == ETH else -1)
    assert {r["actions"]["learned"] for r in rows} == {-1, 0, 1}
    assert all(bool(r["actions"]["matched"]) == bool(r["actions"]["learned"]) for r in rows)
    assert all(set(r["alternatives"]) == {-1, 1} and r["value"]["cash"] == 0 for r in rows)
    assert result["decision"]["rule"]["disagreements"]
    assert result["decision"]["learned"]["missed_r"] > 0
    books = result["accounts"]
    assert books["cash"]["daily_nav"] == [CASH, CASH]
    learned = books["learned"]
    assert learned["fills"] and learned["nonfills"] and learned["displaced"]
    assert learned["capital_hours"] > 0 and learned["notional_hours"] > 0
    assert learned["fees"] > 0 and learned["impact"] > 0
    assert learned["daily_nav"][-1] == learned["nav"]
    assert float(learned["nav"] - CASH) == pytest.approx(
        sum(float(x["pnl"]) for x in learned["orders"])
    )
    assert [o["time"] for o in learned["orders"]] != [o["time"] for o in books["rule"]["orders"]]
    assert all(o["release"] <= n["time"] for o, n in zip(learned["orders"], learned["orders"][1:]))
    assert any(o["requested"] != learned["orders"][0]["requested"] for o in learned["orders"])


def test_fit_purge_group_weights_missingness_and_isolation():
    s = State(ETH, START, BASE, 1, 0, 0.01, None, START)
    samples = [
        Label(s, (-1, 1)),
        Label(replace(s, time=START + HOUR), (-1, 1)),
        Label(replace(s, time=START + 2 * HOUR, move=START + 2 * HOUR, dwell=-1), (1, -1)),
    ]
    cutoff = START + 5 * HOUR
    m = fit(samples, cutoff)
    assert m.center[0] == 0 and m.moves == 2 and m.intercept == (0, 0, 0.5, 0.5)
    for time in (cutoff - HORIZON, cutoff, cutoff + HOUR):
        poison = Label(replace(s, time=time, ret=1e8), (1e9, 1e9))
        assert fit(samples + [poison], cutoff) == m
    with pytest.raises(Unsupported):
        fit(samples, START + HOUR)
    with pytest.raises(ResearchError):
        fit(samples + [samples[0]], cutoff)
    with pytest.raises(ResearchError):
        score(m, replace(s, time=cutoff, asset=BTC))
    with pytest.raises(ResearchError):
        score(m, replace(s, time=cutoff, path=Path(10)))
    with pytest.raises(ResearchError):
        score(m, s)
    assert decide(score(m, replace(s, time=cutoff))) == 1
    assert decide((0.1, 0.1, 0, 0)) == decide((-1, -2, 1, 2)) == 0


def test_exact_lag_rebuild_and_halt_masks():
    f = Fixture()
    states = [observe(f, ETH, START, Path(lag), None) for lag in (5, 10, 15)]
    assert len({s.oi for s in states}) == 3
    assert all(s.features()[4] == s.oi for s in states)
    assert [t for stream, t in f.reads if stream == "oi_5m"][6::7] == [
        START - lag * MINUTE for lag in (5, 10, 15)
    ]
    f.late = ("oi_5m", START - 5 * MINUTE)
    assert observe(f, ETH, START, BASE, None).features()[-3:] == (0, 0, 1)
    assert observe(f, ETH, START, Path(10), None) == states[1]
    f.gap = ("oi_5m", START - 20 * MINUTE)
    assert observe(f, ETH, START, Path(10), None).oi is None
    f.gap = ("spot_1m", START - 8 * MINUTE)
    with pytest.raises(Unsupported):
        observe(f, ETH, START, BASE, None)
    f.late = ("features_1h", START - HOUR)
    with pytest.raises(Unsupported, match="features_1h"):
        observe(f, ETH, START, BASE, None)
    with pytest.raises(ResearchError):
        observe(f, ETH, END, BASE, None)
    with pytest.raises(ResearchError):
        evaluate(f, ETH, BASE, (*CALENDAR[:-1], END + HOUR))


def test_fill_costs_expiry_protection_and_ordering():
    f = Fixture()
    s = observe(f, ETH, START, BASE, None)
    tape = f.window(ETH, START, START + HORIZON)
    none = execute(s, 1, tape)
    assert none.pnl == none.coins == none.fees == none.net_r == 0
    assert none.release == START + 2 * MINUTE and none.capital_hours > 0
    rows = list(tape.rows)
    for i in (0, 1, 2, 3):
        rows[i] = replace(rows[i], value=replace(rows[i].value, capacity=D(3)))
    tape = replace(tape, rows=tuple(rows))
    base = execute(s, 1, tape)
    slow = execute(replace(s, path=Path(5, True)), 1, tape)
    assert base.first_fill == START + MINUTE and slow.first_fill == START + 2 * MINUTE
    assert base.coins == 6 < base.requested and slow.coins == 3
    assert base.filled < base.planned <= base.peak
    assert base.funding == D("-0.0606")
    assert base.impact == 6 * (D(100) + 102) * D("0.00015")
    assert base.fees == 6 * (D("100.015") + D("101.98470")) * D("0.0005")
    assert base.pnl == 12 - base.impact - base.fees + base.funding
    assert slow.impact / slow.coins > base.impact / base.coins
    assert base.release == START + HORIZON
    rows[3] = replace(rows[3], value=replace(rows[3].value, trade=D(97), capacity=D(10)))
    stop = replace(tape, rows=tuple(rows))
    a = execute(s, 1, stop)
    b = execute(replace(s, path=Path(ordering="FUNDING_FIRST")), 1, stop)
    assert a.status == "PROTECTIVE" and a.release == START + 30 * MINUTE + 5
    assert a.pnl - b.pnl == -b.funding == D("0.0606")
    with pytest.raises(ResearchError):
        execute(s, 1, replace(stop, funding_times=()))
    with pytest.raises(ResearchError):
        execute(s, 1, replace(stop, rows=stop.rows[:2] + stop.rows[3:]))


def test_exclusion_sensitivity_and_unsupported_account():
    f = Fixture()
    f.hole = START + 2 * DAY + 30 * MINUTE
    f.gap = ("spot_1m", START + 3 * DAY - MINUTE)
    result = evaluate(f, ETH, BASE, CALENDAR)
    stress = evaluate(f, ETH, BASE, CALENDAR, missing_r=-2.0)
    assert len(result["excluded"]) == 2
    assert result["gaps"][START + 3 * DAY] == "spot_1m"
    assert result["rows"][0]["unsupported"] == "missing mark"
    assert "returns" not in result["rows"][0]
    assert result["accounts"]["learned"]["unsupported"]
    assert "nav" not in result["accounts"]["learned"]
    assert result["accounts"]["cash"]["nav"] == CASH
    assert stress["folds"][0] == result["folds"][0]
    assert stress["folds"][1]["rows"] == result["folds"][1]["rows"] + 2
    assert stress["folds"][1]["slopes"] != result["folds"][1]["slopes"]


def test_paths_refit_and_reprice_without_moving_labels():
    base = evaluate(Fixture(), ETH, BASE, CALENDAR)
    stress = evaluate(Fixture(), ETH, Path(15, True, "FUNDING_FIRST"), CALENDAR)
    assert [r["time"] for r in base["rows"]] == [r["time"] for r in stress["rows"]]
    assert base["folds"][0]["center"] != stress["folds"][0]["center"]
    assert base["folds"][0]["slopes"] != stress["folds"][0]["slopes"]
    assert base["learned_lift_usdt"]["cash"] > stress["learned_lift_usdt"]["cash"]
    assert base["decision"]["learned"]["learned_lift_r"] == 0
    with pytest.raises(ResearchError):
        Path(0)


def test_unavailable_feature_and_execution_clock_fail_closed():
    f = Fixture()
    f.gap = ("oi_5m", START - 5 * MINUTE)
    state = observe(f, ETH, START, BASE, None)
    assert state.oi is None
    tape = f.window(ETH, START, START + HORIZON)
    late = replace(tape.rows[0], available_ms=START + 1)
    with pytest.raises(ResearchError, match="delayed"):
        execute(state, 1, replace(tape, rows=(late, *tape.rows[1:])))
    with pytest.raises(Unsupported, match="size"):
        execute(state, 1, tape, D(1))
    with pytest.raises(ResearchError):
        execute(replace(state, time=END - HOUR), 1, tape)
    f.gap = ("features_1h", START - HOUR)
    result = evaluate(f, ETH, BASE, CALENDAR)
    assert result["folds"][0]["rows"] == 46
    assert result["gaps"][START] == "features_1h"
