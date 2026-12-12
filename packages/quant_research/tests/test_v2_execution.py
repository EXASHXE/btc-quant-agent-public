"""T01–T10. All inputs are fabricated locally, including both reader manifests."""

import json
from dataclasses import replace
from decimal import ROUND_CEILING, ROUND_FLOOR

import numpy as np
import pandas as pd
import pytest
from quant_research._common import DAY, HOUR, SYMBOLS, D, ResearchError
from quant_research.costs import CostModel
from quant_research.data_store import MarketTape
from quant_research.exit_contract import common_stop_wrapper_hash
from quant_research.interfaces import Decision, ExitPlan, Target, TradeIntent, TrailingRule
from quant_research.interfaces import EntrySignal as NativeSignal
from quant_research.ml_data.contracts import PartitionKey
from quant_research.ml_data.feature_store.reader import FeatureStoreReader
from quant_research.ml_data.readers import DataCatalog, InventoryEntry
from quant_research.ml_research.empirical.contracts import EXEC_FRAME_MS as W
from quant_research.ml_research.empirical.contracts import HOLDOUT_CUTOFF_MS as END
from quant_research.ml_research.empirical.replay import (
    IndexedMarketSeries,
    build_daily_mtm_panel,
    replay_candidate_event,
)
from quant_research.records import Funding, Kline, MarketSlice, OpenInterest
from quant_research.simulator import NEXT_BAR_OPEN, PreparedSignals, SimulationConfig, Simulator
from quant_research.v2.contracts import INSTRUMENTS, EntrySignal, Pool, ProtocolConfig, RiskBasis
from quant_research.v2.exits import FIXED_REVERSION, STAGED_TREND
from quant_research.v2.feed import FeedRequirements, load_feed
from quant_research.v2.runner import (
    SCENARIOS,
    StrategyBook,
    run_comparator,
    run_portfolio,
    run_strategy,
)

START = END - 4 * DAY
BTC, ETH, SOL = SYMBOLS
LINK = "LINKUSDT"


def bars(start=START, n=288, price=100.0):
    times = start + np.arange(n) * W
    return pd.DataFrame(
        {
            "open_ms": times,
            "close_ms": times + W,
            "available_ms": times + W,
            "open": price,
            "high": price,
            "low": price,
            "close": price,
            "volume": 1.0,
        }
    )


def sources(root, *, symbols=(BTC,), start=START, market=None, context=False, feature=None):
    entries, parts = [], []
    for symbol in sorted(set(symbols) | ({BTC} if context else set())):
        path = root / f"{symbol}.parquet"
        (bars(start) if market is None else market).to_parquet(path, index=False)
        key = PartitionKey("binance", "perp", symbol, "klines", "5m")
        entries.append(InventoryEntry(key, "parquet", str(path), time_unit="ms").as_dict())
        file = f"features-{symbol}.parquet"
        data = (
            pd.DataFrame(
                {
                    "open_ms": [start - HOUR, start],
                    "close_ms": [start, start + HOUR],
                    "available_ms": [start, start + HOUR],
                    "atr_pct_14": [0.004, 0.006],
                }
            )
            if feature is None
            else feature.copy()
        )
        if symbol == BTC and context:
            data["available_ms"] += W
        data.to_parquet(root / file, index=False)
        parts.append(
            {
                "symbol": symbol,
                "frame": "1h",
                "venue": "binance",
                "market_type": "perp",
                "period_start_ms": start,
                "period_end_ms": start + DAY,
                "relative_path": file,
            }
        )
    (root / "feature_store_manifest.json").write_text(json.dumps({"partitions": parts}))
    return FeedRequirements(
        ProtocolConfig(start, start + DAY, symbols),
        DataCatalog.from_manifest({"entries": entries}),
        FeatureStoreReader(root),
        btc_context=("atr_pct_14",) if context else (),
    )


