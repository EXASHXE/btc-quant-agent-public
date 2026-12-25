"""Single-symbol synthetic accounting. Callers supply executions, never orders or bars."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Literal

from .._common import DAY, ZERO, D, ResearchError, decimal, exact, timestamp
from ..ml_research.empirical.contracts import EXEC_FRAME_MS, HOLDOUT_CUTOFF_MS

if TYPE_CHECKING:
    from ..ml_research.empirical.replay import FillEvent


@dataclass(frozen=True, slots=True)
class Mark:
    """A closed 5m mark delivered at time_ms (availability)."""

    time_ms: int
    close_ms: int
    price: Decimal
    source: str


@dataclass(frozen=True, slots=True)
class Settlement:
    time_ms: int
    rate: Decimal
    source: str


@dataclass(frozen=True, slots=True)
class Fill:
    """Actual signed coins and USDT. Source uniquely identifies the execution."""

    time_ms: int
    phase: Literal["PROTECTIVE", "EXIT", "OPEN"]
    delta: Decimal
    reference: Decimal
    price: Decimal
    fee: Decimal
    source: str


@dataclass(frozen=True, slots=True)
class Posting:
    time_ms: int
    phase: str
    quantity: Decimal
    cash: Decimal
    nav: Decimal
    source: str
    mark: Mark | None
    reference: Decimal | None
    delta: Decimal = ZERO
    price: Decimal | None = None
    fee: Decimal = ZERO
    funding: Decimal = ZERO
    rate: Decimal | None = None


@exact
def episode_fill(
    event: FillEvent, *, side: int, usdt_per_r: Decimal, lot_step: Decimal, source: str
) -> Fill:
    """Undo the same risk normalization on quantity and fee using a fixed, upfront scale."""
    scale, step = decimal(usdt_per_r), decimal(lot_step)
    if type(side) is not int or side not in (-1, 1) or scale <= 0 or step <= 0:
        raise ResearchError("Invalid episode side, risk scale or lot")
    units = decimal(D(str(event.qty_delta)))
    coins = units * scale
    # Foundation serializes repeating normalized quantities as floats. Recover a lot
    # only if it reproduces that exact float. Never round an off-lot order to fit.
    if isinstance(event.qty_delta, float) and coins % step:
        candidate = (coins / step).to_integral_value() * step
        if float(candidate / scale) != event.qty_delta:
            raise ResearchError("Off-lot episode quantity")
        coins = candidate
    if type(event.before_settlement) is not bool:
        raise ResearchError("Ambiguous episode timing")
    phase = "OPEN" if units > 0 else "PROTECTIVE" if event.before_settlement else "EXIT"
    return Fill(
        event.timestamp,
        phase,
        side * coins,
        D(str(event.raw_px)),
        D(str(event.fill_px)),
        decimal(D(str(event.fee))) * scale,
        source,
    )


@exact
def reduce_events(
    events: Iterable[Mark | Settlement | Fill],
    *,
    initial_cash: Decimal,
    start_ms: int,
    end_ms: int,
    funding_times: Iterable[int],
    tick: Decimal,
    lot_step: Decimal,
) -> tuple[Posting, ...]:
    """Reduce a presorted UTC tape over whole days [start, end), starting and ending flat.

    Supply every settlement in the independently declared schedule, even when flat.
    At each instant deliver the mark first, then completed protections, settlement,
    open exits and increases. Split reversals at flat. Midnight snapshots are automatic.
    """
    cash, tick, step = decimal(initial_cash), decimal(tick), decimal(lot_step)
    if min(cash, tick, step) <= 0:
        raise ResearchError("Expected positive capital, tick and lot")
    if (
        not timestamp(start_ms) < timestamp(end_ms) <= HOLDOUT_CUTOFF_MS
        or start_ms % DAY
        or end_ms % DAY
    ):
        raise ResearchError("Invalid UTC window or cutoff")
    times = tuple(funding_times)
    previous = start_ms - 1
    for when in times:
        if not previous < timestamp(when) < end_ms:
            raise ResearchError("Invalid funding schedule")
        previous = when
    schedule = iter(times)
    due = next(schedule, None)
    next_day = start_ms + DAY
    quantity = ZERO
    mark = None
    trace = []
    fill_ids = set()
    last_funding = -1
    last_key = (start_ms, -1)
    ranks = {"MARK": 0, "PROTECTIVE": 1, "FUNDING": 2, "EXIT": 3, "OPEN": 4}

    def post(when, phase, source, reference=None, **details):
        current = mark if mark and 0 <= when - mark.close_ms < EXEC_FRAME_MS else None
        if current is None and (quantity or phase != "SNAPSHOT"):
            raise ResearchError("Missing or stale closed mark")
        value = current.price if current else None
        nav = cash + quantity * value if current else cash
        trace.append(
            Posting(
                when,
                phase,
                quantity,
                cash,
                nav,
                source,
                current,
                value if reference is None else reference,
                **details,
            )
        )

    def snapshots(through):
        nonlocal next_day
        while next_day <= through:
            post(next_day, "SNAPSHOT", "UTC")
            next_day += DAY

    for event in events:
        now = timestamp(event.time_ms)
        if not start_ms <= now < end_ms:
            raise ResearchError("Event outside window or at cutoff")
        if not isinstance(event.source, str) or not event.source.strip():
            raise ResearchError("Missing event source")
        if isinstance(event, Mark):
            phase = "MARK"
        elif isinstance(event, Settlement):
            phase = "FUNDING"
        elif isinstance(event, Fill) and event.phase in ("PROTECTIVE", "EXIT", "OPEN"):
            phase = event.phase
        else:
            raise ResearchError("Unknown economic event or phase")
        key = (now, ranks[phase])
        if key < last_key:
            raise ResearchError("Out-of-order time or phase")
        last_key = key
        at_open = phase in ("EXIT", "OPEN")
        if due is not None and (due < now or (due == now and at_open)):
            raise ResearchError("Missing scheduled funding")
        snapshots(now if at_open else now - 1)

        if isinstance(event, Mark):
            close = timestamp(event.close_ms)
            if close % EXEC_FRAME_MS or not close <= now < close + EXEC_FRAME_MS:
                raise ResearchError("Stale or unavailable 5m mark")
            if mark and close <= mark.close_ms:
                raise ResearchError("Duplicate or disordered mark")
            price = decimal(event.price)
            if price <= 0 or event.source == "LAST_CLOSED_5M_PROXY":
                raise ResearchError("Invalid mark or close proxy")
            mark = Mark(now, close, price, event.source)
            post(now, phase, event.source)
        elif isinstance(event, Settlement):
            if now != due:
                raise ResearchError("Duplicate or unscheduled funding")
            if not mark or now - mark.close_ms >= EXEC_FRAME_MS:
                raise ResearchError("Missing or stale settlement mark")
            rate = decimal(event.rate)
            funding = -quantity * mark.price * rate
            cash += funding
            post(now, phase, event.source, funding=funding, rate=rate)
            due = next(schedule, None)
            last_funding = now
        else:
            if event.source in fill_ids:
                raise ResearchError("Duplicate fill")
            fill_ids.add(event.source)
            if now % EXEC_FRAME_MS or now > end_ms - 2 * EXEC_FRAME_MS:
                raise ResearchError("Off-grid fill or terminal cutoff")
            if phase == "PROTECTIVE" and now - EXEC_FRAME_MS < last_funding < now:
                raise ResearchError("Ambiguous off-grid funding inside protective bar")
            delta, raw = decimal(event.delta), decimal(event.reference)
            price, fee = decimal(event.price), decimal(event.fee)
            if raw <= 0 or raw % tick or not delta or delta % step or price <= 0 or fee < 0:
                raise ResearchError("Invalid tick, lot, price or fee")
            if phase == "OPEN":
                if delta * quantity < 0 or now == end_ms - 2 * EXEC_FRAME_MS:
                    raise ResearchError("Open must increase risk before terminal flattening")
            elif delta * quantity >= 0 or abs(delta) > abs(quantity):
                raise ResearchError("Exit must reduce without crossing flat")
            cash -= delta * price + fee
            quantity += delta
            post(now, phase, event.source, reference=raw, delta=delta, price=price, fee=fee)

    if due is not None:
        raise ResearchError("Missing scheduled funding")
    if quantity:
        raise ResearchError("Missing terminal flattening")
    snapshots(end_ms)
    return tuple(trace)
