from dataclasses import replace

import pytest
from fixtures.generate import END_MS, SIGNAL_END, START_MS
from quant_research._common import (
    FRAMES,
    FUNDING_WIDTH,
    HOUR,
    MINUTE,
    D,
    ResearchError,
    digest,
    encode,
)
from quant_research.baseline_b2 import BaselineB2
from quant_research.costs import CostModel
from quant_research.data_store import MarketTape
from quant_research.interfaces import TrailingRule
from quant_research.metrics import (
    bootstrap_expectancy_p_value,
    calculate_metrics,
    deflated_sharpe_ratio,
    r_metrics,
    sharpe_profile,
)
from quant_research.records import Funding, Kline
from quant_research.registry import P3_SLOTS, ExperimentRegistry
from quant_research.simulator import CLOSED_5M_REFERENCE, NEXT_BAR_OPEN, SimulationConfig, Simulator
from quant_research.track_a import PRIMARY, WARMUP, TrackACalibratedB2
from quant_research.track_a.gates import compare_trials
from test_simulator import SYMBOL, WIDTH, Scripted, bar

P2_FIXTURE = {
    CLOSED_5M_REFERENCE: (
        "809f40eca2706cefca7ef26bd5a05fd8e39d71879234191483f4da11067f6c4e",
        "4cfbe54f8abf3e2c699ef5cf9f303d7589c8a2ed954e02e25b8b0bd2dbf5de5f",
    ),
    NEXT_BAR_OPEN: (
        "3ecc39748bfe1b1a3ab1e8966124904dc686f998a183539b6afc93d09cbf066b",
        "5ba51604957433ee3729e558092462c3d33c23d424e10f484a11b8ffc49fc9c6",
    ),
}


@pytest.mark.parametrize("mode", P2_FIXTURE)
def test_p2_anchor_ledger_metrics_byte_identity(fixture_store, mode):
    _, tapes = fixture_store().dataset((SYMBOL,), start_ms=START_MS, end_ms=END_MS)
    result = Simulator(SimulationConfig(START_MS, END_MS, execution_mode=mode)).run(
        tapes, BaselineB2
    )
    assert (result.ledger_hash, digest(calculate_metrics(result))) == P2_FIXTURE[mode]
    assert result.spec_hash == "9713ca983cfa95a2f387e980cdb2f6a5796f64a9bf582d59fc434ae576e5293e"


def test_p3_centered_block_bootstrap_and_dsr_edges():
    assert bootstrap_expectancy_p_value([D("0.2")] * 40) == 0
    assert bootstrap_expectancy_p_value([D("-0.2")] * 40) == 1
    assert bootstrap_expectancy_p_value([D(0)] * 40) == 1
    assert bootstrap_expectancy_p_value([]) is None
    values = tuple(map(D, ["4", "4", "3", "2", "-1", "-2", "-3", "-3", "-2", "-1"] * 4))
    trade = bootstrap_expectancy_p_value(values)
    calendar = bootstrap_expectancy_p_value(tuple(reversed(values[::2])))
    assert D(0) <= trade <= 1 and D(0) <= calendar <= 1 and trade != calendar
    assert bootstrap_expectancy_p_value(values) == trade
    assert deflated_sharpe_ratio(sharpe_profile([]), [], 0)["value"] is None
    assert deflated_sharpe_ratio(sharpe_profile([D(1)] * 40), [], 1)["value"] is None
    profile = sharpe_profile(tuple(map(D, (1, 2, 3, -2, 4))) * 30)
    single = deflated_sharpe_ratio(profile, [], 1)
    multiple = deflated_sharpe_ratio(profile, [D("-0.1"), D("0.1"), D("0.5")], 3)
    assert 0 < multiple["benchmark_daily_sharpe"]
    assert 0 < multiple["value"] < single["value"] <= 1
    assert multiple["trial_count"] == 3 and multiple["kurtosis"] > 0


