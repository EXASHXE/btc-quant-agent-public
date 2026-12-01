"""Offline tests through the production research Simulator and actual Track B modules."""

from dataclasses import replace

import pytest
from quant_research._common import FRAMES, HOUR, D, ResearchError, encode
from quant_research.costs import CostModel
from quant_research.data_store import MarketTape
from quant_research.interfaces import StrategySpec, TrailingRule
from quant_research.metrics import r_metrics
from quant_research.records import Funding
from quant_research.simulator import CLOSED_5M_REFERENCE, NEXT_BAR_OPEN, SimulationConfig, Simulator
from quant_research.track_a.gates import TRACK_B_THRESHOLDS, _sufficiency, promotion_gates
from quant_research.track_b import TRACK_B_WARMUP_BARS, atr14_series, round_grid, tb01_core_96h
from test_track_b import (
    K4H_CLOSE_MS,
    MIRROR_SUM,
    SYMBOL,
    _build_track_b_slice,
    _kline,
    _mirror_kline,
)

WIDTH = FRAMES["5m"]


def _integrated_tape(direction, with_runner):
    long = _build_track_b_slice()
    strategy = tb01_core_96h()
    (decision,) = strategy.evaluate(long)
    plan = decision.intent.exit
    start = long.decision_ms
    t4, t8 = (K4H_CLOSE_MS + offset * HOUR for offset in (4, 8))
    entry = long.bars["1h"][-1].close
    tp1, tp2 = (target.price for target in plan.targets)
    tp1_high, tp2_high = tp1 + D("0.1"), tp2 + D(2)
    carry = tp1 - D("0.25")
    higher_rows = (
        *long.bars["4h"],
        _kline(SYMBOL, "4h", t4, entry, "1100", plan.hard_stop, carry),
        _kline(SYMBOL, "4h", t8, carry, tp2_high, carry - 2, carry),
    )
    trailing = round_grid(
        tp2_high - 2 * atr14_series(higher_rows[-90:])[-1], plan.trailing.tick, up=False
    )
    assert tp1_high - 2 * atr14_series(higher_rows[:-1][-90:])[-1] < entry < trailing
    terminal = (t8 if with_runner else t4) + WIDTH
    future = []
    for close_ms in range(start + WIDTH, terminal + WIDTH, WIDTH):
        prices = (entry, entry + D("0.2"), entry - D("0.2"), entry)
        if close_ms == t4:
            prices = (entry, tp1_high, entry - 1, carry)
        elif close_ms == terminal:
            stop = trailing if with_runner else entry
            prices = (stop + D("0.5"), stop + D("0.7"), stop - D("0.3"), stop)
        elif close_ms == t8 - WIDTH:
            prices = (carry, tp2_high, carry - D("0.2"), carry)
        elif close_ms > t4:
            prices = (carry, carry + D("0.1"), carry - D("0.1"), carry)
        future.append(_kline(SYMBOL, "5m", close_ms, *prices))
    hourly = tuple(
        _kline(SYMBOL, "1h", close_ms, carry, carry + 1, carry - 1, carry)
        for close_ms in range(start + HOUR, terminal + 1, HOUR)
    )
    bars = {
        **long.bars,
        "4h": higher_rows,
        "1h": (*long.bars["1h"], *hourly),
        "5m": (*long.bars["5m"], *future),
    }
    funding = (*long.funding, Funding(SYMBOL, t8, t8, "0.0001", carry, 8))
    if direction == "SHORT":
        bars = {frame: tuple(_mirror_kline(row) for row in rows) for frame, rows in bars.items()}
        funding = tuple(
            replace(row, rate=-row.rate, mark_price=MIRROR_SUM - row.mark_price) for row in funding
        )
    return MarketTape(SYMBOL, bars, funding, long.oi), start, terminal, entry, trailing, plan


