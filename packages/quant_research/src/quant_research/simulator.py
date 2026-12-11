"""Chronological, offline OHLC replay. Every fill is recognized on available evidence."""

from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

from ._common import (
    FRAMES,
    ZERO,
    ResearchError,
    decimal,
    digest,
    exact,
    timestamp,
)
from .causal import atr_series, pivots, round_grid
from .costs import BPS, CostModel, Fill, FundingCashflow, fill, funding_cashflow
from .funding import Cadence
from .interfaces import Decision, TradeIntent

CONSERVATIVE_STOP_FIRST = "CONSERVATIVE_STOP_FIRST"
WIDTH = FRAMES["5m"]
CLOSED_5M_REFERENCE = "CLOSED_5M_REFERENCE"
NEXT_BAR_OPEN = "NEXT_BAR_OPEN"
FIXED_QUANTITY = "FIXED_QUANTITY"
FIXED_INITIAL_RISK = "FIXED_INITIAL_RISK"
FIXED_NOTIONAL = "FIXED_NOTIONAL"
SIMULATION_SCHEMA = "QUANT_RESEARCH_SIMULATION_V1"


class SimulationDataGap(ResearchError):
    """A live simulated exposure cannot be valued through a missing observation."""


@dataclass(frozen=True, slots=True)
class SimulationConfig:
    start_ms: int
    end_ms: int
    costs: CostModel = field(default_factory=CostModel)
    quantity: Decimal = Decimal("0.10")
    initial_equity_usdt: Decimal = Decimal(10000)
    intrabar_policy: str = CONSERVATIVE_STOP_FIRST
    execution_mode: str = CLOSED_5M_REFERENCE
    entry_delay_bars: int = 0
    sizing_mode: str = FIXED_QUANTITY
    target_risk_usdt: Decimal = Decimal(100)
    target_notional_usdt: Decimal = Decimal(1000)
    funding_multiplier: Decimal = Decimal(1)

    def __post_init__(self):
        timestamp(self.start_ms)
        timestamp(self.end_ms)
        if not self.start_ms < self.end_ms or self.intrabar_policy != CONSERVATIVE_STOP_FIRST:
            raise ResearchError("Invalid simulation interval or intrabar ordering")
        if self.execution_mode not in {CLOSED_5M_REFERENCE, NEXT_BAR_OPEN}:
            raise ResearchError("Unknown execution mode")
        if type(self.entry_delay_bars) is not int or self.entry_delay_bars not in {0, 1, 2}:
            raise ResearchError("Entry delay must be zero, one or two 5m bars")
        if self.sizing_mode not in {FIXED_QUANTITY, FIXED_INITIAL_RISK, FIXED_NOTIONAL}:
            raise ResearchError("Unknown sizing mode")
        for name in ("quantity", "initial_equity_usdt", "target_risk_usdt", "target_notional_usdt"):
            value = decimal(getattr(self, name))
            if value <= 0:
                raise ResearchError("Quantity, equity and sizing targets must be positive")
            object.__setattr__(self, name, value)
        multiplier = decimal(self.funding_multiplier)
        if multiplier < 0:
            raise ResearchError("Funding multiplier must be nonnegative")
        object.__setattr__(self, "funding_multiplier", multiplier)
        if not isinstance(self.costs, CostModel):
            raise ResearchError("Expected a CostModel")


@dataclass(frozen=True, slots=True)
class Trade:
    intent: TradeIntent
    opened: Fill
    exits: tuple[Fill, ...]
    funding: tuple[FundingCashflow, ...]
    initial_risk: Decimal
    gross_pnl: Decimal
    fees: Decimal
    slippage: Decimal
    funding_pnl: Decimal
    net_pnl: Decimal
    net_r: Decimal

    @property
    def closed_ms(self):
        return self.exits[-1].time_ms


@dataclass(frozen=True, slots=True)
class ExecutionCoverage:
    symbol: str
    expected_bars: int
    observed_bars: int
    missing_bars: int
    first_available_ms: int | None
    last_available_ms: int | None