def replay(
    frame,
    spec=FIXED_REVERSION,
    *,
    direction=1,
    symbol=ETH,
    funding=(),
    scenario="S1",
    hourly=(),
    hold=None,
    marks=None,
):
    start = int(frame.open_ms.iloc[0])
    series = IndexedMarketSeries.from_dataframes(
        symbol,
        frame,
        mark_klines_5m=marks,
        funding_df=pd.DataFrame(funding, columns=["funding_time_ms", "funding_rate"]),
    )
    event = {
        "symbol": symbol,
        "direction": direction,
        "decision_ms": start - W,
        "actionable_ms": start,
        "next_eligible_5m_open_ms": start,
        "event_id": "SYNTH:t",
        "atr_pct_14": "0.004",
    }
    spec = replace(spec, max_hold_ms=hold or len(frame) * W)
    return replay_candidate_event(
        event, series, exit_spec=spec, scenario=SCENARIOS[scenario], hourly=hourly
    ), series


def book(name="a", symbol=BTC, decision=START, invalidation="90", symbols=None):
    signal = EntrySignal(name, name, symbol, decision, 1, D(invalidation))
    return StrategyBook(
        name, name, symbols or (symbol,), (signal,), replace(FIXED_REVERSION, max_hold_ms=2 * W)
    )


def test_t01_wrapper_and_default_universe():
    assert SYMBOLS == ("BTCUSDT", "ETHUSDT", "SOLUSDT")
    assert (
        common_stop_wrapper_hash(DAY)
        == "cb76a2388da7b8932facade819e2d11f9fbd4ee02b0605c1e7a072355036acaf"
    )


def test_t02_asof_abstention_staleness_and_gap(tmp_path):
    req = sources(tmp_path, symbols=(ETH,), context=True, market=bars().drop(10))
    feed = load_feed(Pool.L1, req)
    assert feed.coverage[0].missing_opens == (START + 10 * W,)
    assert feed.observation(ETH, START) is None
    assert feed.observation(ETH, START + W)["btc_atr_pct_14"] == 0.004
    assert feed.observation(ETH, START + HOUR) is None
    assert feed.observation(ETH, START + HOUR + W)["btc_atr_pct_14"] == 0.006
    assert feed.observation(ETH, START + 2 * HOUR) is None
    assert not run_strategy(feed, book(symbol=ETH, decision=START + W)).panel.valid_date[0]
    feed.features[ETH].loc[0, "atr_pct_14"] = np.nan
    assert feed.observation(ETH, START + W) is None
    invalid = feed.features[ETH].copy()
    invalid.loc[1, "available_ms"] -= 1
    with pytest.raises(ResearchError):
        load_feed(Pool.L1, sources(tmp_path, feature=invalid))


def test_t03_cutoff_continuity_and_incomplete_horizons(tmp_path):
    last = END - DAY
    feed = load_feed(Pool.L1, sources(tmp_path, start=last, market=bars(last, 287)))
    assert feed.coverage[0].expected_bars == 287
    assert not feed.coverage[0].missing_opens
    assert feed.series[BTC].close_ms[-1] == 1777593300000
    assert run_strategy(feed, book(decision=END - 3 * W)).rejected == (("a", "HORIZON"),)
    assert build_daily_mtm_panel([], {}, start_ms=last, end_ms=END).conservation_passed
    with pytest.raises(ResearchError, match="holdout"):
        replay(bars(END - W, 1))
    with pytest.raises(ResearchError, match="holdout"):
        replay(bars(END - 2 * W, 1), hold=2 * W)
    with pytest.raises(ResearchError, match="holdout"):
        replay(bars(n=1), funding=((END, 0.1),))
    with pytest.raises(ResearchError, match="holdout"):
        replay(bars(n=1).assign(available_ms=END))
    with pytest.raises(ResearchError, match="final execution"):
        replay(bars(n=2), hold=3 * W)
    with pytest.raises(ResearchError, match="irregular"):
        replay(bars(n=3).drop(1), hold=3 * W)
    with pytest.raises(ResearchError, match="holdout"):
        trade, series = replay(bars(n=2))
        build_daily_mtm_panel(
            [replace(trade, exit_time_ms=END)], {ETH: series}, start_ms=START, end_ms=END
        )


