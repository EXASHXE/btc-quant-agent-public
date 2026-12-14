"""Forward comparisons on common clocks and separately financed calendars."""

from __future__ import annotations

import itertools
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field, fields
from statistics import fmean

from .._common import DAY, HOUR, ZERO, D, ResearchError, exact
from .market import DEV_CUTOFF_MS, DEV_START_MS
from .s2_learned import (
    CASH,
    GENERATOR_KIND,
    HORIZON,
    IDENTITY,
    SIDES,
    Label,
    Outcome,
    Path,
    Source,
    Unsupported,
    decide,
    execute,
    fit,
    observe,
    score,
)

POLICIES = ("cash", "rule", "matched", "learned")
# UTC 2022 training start, annual expanding fits from 2023, final four-month stub.
DEV_CALENDAR = (
    1640995200000,
    1672531200000,
    1704067200000,
    1735689600000,
    1767225600000,
    DEV_CUTOFF_MS,
)


def actions(state, prediction):
    learned = decide(prediction)
    direction = (state.dwell > 0) - (state.dwell < 0)
    rule = direction if direction * state.ret > 0 and (state.oi or 0) > 0 else 0
    # Match proposed activity, never force actual occupancy or future fills.
    return {
        "cash": 0,
        "rule": rule,
        "matched": (direction or 1) if learned else 0,
        "learned": learned,
    }


def detail(outcome: Outcome):
    return {f.name: getattr(outcome, f.name) for f in fields(outcome) if f.name != "marks"} | {
        "r": outcome.net_r
    }