@dataclass(frozen=True, slots=True)
class SimulationResult:
    config: SimulationConfig
    spec_hash: str
    symbols: tuple[str, ...]
    decisions: tuple[Decision, ...]
    trades: tuple[Trade, ...]
    ambiguous_intrabar_count: int
    data_gap_count: int
    canceled_entry_count: int
    suppressed_entry_count: int
    execution_coverage: tuple[ExecutionCoverage, ...]
    schema_version: str = SIMULATION_SCHEMA
    occupancy_suppression_count: int = 0
    censored_entry_count: int = 0

    @property
    def ledger_hash(self):
        return digest(self.trades)

    @property
    def metadata(self):
        return {
            "historical_l2_bookticker_available": False,
            "execution_price_model": self.config.execution_mode + "_PLUS_ADVERSE_SLIPPAGE",
            "order_book_inputs": "SYNTHETIC_PROXY",
            "drawdown_basis": "REALIZED_CASHFLOW",
            "funding_gap_basis": "ARCHIVE_DECLARED_OR_OBSERVED_CADENCE",
            "intrabar_policy": self.config.intrabar_policy,
            "intrabar_fill_timestamp": "COMPLETED_BAR_BOUNDARY",
            "funding_mark_proxy_events": sum(
                row.mark_basis != "ARCHIVED_MARK" for trade in self.trades for row in trade.funding
            ),
            "actual_trade_or_account_execution": False,
        }


@dataclass
class _Position:
    intent: TradeIntent
    opened: Fill
    remaining: Decimal
    target_index: int = 0
    target_fraction_booked: Decimal = ZERO
    exits: list[Fill] = field(default_factory=list)
    funding: list[FundingCashflow] = field(default_factory=list)
    trailing_stop: Decimal | None = None
    watermark: Decimal | None = None
    stop_reason: str = "HARD_STOP"

    @property
    def active_stop(self):
        return self.intent.exit.hard_stop if self.trailing_stop is None else self.trailing_stop

    def update_trailing(self, bar, tape, warmup_bars):
        rule = self.intent.exit.trailing
        if rule is None:
            return
        sign = self.intent.entry.sign
        favorable = bar.high if sign > 0 else -bar.low
        self.watermark = favorable if self.watermark is None else max(self.watermark, favorable)
        if not any(row.reason == rule.activate_after_target for row in self.exits):
            return
        if rule.breakeven_on_activate:
            self.tighten(self.opened.price, rule, "BREAKEVEN_STOP")
        if bar.close_ms % FRAMES[rule.trail_frame]:
            return
        rows = tape.bars.get(rule.trail_frame, ())
        end = bisect_right(rows, bar.close_ms, key=lambda row: row.available_ms)
        lookback = max(warmup_bars.get(rule.trail_frame, 32), rule.atr_period + 1)
        closed = rows[max(0, end - lookback) : end]
        width = FRAMES[rule.trail_frame]
        if len(closed) <= rule.atr_period or any(
            row.close_ms != bar.close_ms - i * width for i, row in enumerate(reversed(closed))
        ):
            raise SimulationDataGap(
                f"Missing closed {rule.trail_frame} trailing history at {bar.close_ms}"
            )
        offset = atr_series(closed, rule.atr_period)[-1]
        self.tighten(sign * (self.watermark - rule.atr_multiplier * offset), rule, "TRAILING_STOP")
        if rule.include_confirmed_pivot:
            confirmed = pivots(closed, highs=sign < 0)
            if confirmed:
                self.tighten(
                    confirmed[-1][0] - sign * rule.pivot_buffer_atr * offset, rule, "TRAILING_STOP"
                )

    def tighten(self, level, rule, reason):
        sign = self.intent.entry.sign
        rounded = round_grid(level, rule.tick, up=sign < 0)
        if sign * rounded > sign * self.active_stop:
            self.trailing_stop, self.stop_reason = rounded, reason

    def close(self, costs, time_ms, reference, quantity, reason, *, target=False):
        row = fill(
            costs,
            time_ms=time_ms,
            sign=self.intent.entry.sign,
            quantity=quantity,
            reference_price=reference,
            reason=reason,
            target=target,
        )
        self.remaining -= quantity
        self.exits.append(row)

    def trade(self):
        entry = self.intent.entry
        risk = self.opened.quantity * self.intent.exit.risk_per_base
        gross = sum(
            (
                entry.sign * (row.reference_price - self.opened.reference_price) * row.quantity
                for row in self.exits
            ),
            ZERO,
        )
        commission = self.opened.fee + sum((row.fee for row in self.exits), ZERO)
        slip = self.opened.slippage + sum((row.slippage for row in self.exits), ZERO)
        funding = sum((row.cashflow for row in self.funding), ZERO)
        net = gross - commission - slip + funding
        return Trade(
            self.intent,
            self.opened,
            tuple(self.exits),
            tuple(self.funding),
            risk,
            gross,
            commission,
            slip,
            funding,
            net,
            net / risk,
        )