@pytest.mark.parametrize(
    ("symbol", "grid", "step", "minimum"),
    [
        (BTC, "0.1", "0.001", 50),
        (ETH, "0.01", "0.001", 20),
        (SOL, "0.01", "0.01", 5),
        (LINK, "0.001", "0.01", 20),
    ],
)
@pytest.mark.parametrize("direction", [1, -1])
def test_t04_grid_and_records(symbol, grid, step, minimum, direction):
    tick = D(grid)
    inst = INSTRUMENTS[symbol]
    assert (inst.tick, inst.lot_step, inst.minimum_notional) == (tick, D(step), minimum)
    row = Kline(symbol, "5m", START, START + W, START + W, "100", "100", "100", "100", "0")
    MarketSlice(
        symbol,
        START + W,
        {"5m": (row,)},
        (Funding(symbol, START, START, "0"),),
        (OpenInterest(symbol, START, START, "1"),),
    )
    entry = D("100") + tick
    t, _ = replay(bars(n=1, price=float(entry)), symbol=symbol, direction=direction)
    stop = (entry * (1 - direction * D(".012")) / tick).to_integral_value(
        rounding=ROUND_FLOOR if direction == 1 else ROUND_CEILING
    ) * tick
    target = ((entry + direction * abs(stop - entry) * D("1.25")) / tick).to_integral_value(
        rounding=ROUND_CEILING if direction == 1 else ROUND_FLOOR
    ) * tick
    assert t.hard_stop_price == float(stop)
    assert t.take_profit_price == float(target)
    assert t.fills[0].qty_delta == float(1 / abs(stop - entry))


@pytest.mark.parametrize(("symbol", "price"), [(BTC, "56978.06"), (SOL, "208.617")])
@pytest.mark.parametrize("direction", [1, -1])
@pytest.mark.parametrize("spec", [FIXED_REVERSION, STAGED_TREND], ids=["fixed", "staged"])
def test_t04_historical_fine_grid(symbol, price, direction, spec):
    entry = D(price)
    tick = INSTRUMENTS[symbol].tick
    assert entry % tick != 0
    stop = (entry * (1 - direction * D(".012")) / tick).to_integral_value(
        rounding=ROUND_FLOOR if direction == 1 else ROUND_CEILING
    ) * tick
    distance = abs(entry - stop)
    targets = [
        ((entry + direction * distance * t.r_multiple) / tick).to_integral_value(
            rounding=ROUND_CEILING if direction == 1 else ROUND_FLOOR
        )
        * tick
        for t in spec.targets
    ]
    frame = bars(n=1, price=float(entry))
    frame.loc[0, "high" if direction == 1 else "low"] = float(targets[-1])
    trade, _ = replay(frame, spec, symbol=symbol, direction=direction)
    assert trade.entry_open_price == trade.fills[0].raw_px == float(entry)
    assert trade.entry_fill_price == float(entry * (1 + direction * D(".00015")))
    assert trade.hard_stop_price == float(stop)
    assert trade.risk_1r_price_dist == float(distance)
    assert trade.fills[0].qty_delta == float(D(1) / distance)
    assert trade.take_profit_price == float(targets[0])
    assert [f.raw_px for f in trade.fills[1 : 1 + len(targets)]] == [
        float(target) for target in targets
    ]


@pytest.mark.parametrize("price", [0.0, -1.0, np.nan, np.inf, -np.inf])
def test_t04_invalid_entry_price(price):
    with pytest.raises(ResearchError, match="Invalid entry price"):
        replay(bars(n=1).assign(open=price))


def test_t04_pool_lock(tmp_path):
    req = sources(tmp_path, symbols=(LINK,))
    for pool in (Pool.L1, Pool.L3):
        with pytest.raises(ResearchError):
            load_feed(pool, req)
    for pool in (Pool.L2_FIRST_EXPOSURE, Pool.L2_RECHECK):
        assert tuple(load_feed(pool, req).series) == (LINK,)
    with pytest.raises(ResearchError):
        load_feed(Pool.L2_RECHECK, sources(tmp_path))


