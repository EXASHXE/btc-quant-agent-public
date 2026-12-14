"""SOL failed auctions. Running this module only uses invented bars."""

import json
from collections import deque
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_FLOOR

from .._common import ZERO, D, exact
from .lifecycle import Execution
from .market import DEFAULT_PROXY_INSTRUMENT_SCHEDULES
from .s2_sol_data import END, START, STEP

CAPITAL = D(10000)
FAMILY = "R22_SOL_FAILED_AUCTION_V1"
FADE = "R22_SOL_FAILED_AUCTION_FADE_V1"
ARMS = (FADE, "PERP", "CONTINUE", "CASH")
PATHS = ("PROTECTIVE_FIRST", "FUNDING_FIRST")
WINDOW = 12
BASE = Execution(D(".0005"), D(".0004"), D(".01"))
STRESS = Execution(D(".0005"), D(".0012"), D(".03"))


@dataclass(frozen=True)
class Price:
    low: D
    high: D
    close: D

    def __post_init__(self):
        if (
            not all(x.is_finite() for x in (self.low, self.high, self.close))
            or not 0 < self.low <= self.close <= self.high
        ):
            raise ValueError("bad range")


@dataclass(frozen=True)
class Bar:
    end: int
    perp: Price
    spot: Price | None
    mark: Price | None
    volume: D
    available: int
    index_ok: bool = True
    coupon: tuple[int, D] | None = None
    source: str = "SYNTHETIC"


@dataclass(frozen=True)
class Probe:
    direction: int
    midpoint: D
    failed: bool
    confirmed: bool | None


def detect(history, b):
    high = max(x.perp.high for x in history)
    low = min(x.perp.low for x in history)
    p = b.perp
    if high == low or (p.high > high) == (p.low < low):
        return None
    direction = 1 if p.high > high else -1
    confirmed = None
    if b.spot and all(x.spot for x in history):
        edge = (
            max(x.spot.high for x in history) if direction > 0 else min(x.spot.low for x in history)
        )
        confirmed = (
            direction * (b.spot.close - edge) < 0
            and direction * (b.spot.close - history[-1].spot.close) < 0
        )
    return Probe(direction, (high + low) / 2, low < p.close < high, confirmed)


def tick(t):
    # Month envelopes inferred from S1-B precision, not venue notices.
    return D(".001") if t < 1643673600000 or 1667260800000 <= t < 1764547200000 else D(".01")


def grid(price, side, t):
    return price.quantize(tick(t), rounding=ROUND_FLOOR if side > 0 else ROUND_CEILING)


@dataclass
class Account:
    cash: D = CAPITAL
    qty: D = ZERO
    fees: D = ZERO
    friction: D = ZERO
    funding: D = ZERO
    gross: D = ZERO
    occupied_ms: int = 0
    margin_ms: D = ZERO
    log: list = field(default_factory=list)
    daily: dict = field(default_factory=dict)
    peak: D = ZERO
    drawdown: D = ZERO
    peak_commitment: D = ZERO

    def nav(self, mark):
        return self.cash + self.qty * mark

    def observe(self, mark):
        nav = self.nav(mark)
        self.peak = max(self.peak, nav)
        self.drawdown = max(self.drawdown, 1 - nav / self.peak)
        return nav

    def maintain(self, t, mark, cost):
        if self.qty and self.observe(mark) <= abs(self.qty) * mark * D(".05"):
            self.fill(t, "forced", -self.qty, mark, cost)
            return True
        return False

    def settle(self, bar, previous, cost):
        when, rate = bar.coupon
        mark = bar.mark.close if when == bar.end else previous.mark.close
        value = -self.qty * rate * mark
        self.cash += value
        self.funding += value
        self.log.append((when, "funding", value, self.qty, mark))
        self.maintain(when, mark, cost)

    def fill(self, t, kind, delta, ref, cost):
        price, fee = cost.quote(ref, 1 if delta > 0 else -1, kind == "forced")
        fee *= abs(delta)
        self.cash -= delta * price + fee
        self.gross -= delta * ref
        self.friction += delta * (price - ref)
        self.fees += fee
        self.qty += delta
        self.log.append((t, kind, delta, ref, price, fee, self.qty))