def _evaluate_exit(position, bar, costs):
    plan, sign = position.intent.exit, position.intent.entry.sign
    adverse = bar.low if sign == 1 else bar.high
    favorable = bar.high if sign == 1 else bar.low
    targets = plan.targets[position.target_index :]
    stop_hit = sign * adverse <= sign * position.active_stop
    overlap = bool(stop_hit and targets and sign * favorable >= sign * targets[0].price)
    if stop_hit:
        price = (
            min(bar.open, position.active_stop)
            if sign == 1
            else max(bar.open, position.active_stop)
        )
        position.close(costs, bar.close_ms, price, position.remaining, position.stop_reason)
    else:
        for target in targets:
            if sign * favorable < sign * target.price:
                break
            position.target_fraction_booked += target.fraction
            quantity = (
                position.remaining
                if position.target_fraction_booked == 1
                else min(position.opened.quantity * target.fraction, position.remaining)
            )
            position.close(
                costs,
                bar.close_ms,
                target.price,
                quantity,
                target.label,
                target=True,
            )
            position.target_index += 1
            if not position.remaining:
                break
    return overlap


class _FundingClock:
    def __init__(self, records, start_ms, terminal_ms, multiplier):
        self.multiplier = multiplier
        events = []
        cadence = Cadence()
        for row in records:
            if row.available_ms > terminal_ms:
                break
            previous = cadence.previous_ms
            missing = cadence.observe(row.event_ms, row.interval_hours)
            if missing:
                for step in range(1, missing + 1):
                    when = previous + step * cadence.interval_ms
                    if start_ms <= when <= terminal_ms:
                        events.append((when, None))
            if start_ms <= row.event_ms <= terminal_ms:
                events.append((row.event_ms, row))
        if cadence.interval_ms:
            # Allow sub-minute timestamp jitter when an event has not yet been seen.
            # At a terminal valuation boundary it is still unaccounted exposure.
            when = cadence.previous_ms + cadence.interval_ms
            if start_ms <= when <= terminal_ms:
                events.append((when, None))
        self.events = iter(events)
        self.next = next(self.events, None)

    def advance(self, time_ms, position, last_close, *, include_boundary):
        while self.next is not None:
            when, event = self.next
            if when > time_ms or (when == time_ms and not include_boundary):
                return
            if position is not None and position.opened.time_ms < when:
                if event is None:
                    raise SimulationDataGap(
                        f"Missing observed-cadence funding settlement for {position.intent.entry.symbol} at {when}"
                    )
                posted = funding_cashflow(
                    event,
                    sign=position.intent.entry.sign,
                    quantity=position.remaining,
                    last_closed_price=last_close,
                    multiplier=self.multiplier,
                )
                position.funding.append(posted)
            self.next = next(self.events, None)


@dataclass(frozen=True, slots=True)
class PreparedSignals:
    start_ms: int
    end_ms: int
    symbols: tuple[str, ...]
    spec_hash: str
    decisions: tuple[Decision, ...]
    warmup_bars: dict[str, int] = field(default_factory=dict)


@dataclass
class _Run:
    trades: list[Trade] = field(default_factory=list)
    ambiguous: int = 0
    gaps: int = 0
    canceled: int = 0
    suppressed: int = 0
    occupied: int = 0
    censored: int = 0
    coverage: list[ExecutionCoverage] = field(default_factory=list)