@pytest.mark.parametrize("mode", (CLOSED_5M_REFERENCE, NEXT_BAR_OPEN))
@pytest.mark.parametrize("direction", ("LONG", "SHORT"))
@pytest.mark.parametrize("with_runner", (False, True))
def test_p3c_integrated_track_b_watermark_funding_and_partial_targets(mode, direction, with_runner):
    tape, start, terminal, entry, trailing, long_plan = _integrated_tape(direction, with_runner)
    config = SimulationConfig(
        start, terminal + 1, CostModel("0", "0", "0", "0"), execution_mode=mode
    )
    strategy = tb01_core_96h()
    assert type(strategy.spec) is StrategySpec
    assert dict(strategy.spec.warmup_bars) == dict(TRACK_B_WARMUP_BARS)
    simulator = Simulator(config)
    prepared = simulator.prepare((tape,), tb01_core_96h)
    assert [row.decision_ms for row in prepared.decisions] == [start]
    direct = strategy.evaluate(tape.slice(start, warmup_bars=TRACK_B_WARMUP_BARS))
    assert prepared.decisions == direct
    (trade,) = simulator.run((tape,), prepared=prepared).trades
    mapper = (lambda price: price) if direction == "LONG" else (lambda price: MIRROR_SUM - price)
    assert trade.intent.entry.direction == direction
    assert (
        type(trade.intent.exit.trailing) is TrailingRule
        and trade.intent.exit.trailing.trail_frame == "4h"
    )
    assert trade.opened.price == mapper(entry)
    assert trade.exits[0].reason == "TP1" and trade.exits[0].quantity == D("0.05")
    assert trade.exits[0].price == mapper(long_plan.targets[0].price)
    exit_fill = trade.exits[-1]
    assert exit_fill.time_ms == terminal
    if with_runner:
        assert trade.exits[1].reason == "TP2" and trade.exits[1].quantity == D("0.03")
        assert (exit_fill.reason, exit_fill.price, exit_fill.quantity) == (
            "TRAILING_STOP",
            mapper(trailing),
            D("0.02"),
        )
        (posted,) = trade.funding
        assert posted.time_ms == K4H_CLOSE_MS + 8 * HOUR
        assert posted.quantity == D("0.02")
        assert posted.cashflow == -D("0.02") * posted.mark_price * D("0.0001")
    else:
        assert (exit_fill.reason, exit_fill.price, exit_fill.quantity) == (
            "BREAKEVEN_STOP",
            mapper(entry),
            D("0.05"),
        )
        assert not trade.funding


def test_p3c_integrated_missing_oi_funding_kline_and_future_cutoff():
    tape, start, terminal, *_ = _integrated_tape("LONG", True)
    sim = Simulator(SimulationConfig(start, terminal + 1, CostModel("0", "0", "0", "0")))
    reference = sim.run((tape,), tb01_core_96h)
    no_oi = sim.run((replace(tape, oi=()),), tb01_core_96h)
    assert encode(reference.decisions) == encode(no_oi.decisions)
    assert reference.ledger_hash == no_oi.ledger_hash
    assert not sim.run((replace(tape, funding=()),), tb01_core_96h).decisions
    assert not sim.run(
        (replace(tape, funding=tape.funding[:20] + tape.funding[21:]),), tb01_core_96h
    ).decisions
    with pytest.raises(ResearchError, match="Insufficient warmup.*4h"):
        sim.prepare(
            (replace(tape, bars={**tape.bars, "4h": tape.bars["4h"][-40:]}),), tb01_core_96h
        )
    cutoff = K4H_CLOSE_MS + 4 * HOUR
    m5 = tuple(
        row if row.close_ms <= cutoff else replace(row, high=row.high + 1)
        for row in tape.bars["5m"]
    )
    altered = sim.run((replace(tape, bars={**tape.bars, "5m": m5}),), tb01_core_96h)
    assert encode([row for row in reference.decisions if row.decision_ms <= cutoff]) == encode(
        [row for row in altered.decisions if row.decision_ms <= cutoff]
    )
    observed_fills = lambda run: [
        fill
        for trade in run.trades
        for fill in (trade.opened, *trade.exits)
        if fill.time_ms <= cutoff
    ]
    assert observed_fills(reference) == observed_fills(altered)
    winning = r_metrics((reference,))["winning_holding_hours_p50"]
    assert winning == D(7)


