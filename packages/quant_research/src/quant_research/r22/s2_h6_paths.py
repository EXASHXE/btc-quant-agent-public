"""H6 clock plans. One shared, event-compressed lifecycle path per direction."""

from __future__ import annotations

from copy import copy
from dataclasses import dataclass
from decimal import Decimal as D

import numpy as np

from .._common import ZERO, exact
from . import lifecycle as life
from .replay_adapter import ADVERSE_PROXY_COST, BASE_PROXY_COST, DEFAULT_R22_ORDER_FILTER_SCHEDULES
from .s2_h6_data import BAR, CLOCK, HORIZONS, HOUR, OHLC, OUTAGE, PURGE, cache_path, cached

COSTS = (BASE_PROXY_COST, ADVERSE_PROXY_COST)
RISK = D(100)
INITIAL = D(100000)
ACTIONS = ((0, 0),) + tuple((s, h) for s in (1, -1) for h in HORIZONS)
MENU = ["FLAT"] + [f"{'LONG' if s > 0 else 'SHORT'}_{h}H" for s, h in ACTIONS[1:]]
PRIORITY = "PROTECTIVE_FIRST"
FIELDS = ("net", "loss", "win", "lose", "gain", "hours", "capital_hours")


def dec(x):
    return D(str(float(x)))


@dataclass(frozen=True)
class Plan:
    asset: str
    index: int
    terms: life.Terms
    order: life.Intent
    origin: int