class Simulator:
    def __init__(self, config: SimulationConfig, *, censor_window_entries=False):
        self.config = config
        self.censor_window_entries = censor_window_entries

    def prepare(self, tapes, strategy_factory):
        return self.prepare_many(tapes, (strategy_factory,))[0]

    def prepare_many(self, tapes, strategy_factories):
        """Build independent strategy states while sharing causal snapshots."""
        tapes = self._ordered_tapes(tapes)
        strategy_factories = tuple(strategy_factories)
        strategies = [factory() for factory in strategy_factories]
        specs = tuple(strategy.spec.spec_hash for strategy in strategies)
        histories = tuple(dict(strategy.spec.warmup_bars) for strategy in strategies)
        decisions = [[] for _ in strategies]
        for tape in tapes:
            groups = defaultdict(list)
            for index, factory in enumerate(strategy_factories):
                strategy = factory()
                if strategy.spec.spec_hash != specs[index]:
                    raise ResearchError("All symbols must run the same versioned strategy spec")
                groups[tuple(sorted(histories[index].items()))].append(
                    (index, strategy, getattr(strategy, "accepts_decision_time", None))
                )
            previous = None
            for bar in tape.execution_bars(self.config.start_ms, self.config.end_ms):
                now = bar.close_ms
                gap = previous is not None and bar.open_ms != previous
                previous = now
                for requirements, group in groups.items():
                    market = None
                    for index, strategy, accepts in group:
                        if gap:
                            strategy.reset(tape.symbol)
                            decisions[index].append(
                                Decision(
                                    tape.symbol, now, "DATA_GAP", ("MISSING_5M_EXECUTION_BAR",)
                                )
                            )
                        if accepts is not None and not accepts(now):
                            continue
                        if market is None:
                            market = tape.slice(now, warmup_bars=dict(requirements))
                        for decision in strategy.evaluate(market):
                            self._verify_decision(decision, tape.symbol, now)
                            decisions[index].append(decision)
        symbols = tuple(tape.symbol for tape in tapes)
        return tuple(
            PreparedSignals(
                self.config.start_ms,
                self.config.end_ms,
                symbols,
                spec,
                tuple(sorted(rows, key=lambda row: (row.decision_ms, row.symbol))),
                history,
            )
            for spec, rows, history in zip(specs, decisions, histories, strict=True)
        )

    @staticmethod
    def _ordered_tapes(tapes):
        tapes = tuple(sorted(tapes, key=lambda tape: tape.symbol))
        if not tapes or len({tape.symbol for tape in tapes}) != len(tapes):
            raise ResearchError("Expected nonempty unique symbol tapes")
        return tapes

    @exact
    def run(self, tapes, strategy_factory=None, *, prepared=None) -> SimulationResult:
        tapes = self._ordered_tapes(tapes)
        prepared = prepared if prepared is not None else self.prepare(tapes, strategy_factory)
        symbols = tuple(tape.symbol for tape in tapes)
        if (prepared.start_ms, prepared.end_ms, prepared.symbols) != (
            self.config.start_ms,
            self.config.end_ms,
            symbols,
        ):
            raise ResearchError("Prepared signals do not match this replay's window and symbols")
        run = _Run()
        for tape in tapes:
            intents = {}
            for decision in prepared.decisions:
                if decision.symbol == tape.symbol and decision.intent is not None:
                    intents.setdefault(decision.decision_ms, []).append(decision.intent)
            self._symbol(tape, intents, run, prepared.warmup_bars)
        trades = tuple(
            sorted(
                run.trades,
                key=lambda row: (row.closed_ms, row.intent.entry.symbol, row.opened.time_ms),
            )
        )
        return SimulationResult(
            self.config,
            prepared.spec_hash,
            symbols,
            prepared.decisions,
            trades,
            run.ambiguous,
            run.gaps,
            run.canceled,
            run.suppressed,
            tuple(run.coverage),
            occupancy_suppression_count=run.occupied,
            censored_entry_count=run.censored,
        )

    def _symbol(self, tape, intents, run, warmup_bars):
        config, costs = self.config, self.config.costs
        terminal = (config.end_ms - 1) // WIDTH * WIDTH
        funding = _FundingClock(tape.funding, config.start_ms, terminal, config.funding_multiplier)
        position = pending = previous = last_close = None
        open_entry = config.execution_mode == NEXT_BAR_OPEN
        bars = tape.execution_bars(config.start_ms, config.end_ms)
        first_expected = max(WIDTH, (config.start_ms + WIDTH - 1) // WIDTH * WIDTH)
        expected = max(0, (terminal - first_expected) // WIDTH + 1)
        run.coverage.append(
            ExecutionCoverage(
                tape.symbol,
                expected,
                len(bars),
                expected - len(bars),
                bars[0].close_ms if bars else None,
                bars[-1].close_ms if bars else None,
            )
        )
        for bar in bars:
            now = bar.close_ms
            if previous is not None and bar.open_ms != previous:
                if position is not None:
                    raise SimulationDataGap(
                        f"Missing 5m execution bar for {tape.symbol} after {previous}"
                    )
                run.gaps += 1
                run.canceled += int(pending is not None)
                pending = None
            if open_entry and pending is not None and bar.open_ms >= self._entry_boundary(pending):
                if now != terminal:
                    position = self._book_entry(pending, bar, at_open=True, run=run)
                else:
                    run.canceled += 1
                pending = None
            if open_entry and position is not None and position.opened.time_ms < bar.open_ms:
                sign = position.intent.entry.sign
                if sign * (bar.open - position.active_stop) <= 0:
                    position.close(
                        costs, bar.open_ms, bar.open, position.remaining, position.stop_reason
                    )
                    run.trades.append(position.trade())
                    position = None
            funding.advance(now, position, last_close, include_boundary=False)
            previous, last_close = now, bar.close
            if position is not None:
                run.ambiguous += int(_evaluate_exit(position, bar, costs))
                if position.remaining == 0:
                    run.trades.append(position.trade())
                    position = None
                else:
                    position.update_trailing(bar, tape, warmup_bars)
            funding.advance(now, position, last_close, include_boundary=True)
            if position is not None and (
                now >= position.opened.time_ms + position.intent.exit.max_hold_ms or now == terminal
            ):
                reason = (
                    "TIME_EXIT"
                    if now >= position.opened.time_ms + position.intent.exit.max_hold_ms
                    else "WINDOW_END"
                )
                position.close(costs, now, bar.close, position.remaining, reason)
                run.trades.append(position.trade())
                position = None
            if pending is not None:
                if self._invalidated(pending, bar) or now >= pending.entry.expires_ms:
                    run.canceled += 1
                    pending = None
                elif not open_entry and bar.open_ms >= self._entry_boundary(pending):
                    if now != terminal:
                        position = self._book_entry(pending, bar, at_open=False, run=run)
                    else:
                        run.canceled += 1
                    pending = None
            for intent in intents.get(now, ()):
                if position is None and pending is None and now < terminal:
                    pending = intent
                else:
                    run.suppressed += 1
                    run.occupied += int(position is not None or pending is not None)
        if position is not None:
            raise SimulationDataGap(
                f"Missing terminal execution bar for {tape.symbol} at {terminal}"
            )
        run.canceled += int(pending is not None)

    @staticmethod
    def _verify_decision(decision, symbol, now):
        if (decision.symbol, decision.decision_ms) != (symbol, now):
            raise ResearchError("A strategy may only emit a decision at the simulation clock")
        if decision.intent and (
            decision.intent.entry.symbol,
            decision.intent.entry.decision_ms,
        ) != (symbol, now):
            raise ResearchError("A strategy emitted an invalid entry coordinate")

    def _entry_boundary(self, intent):
        return intent.entry.decision_ms + self.config.entry_delay_bars * WIDTH

    @staticmethod
    def _invalidated(intent, bar):
        sign = intent.entry.sign
        adverse, favorable = (bar.low, bar.high) if sign == 1 else (bar.high, bar.low)
        invalidation = intent.entry_invalidation_price or intent.exit.hard_stop
        return sign * adverse <= max(sign * invalidation, sign * intent.exit.hard_stop) or bool(
            intent.exit.targets and sign * favorable >= sign * intent.exit.targets[0].price
        )

    def _book_entry(self, intent, bar, *, at_open, run):
        fill_ms = bar.open_ms if at_open else bar.close_ms
        if self.censor_window_entries and fill_ms + intent.exit.max_hold_ms >= self.config.end_ms:
            run.censored += 1
            return None
        position = self._enter(intent, bar, at_open=at_open)
        run.canceled += int(position is None)
        return position

    def _enter(self, intent, bar, *, at_open):
        config = self.config
        entry, plan = intent.entry, intent.exit
        time_ms = bar.open_ms if at_open else bar.close_ms
        if time_ms >= entry.expires_ms:
            return None
        reference = bar.open if at_open else bar.close
        price = reference * (1 + entry.sign * config.costs.entry_slippage_bps / BPS)
        invalidation = intent.entry_invalidation_price or plan.hard_stop
        if (
            not entry.entry_low <= price <= entry.entry_high
            or entry.sign * price <= entry.sign * plan.hard_stop
            or at_open
            and entry.sign * reference
            <= max(entry.sign * plan.hard_stop, entry.sign * invalidation)
            or plan.targets
            and entry.sign * (plan.targets[0].price - price) <= 0
        ):
            return None
        quantity = config.quantity
        if config.sizing_mode == FIXED_INITIAL_RISK:
            quantity = config.target_risk_usdt / plan.risk_per_base
        elif config.sizing_mode == FIXED_NOTIONAL:
            quantity = config.target_notional_usdt / price
        booked = fill(
            config.costs,
            time_ms=time_ms,
            sign=entry.sign,
            quantity=quantity,
            reference_price=reference,
            reason="ENTRY",
            entry=True,
        )
        return _Position(intent, booked, quantity)