def test_p3c_track_b_gate_boundaries():
    symbols = {
        symbol: {"trade_count": 15, "cumulative_net_r": D(3), "net_expectancy_r": D("0.2")}
        for symbol in ("BTCUSDT", "ETHUSDT", "SOLUSDT")
    }
    metrics = {
        **r_metrics(()),
        "trade_count": 45,
        "holding_hours_percentiles": {"p50": D(12), "p90": D(120)},
        "winning_holding_hours_p50": D(24),
        "net_expectancy_r": D("0.10"),
        "profit_factor_r": D("1.25"),
        "calmar_r": D("1.5"),
        "max_drawdown_r": D(10),
        "bootstrap_expectancy_p_value": D("0.05"),
        "window_end_trade_fraction": D("0.15"),
        "ex_window_end_expectancy_r": D("0.06"),
        "attribution": {
            "symbol": symbols,
            "direction": {"LONG": symbols["BTCUSDT"], "SHORT": symbols["ETHUSDT"]},
        },
        "cumulative_net_r": D(4),
    }
    window = {
        "wf_pooled": metrics,
        "windows": {"IS": metrics, **{f"WF{n}": metrics for n in range(1, 7)}},
    }
    trial = {
        "simulation_data_gaps": [],
        "scenarios": dict.fromkeys(
            (
                CLOSED_5M_REFERENCE,
                NEXT_BAR_OPEN,
                CLOSED_5M_REFERENCE + "_2X_SLIPPAGE",
                NEXT_BAR_OPEN + "_2X_SLIPPAGE",
                CLOSED_5M_REFERENCE + "_ALL_TAKER_2X_SLIPPAGE",
            ),
            window,
        ),
    }
    gates = promotion_gates(
        trial,
        {"net_expectancy_r": D("-0.1")},
        {"value": D("0.75")},
        integrity={},
        thresholds=TRACK_B_THRESHOLDS,
    )
    assert all(row["status"] == "PASS" for row in gates.values())
    for field, changed in (
        ("trade_count", 44),
        ("winning_holding_hours_p50", D("23.99")),
        ("holding_hours_percentiles", {"p50": D("11.99"), "p90": D(120)}),
        ("holding_hours_percentiles", {"p50": D(12), "p90": D("120.01")}),
    ):
        assert not all(
            _sufficiency({**metrics, field: changed}, symbols, TRACK_B_THRESHOLDS).values()
        )
    metrics.update(max_drawdown_r=D("10.01"), window_end_trade_fraction=D("0.1501"))
    gates = promotion_gates(
        trial,
        {"net_expectancy_r": D("-0.1")},
        {"value": D("0.75")},
        integrity={},
        thresholds=TRACK_B_THRESHOLDS,
    )
    assert not gates[2]["checks"]["max_drawdown_at_most_10r"]
    assert not gates[7]["checks"]["window_end_fraction_at_most_15pct"]


def test_p3c_protected_inputs_and_global_dsr_scope():
    from quant_research.metrics import sharpe_profile
    from quant_research.track_b.evaluation import _assert_offline_access, _global_reconciliation

    with pytest.raises(ResearchError, match="Network access denied"):
        _assert_offline_access("socket.__new__", ())
    with pytest.raises(ResearchError, match="Protected file access denied"):
        _assert_offline_access("open", ("/root/.quant-v080/state",))
    with pytest.raises(ResearchError, match="SQLite access"):
        _assert_offline_access("sqlite3.connect", ("file:///tmp/outside.sqlite?mode=ro",))
    _assert_offline_access(
        "sqlite3.connect", ("file:///root/.quant-research-data/dev_research.sqlite?mode=ro",)
    )

    values = (D("0.2"), D("-0.1"), D(0), D("0.5")) * 20
    profile = sharpe_profile(values)
    modes = (CLOSED_5M_REFERENCE, NEXT_BAR_OPEN)
    candidate = {"scenarios": {mode: {"is_and_wf_daily_sharpe": profile} for mode in modes}}
    historical = {**candidate, "deflated_sharpe_ratio": {"value": D("0.25"), "trial_count": 1}}
    rows = [
        {
            "slot": slot,
            "state": "COMPLETED",
            "metrics_summary": {
                "modes": {
                    mode: {"is_and_wf_daily_sharpe": str(profile["sharpe"])} for mode in modes
                }
            },
        }
        for slot in ("T00", "TA-01", "TB-01", "RN-05")
    ]
    joined = _global_reconciliation(
        rows, {"T00": candidate, "TA-01": historical}, {"TB-01": candidate, "RN-05": candidate}
    )
    assert joined["included_slots"] == ("RN-05", "TA-01", "TB-01")
    assert (
        joined["trial_count"]
        == joined["dsr_by_mode"][CLOSED_5M_REFERENCE]["TA-01"]["trial_count"]
        == 3
    )
    assert historical["deflated_sharpe_ratio"] == {"value": D("0.25"), "trial_count": 1}
