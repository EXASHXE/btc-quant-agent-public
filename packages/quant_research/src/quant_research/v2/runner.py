"""Schedule admission and shared-symbol occupancy. Replay owns all R accounting."""

from dataclasses import dataclass

import numpy as np

from .._common import HOUR, D, ResearchError, exact
from ..baseline_b2 import BaselineB2
from ..costs import CostModel
from ..ml_research.empirical.contracts import EXEC_FRAME_MS as WIDTH
from ..ml_research.empirical.contracts import HOLDOUT_CUTOFF_MS, SCENARIO_BY_ID
from ..ml_research.empirical.replay import FillEvent, account_fills, replay_candidate_event
from ..simulator import NEXT_BAR_OPEN, SimulationConfig, Simulator
from .contracts import INSTRUMENTS, EntrySignal, ExitSpec, Pool, RiskBasis, RunResult
from .feed import ResearchFeed
from .metrics import build_daily_panel

SCENARIOS = {
    name[:2]: SCENARIO_BY_ID[name] for name in ("S1_BASE", "S2_FRIC_1_5X", "S5_ADVERSE_FUNDING_1X")
}


@dataclass(frozen=True, slots=True)
class StrategyBook:
    strategy_id: str
    family_id: str
    symbols: tuple[str, ...]
    signals: tuple[EntrySignal, ...]
    exit_spec: ExitSpec


def _result(feed, scenario, basis, trades, rejected, books):
    cfg = feed.config
    reports = {r.symbol: r for r in feed.coverage}

    def panel(rows, symbols):
        return build_daily_panel(
            rows,
            feed.series,
            start_ms=cfg.start_ms,
            end_ms=cfg.end_ms,
            coverage=tuple(reports[s] for s in symbols),
            risk_basis=basis,
        )

    symbols = {s for book in books for s in book.symbols} if books else set(cfg.symbols)
    total = panel(trades, symbols)
    parts = (
        tuple(
            (
                book.strategy_id,
                panel([t for t in trades if t.strategy_id == book.strategy_id], book.symbols),
            )
            for book in books
        )
        if len(books) > 1
        else ()
    )
    for symbol in symbols:
        if len(symbols) > 1:
            panel([t for t in trades if t.symbol == symbol], (symbol,))
    return RunResult(scenario, basis, total, tuple(trades), tuple(rejected), parts)


@exact
def _run(feed, books, scenario, basis):
    cfg = feed.config
    sc = SCENARIOS[scenario]
    if len({b.strategy_id for b in books}) != len(books):
        raise ResearchError("Duplicate strategy")
    candidates = []
    for priority, book in enumerate(books):
        if (
            not book.symbols
            or not set(book.symbols) <= set(cfg.symbols)
            or len(book.symbols) != len(set(book.symbols))
            or len({s.signal_id for s in book.signals}) != len(book.signals)
        ):
            raise ResearchError("Invalid tradable universe or duplicate signal")
        weight = D(1) if basis == RiskBasis.UNIT else D(1) / (len(books) * len(book.symbols))
        for signal in book.signals:
            if signal.strategy_id != book.strategy_id or signal.symbol not in book.symbols:
                raise ResearchError("Signal outside strategy")
            candidates.append(
                (
                    signal.decision_ms,
                    priority,
                    book.family_id,
                    signal.signal_id,
                    signal,
                    weight,
                    book.exit_spec,
                )
            )

    trades, rejected, occupied = [], [], {}
    for decision, _, _, event_id, signal, weight, spec in sorted(candidates):
        symbol = signal.symbol
        entry = decision + WIDTH
        series = feed.series[symbol]
        if decision < cfg.start_ms or entry + spec.max_hold_ms >= cfg.end_ms:
            rejected.append((event_id, "HORIZON"))
            continue
        if occupied.get(symbol, 0) > entry:
            rejected.append((event_id, "OCCUPANCY_BLOCKED"))
            continue
        obs = feed.observation(symbol, decision)
        idx = np.searchsorted(series.open_ms, entry)
        if obs is None or idx == len(series.open_ms) or series.open_ms[idx] != entry:
            rejected.append((event_id, "MISSING_DATA"))
            continue
        reference = D(str(series.open_px[idx]))
        if signal.direction * (reference - signal.structural_invalidation_price) <= 0:
            rejected.append((event_id, "STRUCTURAL_INVALIDATION"))
            continue
        event = {
            "event_id": event_id,
            "strategy_id": signal.strategy_id,
            "symbol": symbol,
            "direction": signal.direction,
            "decision_ms": decision,
            "actionable_ms": entry,
            "next_eligible_5m_open_ms": entry,
            "atr_pct_14": obs["atr_pct_14"],
        }
        trade = replay_candidate_event(
            event,
            series,
            scenario=sc,
            exit_spec=spec,
            risk_weight=weight,
            hourly=feed.hourly.get(symbol, ()),
            holdout_cutoff_ms=cfg.end_ms,
        )
        occupied[symbol] = trade.exit_time_ms
        trades.append(trade)
    return _result(feed, scenario, basis, trades, rejected, books)


