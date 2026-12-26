"""Guarded constant-inventory intervals. No side effects before every guard passes."""

import math
import sys

import numpy as np
import pandas as pd

STEP = 300_000
HOUR = 12 * STEP

_RISK_SCHEMA = (
    ("open_ms", np.int64),
    ("close_ms", np.int64),
    ("cash_usdt", np.float64),
    ("close_equity_usdt", np.float64),
    ("min_equity_usdt", np.float64),
    ("init_margin_usdt", np.float64),
    ("maint_margin_usdt", np.float64),
    ("close_reserve_usdt", np.float64),
    ("maint_headroom_usdt", np.float64),
    ("leverage", np.float64),
    ("adverse_dd_usdt", np.float64),
    ("adverse_dd_pct", np.float64),
    ("worst_risk_state", object),
    ("missing_extrema", np.bool_),
)


def boundaries(grid, actions, ledgers, config, decisions, rules, ceilings):
    if not grid:
        return []
    # Each event slot runs the scalar stepper. Decisions observe the preceding close.
    stops = set(actions)
    stops.add(grid[-1])
    shift = int(config.funding_boundary_shift_ms)
    for ledger in ledgers.values():
        times = ledger.times
        if len(times):
            stops.update(((times // STEP) * STEP).tolist())
            if shift:
                stops.update((((times + shift) // STEP) * STEP).tolist())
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
    g0 = grid[0]
    return sorted((t - g0) // STEP for t in stops if t in grid)


_LBL_OPEN = "pre_fill_open_gap"
_LBL_BAD = "post_fill_simultaneous_adverse"
_LBL_OPEN_OBJ = np.array(_LBL_OPEN, dtype=object)
_LBL_BAD_OBJ = np.array(_LBL_BAD, dtype=object)
_AXIS_STEP_OFF = np.arange(8192, dtype=np.int64) * STEP


def _scan_core(start, n, positions, marks, margins, funding, cash, reserve, peak, capital, ceilings):
    """Core vectorized constant-inventory scan returning columns, last marks, and scalar stats."""
    end = start + n * STEP
    end_m1 = end - 1
    active = []
    for sym, p in positions.items():
        if abs(p.qty) > 1e-12:
            active.append((sym, p))

    if not active:
        if not (math.isfinite(cash) and cash > 0.01 * capital and cash > 0.0):
            return None
        pk = max(peak, cash)
        dd_v = max(pk - cash, 0.0)
        return (None, {}, cash, cash, cash, 0.0, 0.0, dd_v, True)

    res_rate = reserve / 10000.0
    last = {}
    opened = adverse = closed = gross_open = gross_bad = res_open = res_bad = im = mm = None
    correction = None
    use_kahan = sys.version_info >= (3, 12) and len(active) > 1

    for idx_pos, (sym, p) in enumerate(active):
        sched = margins.get(sym)
        ledger = funding.get(sym)
        index = marks.get(sym)
        ceil = ceilings[sym]
        if (
            p.quarantined_unpriceable
            or p.spell_start_ms is None
            or (ceil is not None and end >= ceil)
            or sched is None
            or sched.symbol != sym
            or not (
                sched.effective_start_ms <= start < sched.effective_end_ms
                and sched.effective_start_ms <= end_m1 < sched.effective_end_ms
            )
            or index is None
            or index.rows is None
            or ledger is None
            or not ledger.validate_exposure_interval(p.spell_start_ms, end_m1)[0]
        ):
            return None
        a = (start - index.offset) // STEP
        scan_slice_start = getattr(index, "scan_slice_start", None)
        if scan_slice_start is not None:
            i = scan_slice_start(a, n)
            if i < 0:
                return None
            sl = slice(i, i + n)
            op = index._open[sl]
            high = index._high[sl]
            low = index._low[sl]
            close = index._close[sl]
        else:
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
        abs_q = abs(q)
        upper = abs_q * high
        # Only the lowest bracket is certified by this shortcut.
        tier = sched.tiers[0]
        if float(upper.max()) >= tier.max_notional_usdt:
            return None
        bad = low if q > 0.0 else high
        avg = p.avg_entry_price
        go = abs_q * op
        gb = abs_q * bad
        im_s = upper * tier.init_margin_rate
        if tier.maint_amount_usdt == 0.0:
            mm_s = upper * tier.maint_margin_rate
        else:
            mm_s = np.maximum(0.0, upper * tier.maint_margin_rate - tier.maint_amount_usdt)

        if idx_pos == 0:
            opened = q * (op - avg)
            adverse = q * (bad - avg)
            closed = q * (close - avg)
            gross_open = go
            gross_bad = gb
            res_open = go * res_rate
            res_bad = gb * res_rate
            im = im_s
            mm = mm_s
            if use_kahan:
                correction = np.zeros(n, dtype=np.float64)
        else:
            opened += q * (op - avg)
            adverse += q * (bad - avg)
            # Match CPython 3.12+ sum() used by the scalar close MTM.
            term = q * (close - avg)
            total = closed + term
            if use_kahan:
                correction += np.where(
                    np.abs(closed) >= np.abs(term),
                    (closed - total) + term,
                    (term - total) + closed,
                )
            closed = total
            gross_open += go
            gross_bad += gb
            res_open += go * res_rate
            res_bad += gb * res_rate
            im += im_s
            mm += mm_s
        last[sym] = float(close[-1])

    opened += cash
    adverse += cash
    if correction is not None:
        closed += correction
    closed += cash
    eq = np.minimum(opened, adverse)
    gap = opened - (mm + res_open)
    bad_hr = adverse - (mm + res_bad)
    hr = np.minimum(gap, bad_hr)

    hr_min = float(hr.min())
    eq_min = float(eq.min())
    im_max = float(im.max())
    if not (math.isfinite(hr_min) and hr_min > 0.01 * capital and math.isfinite(float(hr.max()))):
        return None
    ro_max = float(res_open.max())
    rb_max = float(res_bad.max())
    if eq_min <= im_max + max(ro_max, rb_max) and not bool(
        (eq > im + np.maximum(res_open, res_bad)).all()
    ):
        return None

    worst = gap <= bad_hr
    # Since hr_min > 0.01 * capital > 0 and mm, res >= 0, both opened and adverse are > 1e-9.
    if eq_min > 1e-9:
        lev = np.maximum(gross_open / opened, gross_bad / adverse)
    else:
        lev = np.maximum(
            gross_open / np.maximum(opened, 1e-9), gross_bad / np.maximum(adverse, 1e-9)
        )

    cl_max = float(closed.max())
    if cl_max <= peak:
        dd = peak - eq
        if float(dd.min()) < 0.0:
            np.maximum(0.0, dd, out=dd)
    else:
        peaks = np.maximum.accumulate(np.maximum(peak, closed))
        dd = np.maximum(0.0, peaks - eq)

    if not bool(worst.any()):
        res_out = res_bad
        labels = _LBL_BAD
    elif bool(worst.all()):
        res_out = res_open
        labels = _LBL_OPEN
    else:
        res_out = np.where(worst, res_open, res_bad)
        labels = np.where(worst, _LBL_OPEN_OBJ, _LBL_BAD_OBJ)

    return (
        (closed, eq, im, mm, res_out, hr, lev, dd, labels),
        last,
        cl_max,
        eq_min,
        hr_min,
        im_max,
        float(lev.max()),
        float(dd.max()),
        False,
    )


def scan(start, n, positions, marks, margins, funding, cash, reserve, peak, capital, ceilings):
    """Return contiguous risk columns or None to replay the entire interval exactly."""
    res = _scan_core(
        start, n, positions, marks, margins, funding, cash, reserve, peak, capital, ceilings
    )
    if res is None:
        return None
    arrays, last, _cl_max, _eq_min, _hr_min, _im_max, _lev_max, dd_max, is_flat = res
    end = start + n * STEP
    axis = start + _AXIS_STEP_OFF[:n] if n <= len(_AXIS_STEP_OFF) else np.arange(start, end, STEP, dtype=np.int64)
    if is_flat:
        eq = np.full(n, cash, dtype=np.float64)
        zeros = np.zeros(n, dtype=np.float64)
        dd = np.full(n, dd_max, dtype=np.float64)
        return (
            axis,
            axis + STEP,
            cash,
            eq,
            eq,
            zeros,
            zeros,
            zeros,
            eq,
            zeros,
            dd,
            dd / capital,
            "flat",
            False,
        ), last
    closed, eq, im, mm, res_out, hr, lev, dd, labels = arrays
    if isinstance(labels, str):
        labels = np.full(n, labels, dtype=object)
    return (
        axis,
        axis + STEP,
        cash,
        closed,
        eq,
        im,
        mm,
        res_out,
        hr,
        lev,
        dd,
        dd / capital,
        labels,
        False,
    ), last


def scan_into_log(
    start, n, positions, marks, margins, funding, cash, reserve, peak, capital, ceilings, risk_log
):
    """Guarded constant-inventory scan writing directly into RiskLog with zero side effects on abort.

    Returns (last_marks, max_eq, min_low, min_hr, max_im, max_lev, max_dd, hourly_points)
    or None if any guard fails.
    """
    res = _scan_core(
        start, n, positions, marks, margins, funding, cash, reserve, peak, capital, ceilings
    )
    if res is None:
        return None
    arrays, last, cl_max, eq_min, hr_min, im_max, lev_max, dd_max, is_flat = res
    start_end = start + STEP
    rem = start_end % HOUR
    first_k = 0 if rem == 0 else (HOUR - rem) // STEP

    if not risk_log.data:
        risk_log._init_schema()
    if risk_log.used + n > risk_log.capacity:
        risk_log._flush_intermediate()
    u = risk_log.used
    u2 = u + n
    c = risk_log._cols
    end = start + n * STEP
    if n <= len(_AXIS_STEP_OFF):
        off = _AXIS_STEP_OFF[:n]
        np.add(start, off, out=c[0][u:u2])
        np.add(start_end, off, out=c[1][u:u2])
    else:
        axis = np.arange(start, end, STEP, dtype=np.int64)
        c[0][u:u2] = axis
        c[1][u:u2] = axis + STEP
    c[2][u:u2] = cash

    if is_flat:
        c[3][u:u2] = cash
        c[4][u:u2] = cash
        c[5][u:u2] = 0.0
        c[6][u:u2] = 0.0
        c[7][u:u2] = 0.0
        c[8][u:u2] = cash
        c[9][u:u2] = 0.0
        c[10][u:u2] = dd_max
        c[11][u:u2] = dd_max / capital
        c[12][u:u2] = "flat"
        c[13][u:u2] = False
        hourly = [
            (start_end + k * STEP, cash, cash, cash, 0.0) for k in range(first_k, n, 12)
        ]
    else:
        closed, eq, im, mm, res_out, hr, lev, dd, labels = arrays
        c[3][u:u2] = closed
        c[4][u:u2] = eq
        c[5][u:u2] = im
        c[6][u:u2] = mm
        c[7][u:u2] = res_out
        c[8][u:u2] = hr
        c[9][u:u2] = lev
        c[10][u:u2] = dd
        np.divide(dd, capital, out=c[11][u:u2])
        c[12][u:u2] = labels
        c[13][u:u2] = False
        hourly = [
            (
                start_end + k * STEP,
                float(closed[k]),
                float(eq[k]),
                float(hr[k]),
                float(lev[k]),
            )
            for k in range(first_k, n, 12)
        ]

    risk_log.used = u2
    risk_log.scanned += n
    if risk_log.sink is not None and risk_log.used == risk_log.capacity:
        risk_log._flush_intermediate()
    return last, cl_max, eq_min, hr_min, im_max, lev_max, dd_max, hourly


class RiskLog:
    """Compatibility mode retains columns. Streaming mode flushes bounded chunks per arm."""

    def __init__(self, size, account, sink):
        self.sink, self.account = sink, account
        self.capacity = 8192 if sink is not None else size
        self.used = 0
        self.data = {}
        self._cols = ()
        self._mvs = ()
        self.scanned = 0

    def _init_schema(self):
        cap = self.capacity
        self.data = {k: np.empty(cap, dtype=dt) for k, dt in _RISK_SCHEMA}
        self._cols = tuple(self.data.values())
        self._mvs = tuple(a if a.dtype == object else memoryview(a) for a in self._cols)

    def append(self, row):
        if not self.data:
            self.data = {
                k: np.empty(self.capacity, dtype=object if isinstance(v, str) else type(v))
                for k, v in row.items()
            }
            self._cols = tuple(self.data.values())
            self._mvs = tuple(a if a.dtype == object else memoryview(a) for a in self._cols)
        u = self.used
        for key, v in row.items():
            self.data[key][u] = v
        self.used = u + 1
        if self.sink is not None and self.used == self.capacity:
            self._flush_intermediate()

    def append_values(
        self,
        open_ms,
        close_ms,
        cash_usdt,
        close_equity_usdt,
        min_equity_usdt,
        init_margin_usdt,
        maint_margin_usdt,
        close_reserve_usdt,
        maint_headroom_usdt,
        leverage,
        adverse_dd_usdt,
        adverse_dd_pct,
        worst_risk_state,
        missing_extrema,
    ):
        if not self.data:
            self._init_schema()
        u = self.used
        c = self._cols
        c[0][u] = open_ms
        c[1][u] = close_ms
        c[2][u] = cash_usdt
        c[3][u] = close_equity_usdt
        c[4][u] = min_equity_usdt
        c[5][u] = init_margin_usdt
        c[6][u] = maint_margin_usdt
        c[7][u] = close_reserve_usdt
        c[8][u] = maint_headroom_usdt
        c[9][u] = leverage
        c[10][u] = adverse_dd_usdt
        c[11][u] = adverse_dd_pct
        c[12][u] = worst_risk_state
        c[13][u] = missing_extrema
        self.used = u + 1
        if self.sink is not None and self.used == self.capacity:
            self._flush_intermediate()

    def extend(self, columns):
        if not self.data:
            self._init_schema()
        n = len(columns[0])
        if self.used + n > self.capacity:
            self._flush_intermediate()
        u = self.used
        u2 = u + n
        for dest, src in zip(self._cols, columns, strict=True):
            dest[u:u2] = src
        self.used = u2
        self.scanned += n
        if self.sink is not None and self.used == self.capacity:
            self._flush_intermediate()

    def _flush_intermediate(self):
        if self.sink is None:
            return
        if self.used:
            consume = getattr(self.sink, "_consume_columns", None)
            if consume is not None:
                consume(self.account, self.data, self.used)
            else:
                self.sink(
                    self.account,
                    pd.DataFrame({k: v[: self.used] for k, v in self.data.items()}, copy=False),
                )
        self.used = 0

    def flush(self):
        if self.sink is None:
            return pd.DataFrame({k: v[: self.used] for k, v in self.data.items()}, copy=False)
        self._flush_intermediate()
        return pd.DataFrame({k: v[:0] for k, v in self.data.items()}, copy=False)