@pytest.mark.parametrize("price", [95.0, 110.0])
def test_t05_next_open_and_structural_only(tmp_path, price):
    frame = bars()
    frame.loc[1:, ["open", "high", "low", "close"]] = price
    feed = load_feed(Pool.L1, sources(tmp_path, market=frame))
    (trade,) = run_strategy(feed, book()).trades
    assert (trade.entry_open_ms, trade.entry_open_price) == (START + W, price)
    assert run_strategy(feed, book(invalidation=str(price))).rejected == (
        ("a", "STRUCTURAL_INVALIDATION"),
    )


def tape_from(rows, symbol=ETH):
    klines = tuple(
        Kline(
            symbol,
            "5m",
            r.open_ms,
            r.close_ms,
            r.close_ms,
            *(D(str(x)) for x in (r.open, r.high, r.low, r.close)),
            D(1),
        )
        for r in rows.itertuples()
    )
    return MarketTape(symbol, {"5m": klines}, (), ())


@pytest.mark.parametrize("staged", [True, False])
@pytest.mark.parametrize("direction", [1, -1])
def test_t06_decimal_oracle(staged, direction):
    rows = bars(n=6)
    sign = direction
    col = "high" if sign == 1 else "low"
    rows.loc[1, col] = 100 + sign * 2
    rows.loc[2, ["open", "low", "high", "close"]] = 100 + sign * 2
    rows.loc[2, col] = 100 + sign * 4
    rows.loc[3, ["open", "low", "high", "close"]] = 100 + sign * 3
    spec = STAGED_TREND if staged else FIXED_REVERSION
    t, _ = replay(rows.iloc[1:4], spec, direction=sign)
    decision = START + W
    signal = NativeSignal(
        "oracle",
        ETH,
        decision,
        "LONG" if sign == 1 else "SHORT",
        "test",
        "synthetic",
        "95",
        "105",
        decision + HOUR,
    )
    levels = (("TP1", "1.8", "0.5"), ("TP2", "3.36", "0.3")) if staged else (("TP1", "1.5", "1"),)
    targets = tuple(Target(k, 100 + sign * D(dist), D(frac)) for k, dist, frac in levels)
    trail = TrailingRule("TP1", True, "1h", 14, D(2)) if staged else None
    plan = ExitPlan(100 - sign * D("1.2"), targets, D("1.2"), 3 * W, trail)
    prepared = PreparedSignals(
        START,
        START + 6 * W,
        (ETH,),
        "oracle",
        (Decision(ETH, decision, "EXECUTABLE", intent=TradeIntent(signal, plan)),),
    )
    costs = CostModel(entry_slippage_bps="1.5", exit_slippage_bps="1.5", target_liquidity="TAKER")
    (native,) = (
        Simulator(SimulationConfig(START, START + 6 * W, costs, execution_mode=NEXT_BAR_OPEN))
        .run((tape_from(rows),), prepared=prepared)
        .trades
    )
    assert [
        (f.time_ms, float(f.reference_price), f.reason) for f in (native.opened, *native.exits)
    ] == [(f.timestamp, f.raw_px, f.reason) for f in t.fills]
    assert abs(float(native.net_r) - t.net_r) < 1e-12


def test_t07_gap_tie_breakeven_and_hourly_trail():
    frame = bars(n=2)
    frame.loc[1, ["open", "low", "high"]] = [97.0, 96.0, 104.0]
    t, _ = replay(frame)
    assert (t.exit_time_ms, t.exit_raw_price, t.exit_reason) == (START + W, 97, "HARD_STOP_GAP")
    frame.loc[1, "open"] = 100
    t, _ = replay(frame)
    assert t.ambiguous_intrabar_tie and t.exit_reason == "HARD_STOP" and t.exit_raw_price == 98.8
    frame = bars(n=2)
    frame.loc[0, "high"] = 104
    frame.loc[1, ["open", "high"]] = 102
    t, _ = replay(frame, STAGED_TREND)
    assert t.exit_reason == "BREAKEVEN_STOP" and t.exit_raw_price == t.entry_fill_price
    assert [-f.qty_delta / t.fills[0].qty_delta for f in t.fills[1:]] == pytest.approx(
        [0.5, 0.3, 0.2]
    )
    hours = tuple(
        Kline(ETH, "1h", ts - HOUR, ts, ts, "100", "100.5", "99.5", "100", "1")
        for ts in range(START - 31 * HOUR, START + HOUR, HOUR)
    )
    frame = bars(START - W, 2)
    frame.loc[0, "high"] = 104
    frame.loc[1, ["open", "high"]] = 103
    with pytest.raises(ResearchError, match="warmup"):
        replay(frame, STAGED_TREND, hourly=hours[1:])
    t, _ = replay(frame, STAGED_TREND, hourly=hours)
    assert (t.exit_time_ms, t.exit_raw_price, t.exit_reason) == (START + W, 102, "TRAILING_STOP")


