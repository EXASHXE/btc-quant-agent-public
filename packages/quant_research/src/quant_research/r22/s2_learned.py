"""R22 spot acceptance and positioning. Offline, single-asset, no data reader."""

from __future__ import annotations

import itertools
from collections import Counter
from dataclasses import dataclass, replace
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from math import isfinite, log
from typing import Protocol

import numpy as np

from .._common import HOUR, MINUTE, ZERO, D, ResearchError, exact
from . import lifecycle as life
from .market import DEFAULT_PROXY_INSTRUMENT_SCHEDULES, DEV_CUTOFF_MS, DEV_START_MS, MarketRecord

IDENTITY = "R22_SPOT_DWELL_OI_V1"
GENERATOR_KIND = "LEARNED"
ASSETS = ("ETHUSDT", "BTCUSDT")
CASH = D("10000")
HORIZON = 119 * MINUTE
SIDES = (-1, 1)


@dataclass(frozen=True)
class Path:
    lag_minutes: int = 5
    adverse: bool = False
    ordering: life.Scenario = "PROTECTIVE_FIRST"

    def __post_init__(self):
        if (
            type(self.adverse) is not bool
            or type(self.lag_minutes) is not int
            or self.lag_minutes not in (5, 10, 15)
            or self.ordering not in ("PROTECTIVE_FIRST", "FUNDING_FIRST")
        ):
            raise ResearchError("Unknown scenario")

    @property
    def execution(self):
        return life.Execution(
            D("0.00075" if self.adverse else "0.0005"),
            D("0.0004" if self.adverse else "0.00015"),
            D("0.03"),
        )

    def terms(self, lot):
        return life.Terms(
            D("0.01"),
            lot,
            D("0.2"),
            D("0.05"),
            (2 if self.adverse else 1) * MINUTE,
            0,
        )


class Unsupported(ResearchError):
    """A known coverage hole. Other contract errors must abort the run."""


@dataclass(frozen=True)
class Extremes:
    mark_low: Decimal
    mark_high: Decimal
    trade_low: Decimal
    trade_high: Decimal
    trade_close: Decimal
    open_ms: int
    close_ms: int

    def verify(self, expected_open: int):
        if (
            type(self.open_ms) is not int
            or type(self.close_ms) is not int
            or self.open_ms != expected_open
            or self.close_ms - self.open_ms != MINUTE
        ):
            raise ResearchError("Misaligned minute extremes")


@dataclass(frozen=True)
class Tape:
    rows: tuple[life.Record, ...]
    funding_times: tuple[int, ...]
    extremes: tuple[Extremes, ...] = ()  # one per minute after the origin


class Source(Protocol):
    """Pre-sliced immutable sources. Window includes both endpoints.

    Use raw OI keyed by creation with scenario availability. A window must be a slice of
    one common market history, independent of action, size and policy.
    """

    def get(self, asset: str, stream: str, open_or_create_ms: int) -> MarketRecord | None: ...

    def window(self, asset: str, start: int, terminal: int) -> Tape: ...


@dataclass(frozen=True)
class State:
    asset: str
    time: int
    path: Path
    dwell: float
    ret: float
    atr: float
    oi: float | None
    move: int

    def features(self):
        # Explicit neutral growth in a missing window, with its own indicator.
        change = self.oi or 0.0
        return (self.dwell, self.ret, self.atr, change, self.dwell * change, float(self.oi is None))