@exact
def run(bars, arm, path, cost=BASE, capital=CAPITAL, *, start=START, only=None):
    """One independent path. only restricts admission to a single common origin."""
    if (
        not all(
            x.is_finite() and x >= 0 for x in (cost.fee_rate, cost.impact, cost.forced_gap, capital)
        )
        or cost.impact + cost.forced_gap >= 1
    ):
        raise ValueError("nonfinite or invalid economics")
    if arm not in ARMS or path not in PATHS or capital <= 0:
        raise ValueError("scenario")
    a = Account(cash=capital, peak=capital)
    history = deque(maxlen=WINDOW)
    previous = None
    ready = True
    pending = None
    exiting = None
    stopped = False
    reserve = ZERO
    stop = target = entered = None
    for b, terminal in bars:
        t = b.end
        if (
            not START + STEP <= t <= b.available < min(END, t + STEP)
            or t % STEP
            or previous
            and t != previous.end + STEP
            or not b.volume.is_finite()
            or b.volume < 0
            or (b.coupon and not b.coupon[1].is_finite())
            or b.mark is None
            or not b.index_ok
        ):
            raise ValueError("unsupported clock, mark or index")
        if b.coupon and not t - STEP < b.coupon[0] <= t:
            raise ValueError("settlement clock")
        m = b.mark.close
        p = b.perp
        terms = DEFAULT_PROXY_INSTRUMENT_SCHEDULES["SOLUSDT"].resolve(t)
        lot = terms.lot_step
        capacity = (b.volume * D(".001") // lot) * lot
        if previous and (pending or a.qty):
            elapsed = STEP - (previous.available - previous.end if pending else 0)
            a.occupied_ms += elapsed
            a.margin_ms += elapsed * (reserve + abs(a.qty) * previous.mark.close * D(".2"))
        # Standing protection consumes the same bar budget before close orders.
        if a.qty:
            side = 1 if a.qty > 0 else -1
            stop = grid(stop, side, t - STEP)
            adverse = b.mark.low if side > 0 else b.mark.high
            extreme = p.low if side > 0 else p.high
            if a.maintain(t, adverse, cost):
                exiting = None
                stopped = False
            elif stopped or side * (extreme - stop) <= 0:
                stopped = True
                if exiting:
                    a.log.append((t, "cancel_exit"))
                    exiting = None

        # A settlement exactly at the close follows intrabar protection.
        first = b.coupon and b.coupon[0] < t and path == "FUNDING_FIRST"
        if first and a.qty:
            a.settle(b, previous, cost)
        if stopped and a.qty and capacity:
            size = min(abs(a.qty), capacity)
            a.fill(t, "stop", -side * size, extreme, cost)
            capacity -= size
        if b.coupon and not first and (a.qty or stopped):
            a.settle(b, previous, cost)
        if not a.qty:
            stopped = False
            exiting = None
        if terminal:
            if pending or exiting:
                a.log.append((t, "expired"))
            if a.qty:
                a.fill(t, "terminal", -a.qty, p.close, cost)
        elif exiting and t >= exiting and capacity:
            a.fill(t, "exit", -side * min(capacity, abs(a.qty)), p.close, cost)
            if not a.qty:
                exiting = None
        elif pending and t >= pending[0]:
            _, side, size = pending
            pending = None
            reserve = ZERO
            stop = grid(stop, side, t)
            qty = min(size, capacity)
            price, fee = cost.quote(p.close, side)
            if (
                qty < terms.min_qty
                or side * (p.close - stop) <= 0
                or side * (target - p.close) <= 0
                or qty * p.close < terms.min_notional
                or qty * (m * D(".2") + side * (price - m) + fee) > a.cash
            ):
                a.log.append((t, "nonfill", size, capacity, p.close))
            else:
                a.fill(t, "open", side * qty, p.close, cost)
                a.log.append((t, "filled_risk", qty * abs(price - stop)))
                entered = t
                if qty < size:
                    a.log.append((t, "cancel_remainder", size - qty))
        if a.maintain(t, m, cost):
            stopped = False
            exiting = None
        a.peak_commitment = max(a.peak_commitment, abs(a.qty) * m * D(".2"))
        nav = a.observe(m)
        a.daily[(t - 1) // 86400000] = nav
        if terminal or nav <= 0 or (only is not None and t > only and not pending and not a.qty):
            if a.qty or a.cash != capital + a.gross - a.friction - a.fees + a.funding:
                raise ArithmeticError("unresolved account")
            return a
        activation = b.available + 1000
        if (
            a.qty
            and not stopped
            and not exiting
            and (side * (p.close - target) >= 0 or t - entered >= 11 * STEP)
        ):
            exiting = activation
            a.log.append((b.available, "reduce", activation))
        if len(history) == WINDOW and t >= start and (only is None or only == t):
            event = detect(history, b)
            if not event:
                ready = p.high <= max(x.perp.high for x in history) and p.low >= min(
                    x.perp.low for x in history
                )
            elif ready:
                ready = False
                d = event.direction
                s = d if arm == "CONTINUE" else -d
                a.log.append((t, "probe", d, event.failed, event.confirmed))
                if arm == "CASH" or (arm != "CONTINUE" and not event.failed):
                    reason = "decline"
                elif arm == FADE and not event.confirmed:
                    reason = "unsupported" if event.confirmed is None else "divergence"
                elif a.qty or pending:
                    reason = "displaced"
                else:
                    distance = d * (p.close - event.midpoint)
                    edge = p.high if d > 0 else p.low
                    risk = abs(edge - p.close) + tick(activation)
                    level = grid(p.close - s * risk, s, activation)
                    quote, fee = cost.quote(m, s)
                    unit = s * (quote - level)
                    amount = (nav * D(".0025") // (unit * lot)) * lot if unit > 0 else ZERO
                    if arm == "CONTINUE" and edge == p.close:
                        a.log.append(
                            (
                                t,
                                "tick_floor",
                                amount,
                                unit,
                                amount * (m * D(".2") + abs(quote - m) + fee),
                                nav,
                            )
                        )
                    if (
                        distance <= 0
                        or level <= 0
                        or s * (m - level) <= 0
                        or amount < terms.min_qty
                        or amount * m < terms.min_notional
                        or amount * (m * D(".2") + abs(quote - m) + fee) > nav
                    ):
                        reason = "infeasible"
                    else:
                        reason = "submit"
                        pending = (activation, s, amount)
                        stop = level
                        target = p.close + s * distance
                        reserve = amount * (m * D(".2") + abs(quote - m) + fee)
                        a.peak_commitment = max(a.peak_commitment, reserve)
                        a.log.append(
                            (
                                b.available,
                                "plan",
                                activation,
                                s,
                                amount,
                                stop,
                                target,
                                unit * amount,
                            )
                        )
                a.log.append((t, reason, s))
            else:
                a.log.append((t, "suppressed", event.direction))
        history.append(b)
        previous = b
    raise ValueError("missing terminal")


def fixture():
    flat = Price(D(99), D(101), D(100))
    for i in range(1, 18):
        end = START + i * STEP
        p = (
            Price(D(100), D(102), D("100.8"))
            if i == 13
            else Price(D(100), D(101), D("100.6"))
            if i == 14
            else flat
        )
        spot = Price(D(99), D(101), D("99.9")) if i == 13 else flat
        yield Bar(end, p, spot, p, D(50000), end), i == 17


if __name__ == "__main__":
    for policy in ARMS:
        for scenario in PATHS:
            account = run(fixture(), policy, scenario)
            print(json.dumps([policy, scenario, account.cash, account.log], default=str))