@pytest.mark.parametrize(
    ("scenario", "slip", "fee"),
    [("S1", 0.00015, 0.0005), ("S2", 0.000225, 0.00075), ("S5", 0.00015, 0.0005)],
)
def test_t08_funding_order_and_friction(scenario, slip, fee):
    frame = bars(n=3)
    frame.loc[1, "high"] = 102
    frame.loc[2, ["open", "low", "high", "close"]] = 101
    rates = ((START, 0.1), (START + W + 1, 0.001), (START + 2 * W, 0.002), (START + 3 * W, -0.003))
    t, _ = replay(frame, STAGED_TREND, funding=rates, scenario=scenario)
    q = 1 / 1.2
    assert [f.remaining_qty for f in t.funding_events] == pytest.approx([q, q / 2, q / 2])
    funding = q * (-0.1 - 0.1 + (0 if scenario == "S5" else 0.1515))
    income = 101.4 * (1 - slip)
    cost = 100 * (1 + slip)
    assert abs(t.net_r - ((income - cost - fee * (income + cost)) * q + funding)) < 1e-12
    for col, price in (("high", 102.0), ("low", 98.0)):
        frame = bars(n=2)
        frame.loc[1, col] = price
        t, _ = replay(frame, funding=rates[:-1])
        assert [f.funding_time_ms for f in t.funding_events] == [START + W + 1]


def test_t09_midnight_partial_realization():
    frame = bars(START - 2 * W, 3)
    frame.loc[1, "high"] = 102
    frame.loc[2, ["open", "low", "high", "close"]] = 101
    marks = frame[["close_ms", "close"]].copy()
    marks.loc[1, "close"] = 101.2
    trade, series = replay(
        frame,
        STAGED_TREND,
        funding=((START, 0.001),),
        marks=marks,
        hourly=tuple(
            Kline(ETH, "1h", t - HOUR, t, t, "100", "101", "99", "100", "1")
            for t in range(START - 31 * HOUR, START + HOUR, HOUR)
        ),
    )
    panel = build_daily_mtm_panel([trade], {ETH: series}, start_ms=1638316800000, end_ms=END)
    assert len(panel.day_start_ms) == 1612
    entry, partial, _ = trade.fills
    expected = (
        (partial.fill_px + 101.2 - 2 * entry.fill_px - 0.1012) / 2.4 - entry.fee - partial.fee
    )
    assert abs(panel.daily_mtm_r[-5] - expected) < 1e-12
    assert panel.conservation_abs_diff < 1e-12
    assert abs(sum(panel.daily_mtm_r) - trade.net_r) < 1e-12


def test_t10_occupied_and_basis(tmp_path):
    feed = load_feed(Pool.L1, sources(tmp_path, symbols=SYMBOLS))
    a, b = book("z", symbols=SYMBOLS), book("b")
    b = replace(b, signals=b.signals + book("b", decision=START + 2 * W).signals)
    b = replace(b, signals=(b.signals[0], replace(b.signals[1], signal_id="later")))
    pair = run_portfolio(feed, a, b)
    assert pair.risk_basis == RiskBasis.PORTFOLIO
    assert [t.event_id for t in pair.trades] == ["z", "later"]
    assert pair.trades[0].exit_time_ms == pair.trades[1].entry_open_ms
    assert pair.rejected == (("b", "OCCUPANCY_BLOCKED"),)
    unit = run_strategy(feed, a)
    assert unit.risk_basis == RiskBasis.UNIT
    assert pair.trades[0].net_r == pytest.approx(unit.trades[0].net_r / 6)
    assert run_portfolio(feed, a).trades[0].net_r == pytest.approx(unit.trades[0].net_r / 3)
    assert sum(p.daily_net_r[0] for _, p in pair.contributions) == pytest.approx(
        pair.panel.daily_net_r[0]
    )


