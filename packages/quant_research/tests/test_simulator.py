from decimal import Decimal as D

import pytest
from quant_research._common import FRAMES, FUNDING_WIDTH, HOUR, encode
from quant_research.costs import CostModel
from quant_research.data_store import MarketTape
from quant_research.interfaces import (
    Decision,
    EntrySignal,
    ExitPlan,
    StrategySpec,
    Target,
    TradeIntent,
)
from quant_research.metrics import calculate_metrics
from quant_research.records import Funding, Kline
from quant_research.simulator import SimulationConfig, SimulationDataGap, Simulator

SYMBOL = "BTCUSDT"
WIDTH = FRAMES["5m"]


def bar(time_ms, *, open="100", high="101", low="99", close="100"):
    return Kline(SYMBOL, "5m", time_ms - WIDTH, time_ms, time_ms, open, high, low, close, "10")


class Scripted:
    spec = StrategySpec("fixture", "1", "regime@1", (), "entry@1", "exit@1")

    def __init__(self, decision, direction, max_hold, fractions, entry_band):
        self.decision = decision
        self.direction = direction
        self.max_hold = max_hold
        self.fractions = fractions
        self.entry_band = entry_band

    def reset(self, symbol):
        pass

    def evaluate(self, market):
        if market.decision_ms != self.decision:
            return ()
        entry = EntrySignal(
            "case",
            SYMBOL,
            self.decision,
            self.direction,
            "TREND_PULLBACK",
            "UP",
            *self.entry_band,
            self.decision + 8 * WIDTH,
        )
        if self.direction == "LONG":
            stop, target = "95", "110"
        else:
            stop, target = "105", "90"
        exits = ExitPlan(stop, (Target("TP1", target, self.fractions),), "5", self.max_hold)
        return (
            Decision(SYMBOL, market.decision_ms, "EXECUTABLE", intent=TradeIntent(entry, exits)),
        )


def run(
    rows,
    funding=(),
    *,
    start,
    end,
    direction="LONG",
    costs=None,
    max_hold=10 * HOUR,
    fraction="0.5",
    entry_band=("95", "105"),
    **simulation_options,
):
    tape = MarketTape(SYMBOL, {"5m": tuple(rows)}, tuple(funding), ())
    config = SimulationConfig(
        start, end, costs or CostModel("0.001", "0.002", "10", "20"), "2", **simulation_options
    )
    return Simulator(config).run(
        (tape,), lambda: Scripted(start, direction, max_hold, fraction, entry_band)
    )


def test_exact_partial_exit_costs_and_multi_settlement_funding():
    first, second = FUNDING_WIDTH, 2 * FUNDING_WIDTH
    start, terminal = first - 3 * WIDTH, second + 2 * WIDTH
    rows = [
        bar(time, high="120" if time == first + WIDTH else "101")
        for time in range(start, terminal + WIDTH, WIDTH)
    ]
    records = [
        Funding(SYMBOL, first, first, "0.001", "100"),
        Funding(SYMBOL, second, second, "-0.002"),
    ]
    outcome = run(rows, records, start=start, end=terminal + 1)
    (trade,) = outcome.trades
    assert trade.opened.time_ms == start + WIDTH
    assert trade.opened.price == D("100.10") and trade.opened.fee == D("0.4004")
    assert [(row.reason, row.price, row.fee, row.liquidity) for row in trade.exits] == [
        ("TP1", D("109.78"), D("0.10978"), "MAKER"),
        ("WINDOW_END", D("99.8"), D("0.1996"), "TAKER"),
    ]
    assert [(row.time_ms, row.quantity, row.cashflow, row.mark_basis) for row in trade.funding] == [
        (first, D(2), D("-0.20"), "ARCHIVED_MARK"),
        (second, D(1), D("0.20"), "LAST_CLOSED_5M_PROXY"),
    ]
    assert (
        trade.gross_pnl,
        trade.fees,
        trade.slippage,
        trade.funding_pnl,
        trade.net_pnl,
        trade.net_r,
    ) == (D(10), D("0.70978"), D("0.62"), D(0), D("8.67022"), D("0.867022"))
    assert outcome.metadata["historical_l2_bookticker_available"] is False
    assert outcome.metadata["funding_mark_proxy_events"] == 1
    metrics = calculate_metrics(outcome)
    assert metrics["trade_count"] == 1 and metrics["win_rate"] == 1
    assert metrics["net_expectancy_r"] == trade.net_r and metrics["profit_factor"] is None
    assert metrics["max_drawdown_r"] > 0 and metrics["max_drawdown_percent"] > 0
    assert metrics["cost_drag_usdt"]["total"] == D("1.32978")
    assert metrics["attribution"]["family"]["TREND_PULLBACK"]["net_pnl_usdt"] == trade.net_pnl


