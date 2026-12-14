"""Offline, single-instrument linear perpetual. Synthetic fixtures or certified DEV inputs.

Record quality is constant, SYNTHETIC, CERTIFIED_DEV or CERTIFIED_DEV_SCENARIO. The
adapter certifies source lineage, never liquidity or historical fill truth.
Source is a unique observation ID, provenance identifies its origin,
time_ms is the event or interval end, available_ms the
earliest decision, all UTC epoch ms. value carries a contemporaneous mark and
optionally an executable trade (price and available coins) and/or funding rate.
An interval trade represents a potential execution over [start_ms, time_ms],
booked at the end. Supply only fully ordered, non-overlapping observations.
Split at known settlements, cancellations and mark extremes. A recovered close
alone cannot evidence intrabar feasibility. Supply adverse mark points while
exposed, running separate plausible before/after tapes for uncertain extremes.
Missing marks fail closed. No interpolation, inferred liquidity or queue model.

Input sequence breaks known timestamp ties. Within a record check the mark,
then protection vs settlement in the specified order, then FIFO orders, then
decide at availability. Only an explicitly ambiguous protection/settlement
collision uses the run scenario. Use fresh policy memory for each path.
Orders activate at decision + activation_ms. Cancellation is effective from
decision + cancel_ms inclusive. Earlier fills survive. Terminal expires live
orders before ordinary matching and closes the remainder at its trade price.
Unlike WP1 there is no daily reporting grid or implied 5m mark lifetime.

All prices are USDT/coin, quantities signed coins (capacity and order progress
unsigned), rates fractions, risks and capital USDT. WP1 Decimal context, no
cash rounding. Reject off-grid raw trades/stops and off-lot size. Impact prices
may be off tick. Synthetic cross margin on marked NAV, flat rates, no tiers.
The attached common trade stop covers actual fills immediately. On trigger,
atomically expire siblings and work any residual at later prints. Maintenance
has priority at each mark and after each posting. The mark in a posting
is the economic event mark. The policy sees it only at Record.available_ms. Forced and terminal closes
assume full liquidity with explicit impact, independent of ordinary capacity.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Literal

from .._common import ZERO, ResearchError, decimal, exact, timestamp
from ..ml_research.empirical.contracts import HOLDOUT_CUTOFF_MS
from ..v2.economics import Mark, Posting

Scenario = Literal["PROTECTIVE_FIRST", "FUNDING_FIRST"]
Quality = Literal["SYNTHETIC", "CERTIFIED_DEV", "CERTIFIED_DEV_SCENARIO"]
ALLOWED_QUALITIES: frozenset[str] = frozenset(
    {"SYNTHETIC", "CERTIFIED_DEV", "CERTIFIED_DEV_SCENARIO"}
)


@dataclass(frozen=True)
class Observation:
    mark: Decimal
    trade: Decimal | None = None
    capacity: Decimal = ZERO
    rate: Decimal | None = None
    # Required for co-located trade and settlement. Known order overrides the run.
    sequence: Scenario | Literal["UNKNOWN"] | None = None
    # Bar-level adapter seam: intrabar adverse/collision probes may check stops
    # without matching discretionary orders, and may expose directional extremes.
    allow_discretionary: bool = True
    protective_low: Decimal | None = None
    protective_high: Decimal | None = None


@dataclass(frozen=True)
class Record:
    instrument: str
    source: str
    time_ms: int
    available_ms: int
    value: Observation
    provenance: str
    start_ms: int | None = None
    time_unit: str = "ms"
    quality: Quality = "SYNTHETIC"
    terminal: bool = False
    allow_decision: bool = True


@dataclass(frozen=True)
class Execution:
    """Synthetic taker adapter. Impact includes half-spread and slippage."""

    fee_rate: Decimal
    impact: Decimal
    forced_gap: Decimal

    def quote(self, reference: Decimal, side: int, forced: bool = False):
        friction = self.impact + (self.forced_gap if forced else ZERO)
        price = reference * (1 + side * friction)
        return price, price * self.fee_rate  # per coin


@dataclass(frozen=True)
class Terms:
    tick: Decimal
    lot: Decimal
    initial: Decimal
    maintenance: Decimal
    activation_ms: int
    cancel_ms: int


@dataclass(frozen=True)
class Intent:
    """Signed delta. Increases require a common stop, reductions omit it."""

    key: str
    delta: Decimal
    stop: Decimal | None = None


@dataclass(frozen=True)
class Cancel:
    key: str


@dataclass(frozen=True)
class Order:
    intent: Intent
    active_ms: int
    filled: Decimal = ZERO
    cancel_ms: int | None = None
    status: str = "LIVE"

    @property
    @exact
    def remaining(self):
        return abs(self.intent.delta) - self.filled

    @property
    def side(self):
        return 1 if self.intent.delta > 0 else -1


@dataclass(frozen=True)
class State:
    """Risk basis resets only on admission of a new flat, uncommitted episode.

    planned is the first accepted size at its decision quote to stop. filled
    accumulates confirmed entry distances at actual prices. open_risk releases
    these pro rata on reduction. Peak uses open plus revalued pending risk.
    Fees, gaps and financing are separate in postings, not stop distances.
    """

    cash: Decimal
    quantity: Decimal
    nav: Decimal
    orders: tuple[Order, ...]
    stop: Decimal | None
    triggered: bool
    margin: Decimal
    reserved: Decimal
    reserved_risk: Decimal
    planned: Decimal
    filled: Decimal
    open_risk: Decimal
    peak: Decimal

    @property
    def protected(self):
        return abs(self.quantity) if self.stop is not None else ZERO

    @property
    def insolvent(self):
        return self.nav <= 0

    @exact
    def target(self, key: str, coins: Decimal, stop: Decimal | None = None):
        """Net a signed coin target against both holdings and live commitments."""
        delta = decimal(coins) - self.quantity - sum(o.side * o.remaining for o in self.orders)
        return Intent(key, delta, stop) if delta else None


@dataclass(frozen=True)
class Step:
    record: Record
    postings: tuple[Posting, ...]
    finished: tuple[Order, ...]
    state: State


Policy = Callable[[Record, State], Iterable[Intent | Cancel]]


def _number(x):
    if not isinstance(x, Decimal):
        raise ResearchError("Expected Decimal")
    return decimal(x)


def _grid(x, step):
    if _number(x) <= 0 or x % step:
        raise ResearchError("Invalid price tick or quantity lot")


class _Account:
    def __init__(self, cash, terms, execution):
        self.cash, self.terms, self.execution = cash, terms, execution
        self.quantity = self.planned = self.filled = self.open_risk = self.peak = ZERO
        self.orders: dict[str, Order] = {}
        self.keys = set()
        self.stop = None
        self.triggered = False

    @property
    def nav(self):
        return self.cash + self.quantity * self.mark.price

    def commitment(self, side):
        """Per pending coin, reserve marked IM plus impact and fee at current mark."""
        mark = self.mark.price
        price, fee = self.execution.quote(mark, side)
        return price, mark * self.terms.initial + abs(price - mark) + fee

    def snapshot(self):
        margin = abs(self.quantity) * self.mark.price * self.terms.initial
        capital = risk = ZERO
        for order in self.orders.values():
            stop = order.intent.stop
            if stop is not None:
                price, required = self.commitment(order.side)
                capital += order.remaining * required
                risk += order.remaining * abs(price - stop)
        self.peak = max(self.peak, self.open_risk + risk)
        return State(
            self.cash,
            self.quantity,
            self.nav,
            tuple(self.orders.values()),
            self.stop,
            self.triggered,
            margin,
            capital,
            risk,
            self.planned,
            self.filled,
            self.open_risk,
            self.peak,
        )

    def finish(self, key, status):
        self.finished.append(replace(self.orders.pop(key), status=status))

    def cancellations(self, through, executable_start=None):
        for key, order in tuple(self.orders.items()):
            if order.cancel_ms is not None and order.cancel_ms <= through:
                if (
                    executable_start is not None
                    and order.active_ms <= executable_start < order.cancel_ms
                ):
                    raise ResearchError("Split executable interval at effective cancellation")
                self.finish(key, "CANCELLED")

    def expire(self, status):
        for key in tuple(self.orders):
            self.finish(key, status)

    def submit(self, action, now):
        key = action.key
        if isinstance(action, Cancel):
            current = self.orders.get(key)
            if not current or current.cancel_ms is not None:
                raise ResearchError("Unknown or repeated cancel")
            self.orders[key] = replace(current, cancel_ms=now + self.terms.cancel_ms)
            if not self.terms.cancel_ms:
                self.finish(key, "CANCELLED")
            return

        if not isinstance(key, str) or not key.strip() or key in self.keys:
            raise ResearchError("Invalid or duplicate order")
        self.keys.add(key)
        _grid(abs(_number(action.delta)), self.terms.lot)
        order = Order(action, now + self.terms.activation_ms)
        state = self.snapshot()
        stop = action.stop
        if stop is None:
            pending = sum(o.remaining for o in state.orders if o.intent.stop is None)
            if self.quantity * order.side >= 0 or pending + order.remaining > abs(self.quantity):
                raise ResearchError("Reduction would cross flat")
        else:
            _grid(stop, self.terms.tick)
            if self.quantity * order.side < 0 or (self.stop is not None and self.stop != stop):
                raise ResearchError("Split reversals at flat and use a common stop")
            if any(o.intent.stop is not None and o.side != order.side for o in state.orders):
                raise ResearchError("Conflicting pending direction")
            if (self.mark.price - stop) * order.side <= 0:
                raise ResearchError("Invalid stop side")
            price, required = self.commitment(order.side)
            if state.margin + state.reserved + order.remaining * required > self.nav:
                self.finished.append(replace(order, status="REJECTED"))
                return
            if not self.quantity and not self.orders:
                self.planned = order.remaining * abs(price - stop)
                self.filled = self.open_risk = self.peak = ZERO
            self.stop = stop
        self.orders[key] = order
        self.snapshot()

    def post(self, phase, source, **details):
        self.postings.append(
            Posting(
                self.mark.time_ms,
                phase,
                self.quantity,
                self.cash,
                self.nav,
                source,
                self.mark,
                **details,
            )
        )

    def fill(self, phase, source, delta, reference):
        side = 1 if delta > 0 else -1
        price, fee = self.execution.quote(reference, side, phase == "FORCED")
        fee *= abs(delta)
        if phase == "OPEN":
            risk = abs(delta) * abs(price - self.stop)
            self.filled += risk
            self.open_risk += risk
        else:
            self.open_risk = self.open_risk * abs(self.quantity + delta) / abs(self.quantity)
        self.cash -= delta * price + fee
        self.quantity += delta
        # Distinguish repeated fills of one order, including same-ms prints.
        fill_id = f"{self.mark.source}:{phase}:{source}"
        self.post(phase, fill_id, reference=reference, delta=delta, price=price, fee=fee)
        if not self.quantity:
            self.triggered = False
        self.snapshot()

    def maintain(self):
        if (
            self.quantity
            and self.nav <= abs(self.quantity) * self.mark.price * self.terms.maintenance
        ):
            self.expire("FORCED")
            self.fill("FORCED", self.mark.source, -self.quantity, self.mark.price)
        if self.nav <= 0:
            self.expire("INSOLVENT")

    def settle(self, rate):
        funding = -self.quantity * self.mark.price * rate
        self.cash += funding
        self.post(
            "FUNDING", self.mark.source, reference=self.mark.price, funding=funding, rate=rate
        )
        self.maintain()

    def protect(self, value):
        if not self.quantity:
            return
        price = (
            value.protective_low
            if self.quantity > 0 and value.protective_low is not None
            else value.protective_high
            if self.quantity < 0 and value.protective_high is not None
            else value.trade
        )
        if price is not None and (self.triggered or (price - self.stop) * self.quantity <= 0):
            self.triggered = True
            self.expire("STOP")
            size = min(abs(self.quantity), value.capacity)
            if size:
                delta = -size if self.quantity > 0 else size
                self.fill("PROTECTIVE", self.mark.source, delta, price)
                self.maintain()

    def match(self, start, value):
        capacity = value.capacity
        for key, order in tuple(self.orders.items()):
            if not capacity or not self.orders:
                break
            if order.active_ms > start:
                continue
            size = min(capacity, order.remaining)
            delta = size * order.side
            stop = order.intent.stop
            if stop is not None:
                state = self.snapshot()
                price, fee = self.execution.quote(value.trade, order.side)
                estimate, cost = self.execution.quote(self.mark.price, order.side)
                # Replace this slice of the reservation by the actual loss to mark.
                extra = (price - estimate) * order.side + fee - cost
                if (value.trade - stop) * order.side <= 0 or (
                    state.margin + state.reserved + size * extra > self.nav
                ):
                    self.finish(key, "REJECTED")
                    continue
            capacity -= size
            self.orders[key] = replace(order, filled=order.filled + size)
            if size == order.remaining:
                self.finish(key, "FILLED")
            self.fill("OPEN" if stop is not None else "EXIT", key, delta, value.trade)
            self.maintain()

    def advance(self, row, policy, scenario):
        self.finished, self.postings = [], []
        start = row.time_ms if row.start_ms is None else row.start_ms
        value = row.value
        self.cancellations(
            row.time_ms, start if (value.capacity and value.allow_discretionary) else None
        )
        self.mark = Mark(row.time_ms, row.time_ms, value.mark, row.source)
        self.post("MARK", row.source, reference=value.mark)
        self.snapshot()
        self.maintain()
        sequence = scenario if value.sequence == "UNKNOWN" else value.sequence
        if self.nav > 0 and sequence == "PROTECTIVE_FIRST":
            self.protect(value)
        if self.nav > 0 and value.rate is not None:
            self.settle(value.rate)
        if self.nav > 0 and sequence != "PROTECTIVE_FIRST":
            self.protect(value)
        if row.terminal:
            self.expire("EXPIRED")
            if self.quantity:
                self.fill("TERMINAL", row.source, -self.quantity, value.trade)
        elif self.nav > 0:
            if value.allow_discretionary:
                self.match(start, value)
            self.cancellations(row.available_ms)
        if not self.quantity and not self.orders:
            self.stop = None
        if row.allow_decision and not row.terminal and self.nav > 0 and not self.triggered:
            for action in policy(row, self.snapshot()):
                self.submit(action, row.available_ms)
                if not self.quantity and not self.orders:
                    self.stop = None
        return Step(row, tuple(self.postings), tuple(self.finished), self.snapshot())


@exact
def replay(
    records: Iterable[Record],
    policy: Policy,
    *,
    cash: Decimal,
    terms: Terms,
    execution: Execution,
    funding_times: Iterable[int],
    scenario: Scenario,
    on_step: Callable[[Step], None] | None = None,
) -> tuple[Step, ...]:
    """Replay once, through explicit terminal resolution or first insolvency.

    With on_step, stream every committed step and retain only the endpoints.
    Independently declare all settlement times, including flat coupons. Source
    IDs must be unique. Actions become eligible only on subsequent records.
    """
    scenarios = ("PROTECTIVE_FIRST", "FUNDING_FIRST")
    if scenario not in scenarios:
        raise ResearchError("Unknown scenario")
    timestamp(terms.activation_ms)
    timestamp(terms.cancel_ms)
    if (
        min(_number(cash), _number(terms.tick), _number(terms.lot)) <= 0
        or not 0 < _number(terms.maintenance) <= _number(terms.initial) <= 1
        or min(
            _number(execution.fee_rate), _number(execution.impact), _number(execution.forced_gap)
        )
        < 0
        or execution.impact + execution.forced_gap >= 1
    ):
        raise ResearchError("Invalid capital, margin or execution terms")
    account = _Account(cash, terms, execution)
    schedule = iter(funding_times)
    exhausted = object()
    due = next(schedule, exhausted)
    seen = set()
    steps = []
    last = -1
    for row in records:
        if steps and (steps[-1].record.terminal or row.instrument != steps[0].record.instrument):
            raise ResearchError("Past terminal or mixed instrument")
        if (
            type(row.terminal) is not bool
            or type(row.allow_decision) is not bool
            or row.time_unit != "ms"
            or row.quality not in ALLOWED_QUALITIES
            or (steps and row.quality != steps[0].record.quality)
            or not all(
                isinstance(s, str) and s.strip()
                for s in (row.instrument, row.source, row.provenance)
            )
            or row.source in seen
        ):
            raise ResearchError("Invalid or duplicate fixture record")
        seen.add(row.source)
        now = timestamp(row.time_ms)
        start = now if row.start_ms is None else timestamp(row.start_ms)
        if not last <= start <= now <= timestamp(row.available_ms) < HOLDOUT_CUTOFF_MS:
            raise ResearchError("Overlapping, unavailable or out-of-window observation")
        last = row.available_ms
        value = row.value
        if type(value.allow_discretionary) is not bool:
            raise ResearchError("Invalid or duplicate fixture record")
        if value.mark is None or _number(value.mark) <= 0:
            raise ResearchError("Unsupported missing or invalid mark")
        if value.trade is not None:
            _grid(value.trade, terms.tick)
        if value.protective_low is not None:
            _grid(value.protective_low, terms.tick)
        if value.protective_high is not None:
            _grid(value.protective_high, terms.tick)
        if (
            value.protective_low is not None
            and value.protective_high is not None
            and value.protective_low > value.protective_high
        ):
            raise ResearchError("Invalid protective price range")
        if _number(value.capacity):
            _grid(value.capacity, terms.lot)
        has_protective = (
            value.trade is not None
            or value.protective_low is not None
            or value.protective_high is not None
        )
        if (row.terminal or (value.capacity and value.allow_discretionary)) and value.trade is None:
            raise ResearchError("Missing executable price")
        if value.capacity and not value.allow_discretionary and not has_protective:
            raise ResearchError("Missing executable price")
        collision = has_protective and value.rate is not None
        if (collision and value.sequence not in (*scenarios, "UNKNOWN")) or (
            not collision and value.sequence is not None
        ):
            raise ResearchError("Specify protection versus settlement timing")
        if due is not exhausted and timestamp(due) < now:
            raise ResearchError("Missing scheduled settlement")
        if value.rate is not None:
            _number(value.rate)
            if now != due:
                raise ResearchError("Duplicate or unscheduled settlement")
            due = next(schedule, exhausted)
            if due is not exhausted and timestamp(due) <= now:
                raise ResearchError("Disordered settlement schedule")
        step = account.advance(row, policy, scenario)
        if on_step is not None:
            on_step(step)
            if len(steps) == 2:
                steps.pop()
        steps.append(step)
        if step.state.insolvent:
            return tuple(steps)
    if not steps or not steps[-1].record.terminal or due is not exhausted:
        raise ResearchError("Missing terminal or scheduled settlement")
    return tuple(steps)