def test_t10_c3_native_admission_and_equal_risk(tmp_path, monkeypatch):
    feed = load_feed(Pool.L1, sources(tmp_path, symbols=(ETH, SOL)))
    rows = bars()

    def prepared(self, tapes, factory):
        name = tapes[0].symbol
        assert factory().instrument == INSTRUMENTS[name]
        signal = NativeSignal(
            "native",
            name,
            START + W,
            "LONG",
            "fixture",
            "test",
            "99",
            "101" if name == ETH else "100",
            START + 3 * W,
        )
        intent = TradeIntent(signal, ExitPlan("99", (), "2", 6 * HOUR))
        return PreparedSignals(
            START,
            START + DAY,
            (name,),
            "b2",
            (Decision(name, START + W, "EXECUTABLE", intent=intent),),
        )

    monkeypatch.setattr(Simulator, "prepare", prepared)
    result = run_comparator(feed, (tape_from(rows, ETH), tape_from(rows, SOL)))
    (trade,) = result.trades
    assert trade.symbol == ETH and trade.fills[0].qty_delta == 0.5
    assert trade.exit_time_ms - trade.entry_open_ms == 6 * HOUR
    assert result.risk_basis == RiskBasis.PORTFOLIO


def test_t08_legacy_partial_funding_and_midnight_mtm():
    frame = bars(START - W, 2)
    frame.loc[0, "high"] = 102
    frame.loc[1, ["open", "high"]] = 101
    series = IndexedMarketSeries.from_dataframes(
        ETH,
        frame,
        funding_df=pd.DataFrame(
            {"funding_time_ms": [START, START + W], "funding_rate": [0.001, 0.002]}
        ),
    )
    event = {
        "event_id": "SYNTH:legacy",
        "direction": 1,
        "symbol": ETH,
        "decision_ms": START - 2 * W,
        "actionable_ms": START - W,
        "next_eligible_5m_open_ms": START - W,
        "atr_pct_14": 0.005,
    }
    t = replay_candidate_event(event, series, exit_contract_id="EXIT_B_STAGED_TRAIL_48H")
    assert len(t.funding_events) == 1
    assert t.funding_events[0].remaining_qty == pytest.approx(0.5 / 1.2)
    assert t.exit_reason == "EXIT_B_TRAIL_STOP"
    raw = build_daily_mtm_panel([t], {ETH: series}, start_ms=START - DAY, end_ms=START + DAY)
    expected = (101.8 * 0.99985 + 100 - 2 * 100.015 - 0.1) / 2.4 - t.entry_fee_r - t.fills[1].fee
    assert abs(raw.daily_mtm_r[0] - expected) < 1e-12


def test_t10_c3_ambiguity_is_per_trade(tmp_path, monkeypatch):
    rows = bars()
    rows.loc[1, ["high", "low"]] = [103.0, 98.0]
    rows.loc[3, "low"] = 98.0
    feed = load_feed(Pool.L1, sources(tmp_path, symbols=(ETH,), market=rows))

    def prepared(self, tapes, factory):
        decisions = []
        for i in (1, 3):
            now = START + i * W
            signal = NativeSignal(str(i), ETH, now, "LONG", "test", "fixture", "99", "101", now + W)
            intent = TradeIntent(
                signal, ExitPlan("99", (Target("TP1", "102", "1"),), "2", 6 * HOUR)
            )
            decisions.append(Decision(ETH, now, "EXECUTABLE", intent=intent))
        return PreparedSignals(START, START + DAY, (ETH,), "synthetic", tuple(decisions))

    monkeypatch.setattr(Simulator, "prepare", prepared)
    result = run_comparator(feed, (tape_from(rows),))
    assert [t.ambiguous_intrabar_tie for t in result.trades] == [True, False]