def observe(source: Source, asset: str, time: int, path: Path, previous: State | None) -> State:
    if asset not in ASSETS or time % HOUR or not DEV_START_MS + HOUR <= time < DEV_CUTOFF_MS:
        raise ResearchError("Invalid decision clock or asset")

    def fields(stream, start, width, *keys):
        row = source.get(asset, stream, start)
        if row is None or row.available_ms > time or row.quality.is_warmup:
            raise Unsupported(stream)
        if (
            row.instrument != asset
            or row.event_time_ms != start + width
            or (width and (row.interval_open_ms, row.interval_close_ms) != (start, start + width))
        ):
            raise ResearchError("Misaligned observation")
        values = [row.value.get(k) for k in keys]
        if any(v is None or not isfinite(float(v)) for v in values):
            raise Unsupported(stream)
        return tuple(map(float, values))

    ret, atr = fields("features_1h", time - HOUR, HOUR, "log_return_1", "atr_pct_14")
    if not 0 < atr < 0.5:
        raise Unsupported("stop geometry")
    quote = volume = 0.0
    for start in range(time - HOUR, time - 30 * MINUTE, MINUTE):
        q, v = fields("spot_1m", start, MINUTE, "quote_volume", "volume")
        if q < 0 or v < 0:
            raise ResearchError("Negative spot volume")
        quote += q
        volume += v
    if min(quote, volume) <= 0:
        raise Unsupported("spot VWAP")
    anchor = quote / volume
    votes = 0
    for start in range(time - 30 * MINUTE, time, MINUTE):
        (price,) = fields("spot_1m", start, MINUTE, "close")
        if price <= 0:
            raise Unsupported("spot close")
        votes += (price > anchor) - (price < anchor)

    last = time - path.lag_minutes * MINUTE
    try:
        levels = [
            fields("oi_5m", t, 0, "sum_open_interest")[0]
            for t in range(last - 30 * MINUTE, last + 1, 5 * MINUTE)
        ]
        oi = log(levels[-1] / levels[0]) if min(levels) > 0 else None
    except Unsupported:
        oi = None

    move = time
    if previous and (previous.asset != asset or previous.path != path):
        raise ResearchError("Mixed move history")
    if (
        previous
        and previous.time == time - HOUR
        and (previous.dwell * votes > 0 or previous.dwell == votes == 0)
    ):
        move = previous.move
    return State(asset, time, path, votes / 30, ret, atr, oi, move)


@dataclass(frozen=True)
class Outcome:
    pnl: Decimal
    planned: Decimal
    filled: Decimal
    peak: Decimal
    coins: Decimal
    requested: Decimal
    fees: Decimal
    impact: Decimal
    funding: Decimal
    first_fill: int | None
    release: int
    capital_hours: Decimal
    notional_hours: Decimal
    status: str
    marks: tuple[tuple[int, Decimal], ...]
    unsampled_stop_minutes: int = 0
    intraminute_stop_triggered: bool = False
    intraminute_stop_reference: Decimal | None = None
    intraminute_stop_close_ms: int | None = None
    protective_capacity_shortfall: Decimal = ZERO

    @property
    def net_r(self):
        return float(self.pnl / self.planned) if self.planned else 0.0