def test_p3_registry_cap_and_same_spec_reuse(tmp_path):
    registry = ExperimentRegistry(tmp_path / "p3_experiments.sqlite")
    params = {"dataset_manifest_hash": "a" * 64}
    slots = [slot for group, codes in P3_SLOTS.items() if group != "ANCHOR" for slot in codes]
    for i, slot in enumerate(slots, 1):
        row = registry.reserve_p3(**params, slot=slot, spec_hash=f"{i:064x}")
        assert registry.reserve_p3(**params, slot=slot, spec_hash=f"{i:064x}") == row
        if slot.startswith("RN"):
            assert row["promotion_status"] == "NON_PROMOTABLE"
    assert registry.p3_budget(**params)["remaining"] == 0
    registry.reserve_p3(**params, slot="T00", spec_hash="b" * 64)
    assert len(registry.list_p3(**params)) == 25
    with pytest.raises(ResearchError, match="24-trial cap"):
        registry.reserve_p3(**params, slot="AU-03", spec_hash="c" * 64)
    with pytest.raises(ResearchError, match="already frozen"):
        registry.reserve_p3(**params, slot="AU-01", spec_hash="c" * 64)
    binding = {**params, "slot": "TA-01", "spec_hash": f"{1:064x}"}
    registry.finish_p3(**binding, metrics_summary={"closed": 1, "open": 2})
    with pytest.raises(ResearchError, match="immutable"):
        registry.finish_p3(**binding, metrics_summary={"closed": 2})


def scripted_tape(start, end, rows=None):
    return MarketTape(
        SYMBOL, {"5m": tuple(rows or (bar(t) for t in range(start, end, WIDTH)))}, (), ()
    )


def test_p3_boundary_censoring_and_calendar_cash_flow():
    start, end = 4 * WIDTH, 10 * WIDTH
    tape = scripted_tape(start, end)
    factory = lambda: Scripted(start, "LONG", HOUR, "0.5", ("95", "105"))
    config = SimulationConfig(start, end)
    engine = Simulator(config)
    prepared = engine.prepare((tape,), factory)
    regular = engine.run((tape,), prepared=prepared)
    censored = Simulator(config, censor_window_entries=True).run((tape,), prepared=prepared)
    assert r_metrics([regular])["window_end_trade_fraction"] == 1
    assert r_metrics([regular])["ex_window_end_expectancy_r"] is None
    assert not censored.trades and censored.censored_entry_count == 1
    assert censored.canceled_entry_count == 0
    assert censored.decisions == regular.decisions
    assert all(trade.closed_ms < end for trade in regular.trades)
    assert abs(sum(r_metrics([regular])["daily_equal_r"]) - regular.trades[0].net_r) < D("1e-25")


@pytest.mark.parametrize("mode", (CLOSED_5M_REFERENCE, NEXT_BAR_OPEN))
def test_p3_trailing_post_fill_watermark_and_next_bar(mode):
    boundary = 48 * HOUR
    start, end = boundary - 2 * WIDTH, boundary + 3 * WIDTH
    rows = (
        bar(start),
        bar(start + WIDTH, high="101"),
        bar(boundary, open="100", high="112", low="96", close="111"),
        bar(boundary + WIDTH, open="111", high="112", low="106", close="109"),
        bar(boundary + 2 * WIDTH),
    )
    hourly = tuple(
        Kline(
            SYMBOL,
            "1h",
            t - HOUR,
            t,
            t,
            "100",
            "140" if t == boundary else "101",
            "90" if t == boundary else "99",
            "100",
            "1",
        )
        for t in range(boundary - 32 * HOUR, boundary + 1, HOUR)
    )
    tape = MarketTape(SYMBOL, {"5m": rows, "1h": hourly}, (), ())

    class Trailing(Scripted):
        def evaluate(self, market):
            decisions = super().evaluate(market)
            if not decisions:
                return ()
            (decision,) = decisions
            plan = replace(
                decision.intent.exit, trailing=TrailingRule("TP1", True, "1h", 1, D("0.1"))
            )
            return (replace(decision, intent=replace(decision.intent, exit=plan)),)

    config = SimulationConfig(start, end, CostModel("0", "0", "0", "0"), execution_mode=mode)
    result = Simulator(config).run(
        (tape,),
        lambda: Trailing(start, "LONG", HOUR, "0.5", ("95", "105")),
    )
    (trade,) = result.trades
    assert [(row.reason, row.time_ms, row.reference_price) for row in trade.exits] == [
        ("TP1", boundary, D(110)),
        ("TRAILING_STOP", boundary + WIDTH, D(107)),
    ]