@pytest.mark.parametrize(
    ("side", "gap_open", "reference"), [("LONG", "92", "92"), ("SHORT", "108", "108")]
)
def test_stop_first_when_stop_and_target_are_touched(side, gap_open, reference):
    start = 5 * WIDTH
    rows = [
        bar(start),
        bar(start + WIDTH),
        bar(start + 2 * WIDTH, open=gap_open, high="115", low="85"),
        bar(start + 3 * WIDTH),
    ]
    result = run(rows, start=start, end=start + 4 * WIDTH, direction=side)
    (trade,) = result.trades
    assert result.ambiguous_intrabar_count == 1
    (exit_fill,) = trade.exits
    assert exit_fill.reason == "HARD_STOP" and exit_fill.reference_price == D(reference)
    assert exit_fill.quantity == trade.opened.quantity and exit_fill.liquidity == "TAKER"
    assert trade.net_pnl < 0


@pytest.mark.parametrize("offset_ms", [-100, 100])
def test_inside_bar_funding_uses_only_prior_close_and_short_credit(offset_ms):
    now = FUNDING_WIDTH
    start = now - 3 * WIDTH
    rows = [
        bar(time, high="103", close="102" if time > now else "100")
        for time in range(start, now + 4 * WIDTH, WIDTH)
    ]
    funding = Funding(SYMBOL, now + offset_ms, now + offset_ms, "0.01")
    (trade,) = run(rows, [funding], start=start, end=now + 4 * WIDTH, direction="SHORT").trades
    (posted,) = trade.funding
    assert posted.time_ms == now + offset_ms and posted.mark_price == D(100)
    assert posted.cashflow == D(2)


def test_settlement_boundary_happens_before_new_entry():
    now = FUNDING_WIDTH
    rows = [bar(time) for time in range(now - WIDTH, now + 3 * WIDTH, WIDTH)]
    funding = Funding(SYMBOL, now, now, "0.01", "100")
    (trade,) = run(rows, [funding], start=now - WIDTH, end=now + 3 * WIDTH).trades
    assert trade.opened.time_ms == now and trade.funding == ()


def test_missing_funding_and_execution_bars_fail_closed():
    now = FUNDING_WIDTH
    start, end = now - 3 * WIDTH, now + 3 * WIDTH
    rows = [bar(time) for time in range(start, end, WIDTH)]
    evidence = (Funding(SYMBOL, 0, 0, "0.01", interval_hours=8),)
    with pytest.raises(SimulationDataGap, match="Missing observed-cadence funding"):
        run(rows, evidence, start=start, end=end)
    with pytest.raises(SimulationDataGap, match="Missing observed-cadence funding"):
        run(rows, evidence, start=start, end=now + 1)
    with pytest.raises(SimulationDataGap, match="Missing 5m execution bar"):
        run(rows[:2] + rows[3:], start=start, end=end)
    result = run(rows[:1] + rows[2:], start=start, end=end)
    assert result.data_gap_count == 1 and result.canceled_entry_count == 1 and not result.trades


def test_trade_horizon_entry_band_and_replay_are_deterministic():
    start = 5 * WIDTH
    rows = [bar(time) for time in range(start, start + 6 * WIDTH, WIDTH)]
    kwargs = {"start": start, "end": start + 6 * WIDTH, "max_hold": WIDTH}
    first = run(rows, **kwargs)
    second = run(rows, **kwargs)
    assert encode(first) == encode(second) and first.ledger_hash == second.ledger_hash
    (trade,) = first.trades
    assert trade.exits[0].reason == "TIME_EXIT" and trade.closed_ms == start + 2 * WIDTH
    assert not run(rows, **kwargs, entry_band=("95", "100")).trades


def test_execution_coverage_includes_leading_and_trailing_gaps():
    start = 5 * WIDTH
    out = run([bar(start + WIDTH)], start=start, end=start + 3 * WIDTH)
    (coverage,) = out.execution_coverage
    assert (coverage.expected_bars, coverage.observed_bars, coverage.missing_bars) == (3, 1, 2)
    assert coverage.first_available_ms == coverage.last_available_ms == start + WIDTH
    assert out.trades == ()


@pytest.mark.parametrize("touch", ["stop", "target"])
def test_price_recovery_in_delayed_entry_bar_does_not_restore_entry(touch):
    start = 5 * WIDTH
    rows = [
        bar(start),
        bar(
            start + WIDTH,
            low="94" if touch == "stop" else "99",
            high="111" if touch == "target" else "101",
        ),
        bar(start + 2 * WIDTH),
    ]
    result = run(rows, start=start, end=start + 3 * WIDTH)
    assert result.trades == () and result.canceled_entry_count == 1