@exact
def execute(state: State, side: int, tape: Tape, cash: Decimal = CASH) -> Outcome:
    """One fresh flat account through scheduled flatten, or earlier release."""
    t, path = state.time, state.path
    end = t + HORIZON
    rows = tape.rows
    if (
        type(side) is not int
        or side not in SIDES
        or state.asset not in ASSETS
        or t < DEV_START_MS
        or end >= DEV_CUTOFF_MS
        or not 0 < state.atr < 0.5
    ):
        raise ResearchError("Invalid action window")
    if (
        not rows
        or rows[0].instrument != state.asset
        or rows[0].time_ms != t
        or (rows[-1].time_ms != end or not rows[-1].terminal)
        or any(row.available_ms != row.time_ms for row in rows)
    ):
        raise ResearchError("Incomplete or delayed execution tape")
    expiry = t + 2 * MINUTE
    if sum(row.time_ms == expiry for row in rows) != 1:
        raise ResearchError("Missing or duplicate expiry checkpoint")
    spec = DEFAULT_PROXY_INSTRUMENT_SCHEDULES[state.asset].resolve(t)
    if not spec or not spec.applies_at(end):
        raise Unsupported("missing or changing instrument terms")
    terms = path.terms(spec.lot_step)  # raw BTC observations can be finer than order ticks
    tick = spec.tick_size
    mark = rows[0].value.mark
    if mark is None or not mark.is_finite() or mark <= 0:
        raise ResearchError("Invalid decision mark")
    stop = (mark * (1 - side * 2 * D(str(state.atr))) / tick).to_integral_value(
        rounding=ROUND_FLOOR if side == 1 else ROUND_CEILING
    ) * tick
    quote, _ = path.execution.quote(mark, side)
    qty = min(cash * D("0.005") / abs(quote - stop), cash * D("0.5") / mark)
    qty = (qty // terms.lot) * terms.lot
    if stop <= 0 or qty < spec.min_qty or qty * mark < spec.min_notional:
        raise Unsupported("infeasible stop or size")

    held = ZERO

    def submit(row, account):
        nonlocal held
        held = account.quantity
        if row is rows[0]:
            yield life.Intent("entry", side * qty, stop)
        elif row.time_ms == expiry and account.orders:
            yield life.Cancel("entry")

    shortfall = ZERO

    def protected_records():
        nonlocal shortfall
        # Replay consumes one row before requesting the next. Only an existing
        # holding can use the adverse print. S1 protection expires every sibling
        # before ordinary matching and consumes the entire protective quantity.
        yield rows[0]
        k = 0
        for row in rows[1:]:
            if k >= len(tape.extremes):
                raise ResearchError("Unexpected record after final minute")
            x = tape.extremes[k]
            if row.time_ms == x.close_ms:
                if row.value.trade != x.trade_close:
                    raise ResearchError("Mismatched minute close")
                k += 1
            elif not (
                x.open_ms < row.time_ms < x.close_ms
                and row.value.rate is not None
                and row.value.trade is None
            ):
                raise ResearchError("Missing close or unexpected intraminute event")
            adverse = x.trade_low if side > 0 else x.trade_high
            if held and (adverse - stop) * side <= 0:
                # Stress full protective liquidity against the same lagged ordinary
                # budget. A shortage makes this alternative execution unsupported.
                budget = (
                    row.value.capacity
                    if row.time_ms == x.close_ms
                    else next(r.value.capacity for r in rows if r.time_ms == x.close_ms)
                )
                shortfall = max(shortfall, abs(held) - budget)
                # At a split settlement the stop and coupon have unresolved
                # priority. Keep the coupon clock, disclose the wick only at close.
                value = replace(
                    row.value,
                    trade=adverse,
                    capacity=abs(held),
                    sequence="UNKNOWN" if row.time_ms < x.close_ms else row.value.sequence,
                )
                row = replace(row, value=value, available_ms=x.close_ms)
            yield row

    if tape.extremes:
        if len(tape.extremes) != HORIZON // MINUTE:
            raise ResearchError("Incomplete minute extremes")
        for k, x in enumerate(tape.extremes):
            x.verify(t + k * MINUTE)
    steps = life.replay(
        protected_records() if tape.extremes else rows,
        submit,
        cash=cash,
        terms=terms,
        execution=path.execution,
        funding_times=tape.funding_times,
        scenario=path.ordering,
    )
    capital = notional = coins = fees = impact = funding = ZERO
    marks = []
    first_fill = None
    release = t
    status = "NO_FILL"
    stop_reference = stop_close = None
    for i, step in enumerate(steps):
        s = step.state
        if s.quantity and tape.extremes:
            # Screen both pre- and post-settlement holdings within a split minute.
            minute = (step.record.time_ms - t) // MINUTE
            x = tape.extremes[minute]
            if not x.open_ms <= step.record.time_ms < x.close_ms:
                raise ResearchError("Exposure outside minute extremes")
            adverse = x.mark_low if s.quantity > 0 else x.mark_high
            if s.cash + s.quantity * adverse <= abs(s.quantity) * adverse * terms.maintenance:
                raise Unsupported("possible intraminute maintenance")
        if s.quantity or s.orders:
            release = steps[i + 1].record.time_ms
            hours = D(release - step.record.time_ms) / HOUR
            capital += hours * (s.margin + s.reserved)
            notional += hours * abs(s.quantity) * step.record.value.mark
        for post in step.postings:
            marks.append((post.time_ms, post.nav))
            fees += post.fee
            funding += post.funding
            if post.delta:
                impact += post.delta * (post.price - post.reference)
                if post.phase == "OPEN":
                    first_fill = first_fill or post.time_ms
                    coins += abs(post.delta)
                else:
                    status = post.phase
                    if tape.extremes and status == "PROTECTIVE":
                        stop_reference = post.reference
                        stop_close = step.record.available_ms
    final = steps[-1].state
    return Outcome(
        final.nav - cash,
        final.planned,
        final.filled,
        final.peak,
        coins,
        qty,
        fees,
        impact,
        funding,
        first_fill,
        release,
        capital,
        notional,
        status,
        tuple(marks),
        intraminute_stop_triggered=stop_reference is not None,
        intraminute_stop_reference=stop_reference,
        intraminute_stop_close_ms=stop_close,
        protective_capacity_shortfall=shortfall if stop_reference is not None else ZERO,
    )


@dataclass(frozen=True)
class Label:
    state: State
    # Short, long. Flat is known zero even without an executable alternative.
    returns: tuple[float, float] | None
    reason: str | None = None


@dataclass(frozen=True)
class Model:
    asset: str
    path: Path
    asof: int
    center: tuple
    scale: tuple
    intercept: tuple
    slopes: tuple
    rows: int
    moves: int
    last_maturity: int


def fit(labels: list[Label], asof: int, *, missing_r: float | None = None) -> Model:
    """Equal move masses. Purge overlapping forward windows at the fit boundary."""
    if missing_r is not None and missing_r != -2.0:
        raise ResearchError("Unknown censoring scenario")
    if not DEV_START_MS < asof < DEV_CUTOFF_MS:
        raise ResearchError("Invalid fit boundary")
    train = [
        label
        for label in labels
        if label.state.time + HORIZON < asof
        and (label.returns is not None or missing_r is not None)
    ]
    if len(train) < 2:
        raise Unsupported("insufficient mature training support")
    first = train[0].state
    if any(
        sample.state.asset != first.asset or sample.state.path != first.path for sample in train
    ) or any(a.state.time >= b.state.time for a, b in itertools.pairwise(train)):
        raise ResearchError("Mixed or unordered training rows")
    groups = Counter(sample.state.move for sample in train)
    w = np.array([1 / groups[sample.state.move] for sample in train])
    x = np.array([sample.state.features() for sample in train])
    r = np.array([sample.returns or (missing_r, missing_r) for sample in train], dtype=float)
    y = np.column_stack((r, np.maximum(-r, 0)))
    if not np.isfinite(x).all() or not np.isfinite(y).all():
        raise ResearchError("Nonfinite training data")
    center = np.average(x, axis=0, weights=w)
    constant = np.all(x == x[0], axis=0)
    center[constant] = x[0, constant]
    with np.errstate(over="ignore", under="ignore"):
        scale = np.sqrt(np.average((x - center) ** 2, axis=0, weights=w))
    scale[constant] = 1
    if not np.isfinite(scale).all() or (scale <= 0).any():
        raise ResearchError("Invalid feature scale")
    z = (x - center) / scale
    intercept = np.average(y, axis=0, weights=w)
    slopes = np.linalg.solve((z.T * w) @ z + np.eye(z.shape[1]), (z.T * w) @ (y - intercept))
    return Model(
        first.asset,
        first.path,
        asof,
        tuple(center.tolist()),
        tuple(scale.tolist()),
        tuple(intercept.tolist()),
        tuple(map(tuple, slopes.tolist())),
        len(train),
        len(groups),
        train[-1].state.time + HORIZON,
    )


def score(model: Model, state: State) -> tuple[float, float, float, float]:
    if (
        state.asset != model.asset
        or state.path != model.path
        or not model.asof <= state.time < DEV_CUTOFF_MS
    ):
        raise ResearchError("Wrong model scope")
    if not all(isfinite(v) and v > 0 for v in model.scale):
        raise ResearchError("Invalid feature scale")
    z = (np.asarray(state.features()) - model.center) / model.scale
    short, long, loss_s, loss_l = (z @ model.slopes + model.intercept).tolist()
    return short, long, max(0.0, loss_s), max(0.0, loss_l)


def decide(prediction: tuple[float, float, float, float]) -> int:
    short, long = prediction[:2]
    if not all(map(isfinite, prediction)):
        raise ResearchError("Nonfinite forecast")
    return 1 if long > max(short, 0) else -1 if short > max(long, 0) else 0