def plan(asset, tape, i, side, sigma):
    origin = int(tape["time"][i])
    if not np.isfinite(tape["m_close"][i - 1]) or not np.isfinite(sigma):
        return None
    if asset == "SOLUSDT":
        # Archived SOL prints require 0.001 precision, including 2025 extremes.
        tick, lot, minimum = D(".001"), D(".01"), D(5)
    else:
        spec = DEFAULT_R22_ORDER_FILTER_SCHEDULES[asset].resolve(origin)
        tick, lot, minimum = spec.tick_size, spec.lot_step, spec.min_notional
    ref = dec(tape["close"][i - 1])
    distance = ref * dec(min(0.20, max(0.01, 2 * sigma)))
    stop = ((ref - side * distance) / tick).to_integral_value() * tick
    qty = (RISK / abs(ref - stop) // lot) * lot
    if qty * ref < minimum or (dec(tape["m_close"][i - 1]) - stop) * side <= 0:
        return None
    terms = life.Terms(tick, lot, D(".1"), D(".05"), 1000, 3000)
    return Plan(asset, i, terms, life.Intent("entry", side * qty, stop), origin)


def mark(tape, k, field):
    value = tape["m_" + field][k]
    # Only account sensitivity uses these windows. They are masked for fitting and L1/L2.
    return dec(value if np.isfinite(value) else tape[field][k])


def record(p, t, key, value, terminal=False):
    return life.Record(
        p.asset,
        f"{key}-{t}",
        int(t),
        int(t),
        value,
        "H6-5m",
        terminal=terminal,
        allow_decision=key == "decision",
        quality="CERTIFIED_DEV_SCENARIO",
    )


def bookends(p, tape):
    k = p.index + 1
    yield record(p, p.origin, "decision", life.Observation(mark(tape, k - 2, "close")))
    price = dec(tape["open"][k])
    capacity = abs(p.order.delta) if tape["volume"][k] > 0 else ZERO
    yield record(
        p, p.origin + BAR, "entry", life.Observation(mark(tape, k, "open"), price, capacity)
    )


def terminal_index(p, tape, h):
    end = p.index + 2 + h * 12
    for k in range(end, end + OUTAGE + 1):
        if tape["volume"][k] > 0:
            return k
    raise ValueError("Terminal outage beyond purge allowance")


def terminal(p, tape, k):
    return record(
        p,
        tape["time"][k],
        "exit",
        life.Observation(mark(tape, k, "open"), dec(tape["open"][k]), abs(p.order.delta)),
        True,
    )


def settlement(p, tape, j):
    t = int(tape["ft"][j])
    k = (t - int(tape["time"][0])) // BAR
    collision = t % BAR != 0 and tape["volume"][k] > 0
    return record(
        p,
        t,
        "funding",
        life.Observation(
            mark(tape, k - 1, "close"),
            rate=dec(tape["f_funding_rate"][j]),
            capacity=abs(p.order.delta) if collision else ZERO,
            sequence="UNKNOWN" if collision else None,
            allow_discretionary=False,
            protective_low=dec(tape["low"][k]) if collision else None,
            protective_high=dec(tape["high"][k]) if collision else None,
        ),
    )


def extreme(p, tape, k, field):
    capacity = abs(p.order.delta) if tape["volume"][k] > 0 else ZERO
    return record(
        p,
        int(tape["time"][k]) + BAR,
        field,
        life.Observation(
            mark(tape, k, field),
            capacity=capacity,
            protective_low=dec(tape[field][k]) if field == "low" and capacity else None,
            protective_high=dec(tape[field][k]) if field == "high" and capacity else None,
            allow_discretionary=False,
        ),
    )


def coupons(p, tape, end):
    return range(*tape["ft"].searchsorted([p.origin + BAR, tape["time"][end]], side="right"))


def policy(row, state, p):
    return (p.order,) if row.allow_decision else ()


def direct(p, tape, h, execution):
    """Independent full 5m replay oracle, including every mark extreme and settlement."""
    end = terminal_index(p, tape, h)
    due = {int(tape["ft"][j]): j for j in coupons(p, tape, end)}

    def stream():
        yield from bookends(p, tape)
        for k in range(p.index + 1, end):
            start = int(tape["time"][k])
            for t, j in due.items():
                if start < t < start + BAR:
                    yield settlement(p, tape, j)
            for field in ("low", "high"):
                yield extreme(p, tape, k, field)
            if start + BAR in due:
                yield settlement(p, tape, due[start + BAR])
            else:
                yield record(p, start + BAR, "close", life.Observation(mark(tape, k, "close")))
        yield terminal(p, tape, end)

    steps = life.replay(
        stream(),
        lambda row, state: policy(row, state, p),
        cash=INITIAL,
        terms=p.terms,
        execution=execution,
        funding_times=due,
        scenario=PRIORITY,
    )
    return tuple(
        a
        for step in steps
        for a in step.postings
        if a.phase != "MARK" and (a.phase != "FUNDING" or a.quantity)
    )


@exact
def shared(p, tape, execution, horizons=HORIZONS, cash=INITIAL):
    """Skip inactive marks only after bounding maintenance. Snapshot terminal on a clone."""
    if p is None:
        return [()] * len(horizons)
    work = life._Account(cash, p.terms, execution)
    postings = []

    def advance(account, row):
        step = account.advance(row, lambda r, s: policy(r, s, p), PRIORITY)
        return tuple(
            a for a in step.postings if a.phase != "MARK" and (a.phase != "FUNDING" or a.quantity)
        )

    for row in bookends(p, tape):
        postings.extend(advance(work, row))
    if not work.quantity:
        return [()] * len(horizons)
    ends = [terminal_index(p, tape, h) for h in horizons]
    start, end = p.index + 1, ends[-1]
    field = "low" if work.quantity > 0 else "high"
    prices = tape[field][start:end]
    crossed = prices <= float(work.stop) if work.quantity > 0 else prices >= float(work.stop)
    hit = np.flatnonzero(crossed & (tape["volume"][start:end] > 0))
    events = [settlement(p, tape, j) for j in coupons(p, tape, end)]
    if len(hit):
        k = start + int(hit[0])
        events.insert(0, extreme(p, tape, k, field))
        events.sort(key=lambda r: r.time_ms)  # protection first on a tie
    # Bound all skipped marks with worst price and all debits. Fail closed on margin risk.
    worst = (
        np.fmin(tape["m_low"][start:end], tape["low"][start:end]).min()
        if work.quantity > 0
        else np.fmax(tape["m_high"][start:end], tape["high"][start:end]).max()
    )
    debit = sum(
        abs(work.quantity * r.value.mark * r.value.rate) for r in events if r.value.rate is not None
    )
    if (
        work.cash - debit + work.quantity * dec(worst)
        <= abs(work.quantity) * dec(worst) * p.terms.maintenance
    ):
        raise ValueError("Compressed replay cannot guarantee maintenance")
    result = []
    j = 0
    for k in ends:
        while work.quantity and j < len(events) and events[j].time_ms <= tape["time"][k]:
            postings.extend(advance(work, events[j]))
            j += 1
        tail = advance(copy(work), terminal(p, tape, k)) if work.quantity else ()
        result.append(tuple(postings) + tail)
    return result


def measures(postings):
    if not postings:
        return np.zeros(len(FIELDS))
    first, last = postings[0], postings[-1]
    r = float((last.cash - INITIAL) / RISK)
    hours = (last.time_ms - first.time_ms) / HOUR
    return (
        r,
        max(-r, 0),
        r > 0,
        r < 0,
        max(r, 0),
        hours,
        hours * float(abs(first.delta) * first.price) * 0.1,
    )


def build_labels(asset, tape, feat):
    n = len(feat["i"])
    y = np.zeros((n, len(ACTIONS), len(FIELDS)))
    adverse = np.zeros(y.shape[:2])
    valid = np.ones(n, bool)
    marked = np.logical_and.reduce([np.isfinite(tape["m_" + field]) for field in OHLC])
    checked = []
    for row, idx in enumerate(feat["i"]):
        i = int(idx)
        last = i + 2 + max(HORIZONS) * 12
        while tape["volume"][last] <= 0:
            last += 1
        valid[row] = marked[i - 1 : last + 1].all()
        for s, side in enumerate((1, -1)):
            p = plan(asset, tape, i, side, feat["x"][row, 5])
            for c, cost in enumerate(COSTS):
                execution = cost.to_lifecycle_execution()
                paths = shared(p, tape, execution)
                for col, (h, path) in enumerate(
                    zip(HORIZONS, paths, strict=True), 1 + s * len(HORIZONS)
                ):
                    if c:
                        adverse[row, col] = measures(path)[0]
                    else:
                        y[row, col] = measures(path)
                    if p and (row in (0, 2222, 5555, n - 1) or (not valid[row] and valid[row - 1])):
                        if direct(p, tape, h, execution) != path:
                            raise ValueError(f"Replay mismatch {p} {cost.name} {h}")
                        checked.append(
                            [
                                row,
                                col,
                                c,
                                int(bool(path and path[-1].phase == "PROTECTIVE")),
                                sum(a.phase == "FUNDING" and a.time_ms % BAR != 0 for a in path),
                            ]
                        )
    return {"y": y, "adverse": adverse, "valid": valid, "checked": np.array(checked)}


def load_labels(asset, tape, feat, source):
    key = cache_path(
        asset,
        "labels",
        [
            source.name,
            CLOCK,
            int(feat["time"][0]),
            HORIZONS,
            PURGE,
            RISK,
            INITIAL,
            "v1-sigma24-2x-1pct-20pct-next-open-1s",
            PRIORITY,
            "LOW_THEN_HIGH",
            [c.as_dict() for c in COSTS],
        ],
    )
    return cached(key, lambda: build_labels(asset, tape, feat)), key


if __name__ == "__main__":
    from .s2_h6_data import ASSETS, load_tape
    from .s2_h6_features import load_features

    for asset in ASSETS:
        tape, source = load_tape(asset)
        for shift in (0, 2 * HOUR):
            feat, _ = load_features(asset, tape, source, shift)
            labels, key = load_labels(asset, tape, feat, source)
            print(
                asset, shift, key.name, labels["valid"].sum(), labels["checked"].shape, flush=True
            )