@dataclass
class Account:
    until: int = 0
    nav: D = CASH
    unsupported: tuple | None = None
    daily: dict = field(default_factory=dict)
    high: D = CASH
    peak_at: int = 0
    drawdown: D = ZERO
    longest: int = 0
    orders: list = field(default_factory=list)
    displaced: list = field(default_factory=list)

    def step(self, state, side, tape, gap):
        if not side or self.unsupported:
            return
        if state.time < self.until:
            self.displaced.append((state.time, side))
            return
        if self.nav <= 0:
            return
        if tape is None:
            self.unsupported = (state.time, gap)
            return
        try:
            trade = execute(state, side, tape, self.nav)
        except Unsupported as exc:
            self.unsupported = (state.time, str(exc))
            return
        self.until = trade.release
        # Flat after release. Do not append overlapping flat marks from the label window.
        for t, nav in trade.marks:
            if t > self.until:
                break
            self.daily[t // DAY] = nav
            if nav >= self.high:
                if self.nav < self.high:
                    self.longest = max(self.longest, t - self.peak_at)
                self.high, self.peak_at = nav, t
            self.drawdown = max(self.drawdown, 1 - nav / self.high)
            self.nav = nav
        self.orders.append(dict(time=state.time, side=side, **detail(trade)))

    def report(self, start, end):
        result = {
            "orders": self.orders,
            "displaced": self.displaced,
            "unsupported": self.unsupported,
        }
        if self.unsupported:
            return result
        longest = self.longest
        if self.nav < self.high:
            longest = max(longest, end - self.peak_at)
        values = []
        last = CASH
        for day in range(start // DAY, (end - 1) // DAY + 1):
            last = self.daily.get(day, last)
            values.append(last)
        trades = self.orders
        fills = sum(bool(o["coins"]) for o in trades)
        total = sum(o["r"] for o in trades)
        return result | dict(
            daily_nav=values,
            nav=self.nav,
            growth=self.nav / CASH - 1,
            max_drawdown=self.drawdown,
            underwater_ms=longest,
            unrecovered=self.nav < self.high,
            worst_day=min(v - u for u, v in zip([CASH] + values, values)),
            fills=fills,
            nonfills=len(trades) - fills,
            worst_fill_r=min((o["r"] for o in trades if o["coins"]), default=None),
            partials=sum(0 < o["coins"] < o["requested"] for o in trades),
            peak_risk=max((o["peak"] for o in trades), default=ZERO),
            r_per_order=total / len(trades) if trades else None,
            r_per_fill=total / fills if fills else None,
            **{
                k: sum((o[k] for o in trades), ZERO)
                for k in ("capital_hours", "notional_hours", "fees", "impact", "funding")
            },
        )


def comparisons(rows):
    """Pair only complete common-state alternatives. Keep unsupported rows in the audit."""
    paired = [row for row in rows if "value" in row]
    if not paired:
        return {"paired": 0}
    groups = defaultdict(list)
    for row in paired:
        groups[row["move"]].append(row)
    decision = {}
    for policy in POLICIES:
        gains = [r["value"][policy] for r in paired]
        decision[policy] = {
            "r_per_clock": fmean(gains),
            "learned_lift_r": fmean(r["value"]["learned"] - g for r, g in zip(paired, gains)),
            "r_per_move": fmean(
                fmean(r["value"][policy] for r in group) for group in groups.values()
            ),
            "declines": sum(r["actions"][policy] == 0 for r in paired),
            "declined_positive": sum(r["actions"][policy] == 0 and r["best"] > 0 for r in paired),
            "missed_r": sum(r["best"] - g for r, g in zip(paired, gains)),
            "disagreements": sum(r["actions"][policy] != r["actions"]["learned"] for r in paired),
        }
    errors = [
        (r["prediction"][i] - target) ** 2
        for r in paired
        for i, target in enumerate((*r["returns"], *(max(-x, 0) for x in r["returns"])))
    ]
    return {
        "paired": len(paired),
        "moves": len(groups),
        "decision": decision,
        "prediction_mse": [fmean(errors[i::4]) for i in range(4)],
    }


@exact
def evaluate(
    source: Source, asset: str, path: Path, calendar=DEV_CALENDAR, *, missing_r=None, emit=None
):
    """First two boundaries delimit initial training. Never reset accounts between fits."""
    if (
        len(calendar) < 3
        or any(t % HOUR for t in calendar)
        or not DEV_START_MS + HOUR <= calendar[0] < calendar[-1] <= DEV_CUTOFF_MS
        or any(a >= b for a, b in itertools.pairwise(calendar))
    ):
        raise ResearchError("Invalid chronological calendar")
    start, first, end = calendar[0], calendar[1], calendar[-1]
    books = {key: Account() for key in POLICIES}
    labels, folds, rows = [], [], []
    shortfalls = 0
    gaps = {}
    previous = None
    model = None
    for time in range(start, end, HOUR):
        if time in calendar[1:-1]:
            model = fit(labels, time, missing_r=missing_r)
            folds.append(asdict(model))
        if time + HORIZON >= end:
            gaps[time] = "terminal stub"
            continue
        try:
            state = observe(source, asset, time, path, previous)
        except Unsupported as exc:
            gaps[time] = str(exc)
            previous = None
            continue
        previous = state
        if model:
            pred = score(model, state)
            choices = actions(state, pred)
            row = {"time": time, "move": state.move, "prediction": pred, "actions": choices}
            rows.append(row)

        tape = None
        reason = None
        alternatives = {}
        try:
            tape = source.window(asset, time, time + HORIZON)
        except Unsupported as exc:
            reason = str(exc)
        if tape is not None:
            for side in SIDES:
                try:
                    alternatives[side] = execute(state, side, tape)
                except Unsupported as exc:
                    reason = str(exc)
        returns = None if reason else tuple(alternatives[s].net_r for s in SIDES)
        labels.append(Label(state, returns, reason))
        shortfalls += sum(bool(o.protective_capacity_shortfall) for o in alternatives.values())
        if emit and not model:
            emit("training_label", labels[-1])
        if model:
            row["state"] = asdict(state)
            row["alternatives"] = {s: detail(o) for s, o in alternatives.items()}
            if reason:
                row["unsupported"] = reason
            else:
                values = {-1: returns[0], 0: 0.0, 1: returns[1]}
                row.update(
                    returns=returns,
                    best=max(values.values()),
                    value={k: values[v] for k, v in choices.items()},
                )
            for key, book in books.items():
                book.step(state, choices[key], tape, reason)
            if emit:
                emit("decision", row)
                # Comparisons need only scores, grouping, action returns and the OI mask.
                del row["alternatives"]
                row["state"] = {"oi": state.oi}

    reports = {k: b.report(first, end) for k, b in books.items()}
    return dict(
        identity=IDENTITY,
        generator_kind=GENERATOR_KIND,
        asset=asset,
        calendar=calendar,
        scenario=asdict(path),
        missing_r=missing_r,
        protective_shortfalls=shortfalls,
        folds=folds,
        gaps=gaps,
        excluded=[asdict(l) for l in labels if l.reason],
        rows=rows,
        coverage={
            "eligible": len(labels),
            "missing_oi": sum(l.state.oi is None for l in labels),
            "gaps": dict(Counter(gaps.values())),
        },
        **comparisons(rows),
        accounts=reports,
        learned_lift_usdt={
            k: reports["learned"]["nav"] - report["nav"]
            for k, report in reports.items()
            if "nav" in reports["learned"] and "nav" in report
        },
    )