def _track_tape(store):
    _, tapes = store.dataset((SYMBOL,), start_ms=START_MS, end_ms=END_MS, warmup_bars=WARMUP)
    settlements = tuple(
        Funding(SYMBOL, t, t, "0.00001", interval_hours=8)
        for t in range(SIGNAL_END - 90 * FUNDING_WIDTH, SIGNAL_END + 1, FUNDING_WIDTH)
    )
    return replace(tapes[0], funding=settlements)


def test_track_a_core_32bar_isolation(fixture_store):
    tape = _track_tape(fixture_store(warmup=170))
    strategy = TrackACalibratedB2(PRIMARY["TA-04"])
    snapshot = tape.slice(START_MS, warmup_bars=strategy.spec.warmup_bars)
    assert {frame: len(rows) for frame, rows in snapshot.bars.items()} == {
        key: value for key, value in WARMUP.items() if key in FRAMES
    }
    assert len(snapshot.funding) == 90 and not snapshot.oi
    core = strategy._project(snapshot)
    for frame, bars in core.bars.items():
        assert len(bars) == 32
        assert [row.end_ms for row in bars] == [row.close_ms for row in snapshot.bars[frame][-32:]]


def test_track_a_missing_oi_and_funding_fail_closed(fixture_store):
    tape = _track_tape(fixture_store(warmup=170))
    config = SimulationConfig(START_MS, END_MS)
    factory = lambda: TrackACalibratedB2(PRIMARY["TA-01"])
    observed = Simulator(config).run((tape,), factory)
    empty_oi = Simulator(config).run((replace(tape, oi=()),), factory)
    assert encode(observed.decisions) == encode(empty_oi.decisions)
    assert observed.ledger_hash == empty_oi.ledger_hash
    no_funding = Simulator(config).run((replace(tape, funding=()),), factory)
    assert not no_funding.trades and no_funding.decisions[0].reasons == (
        "FUNDING_WARMUP_INSUFFICIENT",
    )
    gapped = Simulator(config).run(
        (replace(tape, funding=tape.funding[:5] + tape.funding[6:]),), factory
    )
    assert not gapped.trades and gapped.decisions[0].reasons == ("FUNDING_SERIES_GAP",)


def test_track_a_future_bar_mutation_invariance(fixture_store):
    cutoff = SIGNAL_END + 45 * MINUTE
    tape = _track_tape(fixture_store("original", warmup=170))
    mutated = _track_tape(fixture_store("future", warmup=170, mutate_after=cutoff))
    config = SimulationConfig(START_MS, END_MS)
    for key in PRIMARY:
        engine = Simulator(config)
        setup = lambda key=key: TrackACalibratedB2(PRIMARY[key])
        originals = engine.run((tape,), setup)
        changed = engine.run((mutated,), setup)
        assert encode([row for row in originals.decisions if row.decision_ms <= cutoff]) == encode(
            [row for row in changed.decisions if row.decision_ms <= cutoff]
        )
        for result in (originals, changed):
            assert all(row.closed_ms < END_MS for row in result.trades)

        def fills(result):
            return tuple(
                fill
                for trade in result.trades
                for fill in (trade.opened, *trade.exits)
                if fill.time_ms <= cutoff
            )

        assert encode(fills(originals)) == encode(fills(changed))


def test_track_a_exit_tie_prefers_calmar_then_drawdown_then_id():
    entr = {"net_expectancy_r": D("0.1000000000"), "calmar_r": D(2), "max_drawdown_r": D(3)}
    assert (
        compare_trials(
            {
                "TA-01": entr,
                "TA-02": {**entr, "net_expectancy_r": D("0.1000000008"), "calmar_r": D(1)},
                "TA-03": {**entr, "max_drawdown_r": D(1)},
            }
        )
        == "TA-03"
    )
    assert compare_trials({"TA-02": entr, "TA-01": entr}) == "TA-01"
