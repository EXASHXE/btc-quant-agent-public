"""Guarded constant-inventory intervals. No side effects before every guard passes."""

import sys

import numpy as np
import pandas as pd

STEP = 300_000
HOUR = 12 * STEP


def boundaries(grid, actions, ledgers, config, decisions, rules, ceilings):
    if not grid:
        return []
    # Each event slot runs the scalar stepper. Decisions observe the preceding close.
    stops = set(actions)
    stops.add(grid[-1])
    for ledger in ledgers.values():
        for t in ledger.times:
            for ts in (int(t), int(t) + config.funding_boundary_shift_ms):
                stops.add(ts // STEP * STEP)
    for group in rules._by_symbol.values():
        for rule in group:
            for t in (rule.effective_start_ms, rule.effective_end_ms, rule.published_ms):
                stops.add(t // STEP * STEP)
    stops.update(t // STEP * STEP for t in ceilings if t is not None)
    if decisions is None:
        clock = config.decision_clock_ms
        decisions = range(-(-grid[0] // clock) * clock, grid[-1] + STEP, clock) if clock > 0 else ()
    stops.update(int(t) - STEP for t in decisions)
    day = 24 * HOUR
    stops.update(range((grid[0] // day + 1) * day - STEP, grid[-1], day))
    return sorted((t - grid[0]) // STEP for t in stops if t in grid)


def scan(start, n, positions, marks, margins, funding, cash, reserve, peak, capital, ceilings):
    """Return contiguous risk columns or None to replay the entire interval exactly."""
    end = start + n * STEP
    opened, adverse, closed, gross_open, gross_bad, res_open, res_bad, im, mm = np.zeros((9, n))
    correction = np.zeros(n)
    last = {}
    for sym, p in positions.items():
        if abs(p.qty) <= 1e-12:
            continue
        sched = margins.get(sym)
        ledger = funding.get(sym)
        index = marks.get(sym)
        if (
            p.quarantined_unpriceable
            or p.spell_start_ms is None
            or (ceilings[sym] is not None and end >= ceilings[sym])
            or sched is None
            or sched.symbol != sym
            or not sched.is_effective_at(start)
            or not sched.is_effective_at(end - 1)
            or index is None
            or index.rows is None
            or ledger is None
            or not ledger.validate_exposure_interval(p.spell_start_ms, end - 1)[0]
        ):
            return None
        a = (start - index.offset) // STEP
        if a < 0 or a + n > len(index.rows):
            return None
        rows = index.rows[a : a + n]
        i = int(rows[0])
        if i < 0 or int(rows[-1]) != i + n - 1 or (rows < 0).any():
            return None
        c = index.columns
        sl = slice(i, i + n)
        if c["_is_duplicate"][sl].any() or not c["_clock_valid"][sl].all():
            return None
        op, high, low, close = (
            np.asarray(c[k][sl], dtype="float64") for k in ("open", "high", "low", "close")
        )
        if not (
            np.isfinite(high)
            & (low > 0)
            & (low <= np.minimum(op, close))
            & (high >= np.maximum(op, close))
        ).all():
            return None
        q = p.qty * p.multiplier
        upper = abs(q) * high
        # Only the lowest bracket is certified by this shortcut.
        tier = sched.tiers[0]
        if upper.max() >= tier.max_notional_usdt:
            return None
        bad = low if q > 0 else high
        opened += q * (op - p.avg_entry_price)
        adverse += q * (bad - p.avg_entry_price)
        # Match CPython 3.12+ sum() used by the scalar close MTM.
        term = q * (close - p.avg_entry_price)
        total = closed + term
        if sys.version_info >= (3, 12):
            correction += np.where(
                np.abs(closed) >= np.abs(term), (closed - total) + term, (term - total) + closed
            )
        closed = total
        gross_open += abs(q) * op
        gross_bad += abs(q) * bad
        res_open += abs(q) * op * (reserve / 10000.0)
        res_bad += abs(q) * bad * (reserve / 10000.0)
        im += upper * tier.init_margin_rate
        mm += np.maximum(0.0, upper * tier.maint_margin_rate - tier.maint_amount_usdt)
        last[sym] = float(close[-1])
    opened += cash
    adverse += cash
    closed += correction
    closed += cash
    eq = np.minimum(opened, adverse)
    gap, bad_hr = opened - (mm + res_open), adverse - (mm + res_bad)
    hr = np.minimum(gap, bad_hr)
    if not (
        np.isfinite(hr) & (hr > 0.01 * capital) & (eq > im + np.maximum(res_open, res_bad))
    ).all():
        return None
    worst = gap <= bad_hr
    lev = np.maximum(gross_open / np.maximum(opened, 1e-9), gross_bad / np.maximum(adverse, 1e-9))
    peaks = np.maximum.accumulate(np.maximum(peak, closed))
    dd = np.maximum(0.0, peaks - eq)
    axis = np.arange(start, end, STEP)
    labels = (
        np.where(worst, "pre_fill_open_gap", "post_fill_simultaneous_adverse") if last else "flat"
    )
    return (
        axis,
        axis + STEP,
        cash,
        closed,
        eq,
        im,
        mm,
        np.where(worst, res_open, res_bad),
        hr,
        lev,
        dd,
        dd / capital,
        labels,
        False,
    ), last


class RiskLog:
    """Compatibility mode retains columns. Streaming mode flushes bounded chunks per arm."""

    def __init__(self, size, account, sink):
        self.sink, self.account = sink, account
        self.capacity = 8192 if sink is not None else size
        self.used = 0
        self.data = {}
        self.scanned = 0

    def append(self, row):
        if not self.data:
            self.data = {
                k: np.empty(self.capacity, dtype=object if isinstance(v, str) else type(v))
                for k, v in row.items()
            }
        for key, v in row.items():
            self.data[key][self.used] = v
        self.used += 1
        if self.sink is not None and self.used == self.capacity:
            self.flush()

    def extend(self, columns):
        n = len(columns[0])
        if self.used + n > self.capacity:
            self.flush()
        for dest, src in zip(self.data.values(), columns, strict=True):
            dest[self.used : self.used + n] = src
        self.used += n
        self.scanned += n
        if self.sink is not None and self.used == self.capacity:
            self.flush()

    def flush(self):
        frame = pd.DataFrame({k: v[: self.used] for k, v in self.data.items()}, copy=False)
        if self.sink is None:
            return frame
        if self.used:
            self.sink(self.account, frame)
        self.used = 0
        return frame.iloc[:0].copy()