def run_strategy(feed: ResearchFeed, book: StrategyBook, scenario="S1"):
    return _run(feed, (book,), scenario, RiskBasis.UNIT)


def run_portfolio(feed: ResearchFeed, primary: StrategyBook, complement=None, *, scenario="S1"):
    books = (primary,) if complement is None else (primary, complement)
    return _run(feed, books, scenario, RiskBasis.PORTFOLIO)


@exact
def run_comparator(feed: ResearchFeed, tapes, scenario="S1"):
    """C3 uses frozen B2 decisions and the native simulator's next-open admission."""
    cfg, sc = feed.config, SCENARIOS[scenario]
    tapes = tuple(tapes)
    if feed.pool != Pool.L1 or sorted(t.symbol for t in tapes) != sorted(cfg.symbols):
        raise ResearchError("Comparator requires matching L1 tapes")
    slip = D(str(sc.slip_side_bps))
    costs = CostModel(
        taker_fee=D(str(sc.fee_side_bps)) / 10000,
        entry_slippage_bps=slip,
        exit_slippage_bps=slip,
        target_liquidity="TAKER",
    )
    simulator = Simulator(
        SimulationConfig(cfg.start_ms, cfg.end_ms, costs, execution_mode=NEXT_BAR_OPEN),
        censor_window_entries=True,
    )
    trades = []
    for tape in tapes:
        for rows in (*tape.bars.values(), tape.funding, tape.oi):
            if any(r.available_ms >= HOLDOUT_CUTOFF_MS or r.symbol != tape.symbol for r in rows):
                raise ResearchError("Comparator tape reaches holdout or mixes symbols")
        series = feed.series[tape.symbol]
        execution = tape.execution_bars(cfg.start_ms + WIDTH, cfg.end_ms)
        n = series.close_ms.searchsorted(cfg.end_ms)
        if len(execution) != n or any(
            row.close_ms != series.close_ms[i]
            or float(row.open) != series.open_px[i]
            or float(row.high) != series.high_px[i]
            or float(row.low) != series.low_px[i]
            or float(row.close) != series.close_px[i]
            for i, row in enumerate(execution)
        ):
            raise ResearchError("B2 execution tape and feed disagree")
        settlements = [
            (r.event_ms, float(r.rate))
            for r in tape.funding
            if cfg.start_ms <= r.event_ms < cfg.end_ms
        ]
        if settlements != [
            (t, r)
            for t, r in zip(series.funding_time_ms, series.funding_rate, strict=True)
            if cfg.start_ms <= t < cfg.end_ms
        ]:
            raise ResearchError("B2 funding tape and feed disagree")
        native = simulator.run((tape,), lambda symbol=tape.symbol: BaselineB2(INSTRUMENTS[symbol]))
        for trade in native.trades:
            entry, plan = trade.intent.entry, trade.intent.exit
            opened = trade.opened
            if plan.max_hold_ms != 6 * HOUR or trade.exits[-1].reason == "WINDOW_END":
                raise ResearchError("Invalid B2 horizon")
            # Simulator reports aggregate collisions. Attribute each to its terminal
            # intrabar stop, distinguishing a next-open gap even at exact stop equality.
            gap = ambiguous = False
            if trade.exits[-1].reason == "HARD_STOP":
                i = series.open_ms.searchsorted(trade.closed_ms)
                bar = execution[i - 1]
                adverse = bar.low if entry.sign == 1 else bar.high
                gap = entry.sign * (adverse - plan.hard_stop) > 0
                extreme = bar.high if entry.sign == 1 else bar.low
                pending = plan.targets[len(trade.exits) - 1 :]
                ambiguous = bool(
                    not gap and pending and entry.sign * (extreme - pending[0].price) >= 0
                )
            distance = abs(opened.reference_price - plan.hard_stop)
            scale = 1 / (len(tapes) * distance * opened.quantity)
            fills = tuple(
                FillEvent(
                    f.time_ms,
                    float(f.quantity * scale * (1 if i == 0 else -1)),
                    float(f.reference_price),
                    float(f.price),
                    float(f.fee * scale),
                    f.reason,
                    f.reason != "TIME_EXIT" and not (f.reason == "HARD_STOP" and gap),
                )
                for i, f in enumerate((opened, *trade.exits))
            )
            trades.append(
                account_fills(
                    series=series,
                    scenario=sc,
                    event_id=entry.signal_id,
                    strategy_id="B2",
                    direction=entry.sign,
                    decision_ms=entry.decision_ms,
                    actionable_ms=opened.time_ms,
                    exit_id="B2",
                    stop=float(plan.hard_stop),
                    target=float(plan.targets[0].price) if plan.targets else 0.0,
                    stop_dist_pct=float(distance / opened.reference_price),
                    distance=float(distance),
                    fills=fills,
                    ambiguous=ambiguous,
                    bars_held=(trade.closed_ms - opened.time_ms) // WIDTH,
                )
            )
    trades.sort(key=lambda t: (t.entry_open_ms, t.symbol, t.event_id))
    return _result(feed, scenario, RiskBasis.PORTFOLIO, trades, [], ())
