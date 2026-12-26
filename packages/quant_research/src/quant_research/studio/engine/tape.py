"""Immutable release and execution indexes for the canonical replay."""

from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import cache
from types import MappingProxyType
from typing import Any

import numpy as np
import pandas as pd

from ...step4.dev_loader import DEV_CUTOFF_MS, HoldoutBoundaryError
from ...step4.universe import assert_dev_24_symbol

FIVE_MIN_MS = 300_000


def _index_raw_5m_table(
    df: pd.DataFrame, *, label: str
) -> tuple[pd.DataFrame, _Indexed5mSeries, list[tuple[int, str]]]:
    """Validate strict < W and raw clock consistency on 5m table, indexing exact open_ms -> row."""
    if df.empty:
        return df.copy(), _Indexed5mSeries(df, []), []
    required = {"open_ms", "open", "high", "low", "close"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(
            f"{label} missing required columns (no synthetic extrema): {sorted(missing)}"
        )
    work = df.copy(deep=False)
    if work["open_ms"].dtype != np.int64:
        work["open_ms"] = work["open_ms"].astype("int64")
    if "close_ms" not in work.columns:
        work["close_ms"] = work["open_ms"] + FIVE_MIN_MS
    elif work["close_ms"].dtype != np.int64:
        work["close_ms"] = pd.to_numeric(work["close_ms"], errors="raise").astype("int64")
    if "available_ms" not in work.columns:
        work["available_ms"] = work["close_ms"]
    elif work["available_ms"].dtype != np.int64:
        work["available_ms"] = pd.to_numeric(work["available_ms"], errors="raise").astype("int64")

    opens_np = work["open_ms"].to_numpy(dtype=np.int64, copy=False)
    avail_np = work["available_ms"].to_numpy(dtype=np.int64, copy=False)
    if bool((opens_np >= DEV_CUTOFF_MS).any()):
        raise HoldoutBoundaryError(f"{label} has open_ms >= W={DEV_CUTOFF_MS}")
    if bool((avail_np >= DEV_CUTOFF_MS).any()):
        raise HoldoutBoundaryError(
            f"{label} has available_ms >= W={DEV_CUTOFF_MS} (strict < W required)"
        )

    strictly_inc = len(opens_np) <= 1 or bool((opens_np[1:] > opens_np[:-1]).all())
    if not strictly_inc:
        work = work.sort_values(["open_ms", "available_ms"], kind="mergesort").reset_index(
            drop=True
        )
        opens_np = work["open_ms"].to_numpy(dtype=np.int64, copy=False)
        avail_np = work["available_ms"].to_numpy(dtype=np.int64, copy=False)
    elif not (
        isinstance(work.index, pd.RangeIndex)
        and work.index.start == 0
        and work.index.step == 1
    ):
        work = work.reset_index(drop=True)

    closes_np = work["close_ms"].to_numpy(dtype=np.int64, copy=False)
    # Validate raw bar clock consistency: exact 5m grid, close_ms == open_ms + 5m, available_ms >= close_ms.
    bad_grid = (opens_np % FIVE_MIN_MS) != 0
    bad_span = closes_np != (opens_np + FIVE_MIN_MS)
    bad_avail = avail_np < closes_np
    bad_clock = bad_grid | bad_span | bad_avail
    work["_clock_valid"] = ~bad_clock

    anomalies: list[tuple[int, str]] = []
    if bool(bad_clock.any()):
        for idx_bad in np.flatnonzero(bad_clock).tolist():
            oms = int(opens_np[idx_bad])
            cms = int(closes_np[idx_bad])
            ams = int(avail_np[idx_bad])
            anomalies.append(
                (
                    oms,
                    f"{label} malformed raw bar clock open_ms={oms} close_ms={cms} available_ms={ams}",
                )
            )

    # Flag duplicate open_ms rows so they cannot silently pass as clean slots.
    if strictly_inc:
        dup_mask = np.zeros(len(opens_np), dtype=bool)
    else:
        adj_eq = opens_np[1:] == opens_np[:-1]
        dup_mask = np.zeros(len(opens_np), dtype=bool)
        if bool(adj_eq.any()):
            dup_mask[:-1] |= adj_eq
            dup_mask[1:] |= adj_eq
    return work, _Indexed5mSeries(work, dup_mask, strictly_increasing_opens=strictly_inc), anomalies


class _Indexed5mSeries:
    """Dense grid offset -> first source row. Irregular clocks use a sparse fallback."""

    def __init__(self, frame, duplicates=None, *, strictly_increasing_opens: bool = False):
        self.columns = {}
        mv_cols: list[tuple[str, Any, bool]] = []
        for name, column in frame.items():
            raw_arr = column.to_numpy(copy=False)
            values = (raw_arr if raw_arr.flags.c_contiguous else np.ascontiguousarray(raw_arr)).view()
            values.flags.writeable = False
            self.columns[name] = values
            if values.dtype.kind in ("i", "u", "f", "b"):
                mv_cols.append((name, memoryview(values), True))
            else:
                mv_cols.append((name, values, False))
        dup_arr = np.asarray(duplicates, dtype=bool)
        dup_arr.flags.writeable = False
        self.columns["_is_duplicate"] = dup_arr
        mv_cols.append(("_is_duplicate", memoryview(dup_arr), True))
        self.columns = MappingProxyType(self.columns)
        self._mv_cols = tuple(mv_cols)
        self.offset = 0
        self.rows = None
        self._rows_mv = None
        self._rows_len = 0
        self.sparse = {}
        self._open = self._high = self._low = self._close = None
        self._open_mv = self._high_mv = self._low_mv = self._close_mv = None
        self._mark_index_ready = False
        self._all_mark_extrema_valid = False
        self._mark_extrema_valid = None
        self._mark_extrema_valid_mv = None
        self._all_scan_valid = False
        self._scan_stops: list[int] | None = None
        self._scan_bad_slots: frozenset[int] = frozenset()
        self._scan_run = None
        self._scan_run_mv = None
        self._fast_price = False
        self._first_time: int | None = None
        self._n_times = 0
        if frame.empty:
            self.times = np.empty(0, dtype=np.int64)
            self._mark_index_ready = True
            return

        opens = self.columns["open_ms"]
        self.offset = int(opens[0])
        span = (int(opens[-1]) - self.offset) // FIVE_MIN_MS + 1
        if span <= 4 * len(opens) and not (opens % FIVE_MIN_MS).any():
            if strictly_increasing_opens and span == len(opens):
                self.rows = np.arange(span, dtype=np.int32)
            else:
                self.rows = np.full(span, -1, dtype=np.int32)
                if strictly_increasing_opens:
                    first = np.arange(len(opens), dtype=np.int32)
                else:
                    first_mask = np.empty(len(opens), dtype=bool)
                    first_mask[0] = True
                    first_mask[1:] = opens[1:] != opens[:-1]
                    first = np.flatnonzero(first_mask)
                self.rows[(opens[first] - self.offset) // FIVE_MIN_MS] = first
            self.rows.flags.writeable = False
            self._rows_mv = memoryview(self.rows)
            self._rows_len = span
        else:
            for i, t in enumerate(opens):
                self.sparse.setdefault(int(t), i)

        # Share zero-copy float64 OHLC views with self.columns (no extra buffers when already float64).
        if all(k in self.columns for k in ("open", "high", "low", "close")):
            op = self.columns["open"]
            hi = self.columns["high"]
            lo = self.columns["low"]
            cl = self.columns["close"]
            if op.dtype != np.float64:
                op = np.ascontiguousarray(op, dtype=np.float64)
                op.flags.writeable = False
            if hi.dtype != np.float64:
                hi = np.ascontiguousarray(hi, dtype=np.float64)
                hi.flags.writeable = False
            if lo.dtype != np.float64:
                lo = np.ascontiguousarray(lo, dtype=np.float64)
                lo.flags.writeable = False
            if cl.dtype != np.float64:
                cl = np.ascontiguousarray(cl, dtype=np.float64)
                cl.flags.writeable = False
            self._open, self._high, self._low, self._close = op, hi, lo, cl
            self._open_mv = memoryview(op)
            self._high_mv = memoryview(hi)
            self._low_mv = memoryview(lo)
            self._close_mv = memoryview(cl)

        all_clock_ok = bool(self.columns["_clock_valid"].all())
        avail = self.columns["available_ms"]
        avail_mono = len(avail) <= 1 or bool((avail[1:] >= avail[:-1]).all())
        if all_clock_ok and avail_mono:
            self.times = avail
            self.latest = range(len(self.times))
            self._n_times = len(self.times)
            self._first_time = int(self.times[0]) if self._n_times else None
            has_dups = False if strictly_increasing_opens else bool(dup_arr.any())
            self._fast_price = (
                self.rows is not None
                and self._close_mv is not None
                and not has_dups
                and bool((self.times == opens + FIVE_MIN_MS).all())
            )
            return
        valid = np.flatnonzero(self.columns["_clock_valid"])
        release = avail[valid]
        order = release.argsort(kind="stable")
        self.times = release[order]
        # R2 selects the last visible row in open order, even with delayed publications.
        self.latest = np.maximum.accumulate(valid[order])
        self.times.flags.writeable = self.latest.flags.writeable = False
        self._n_times = len(self.times)
        self._first_time = int(self.times[0]) if self._n_times else None

    def _ensure_mark_index(self) -> None:
        """Lazily build compact mark-extrema & contiguous-scan validity indexes (mark series only)."""
        self._mark_index_ready = True
        op, hi, lo, cl = self._open, self._high, self._low, self._close
        avail = self.columns.get("available_ms")
        if op is None or avail is None:
            return
        dup_arr = self.columns["_is_duplicate"]
        clock_ok = self.columns["_clock_valid"]
        min_oc = np.minimum(op, cl)
        max_oc = np.maximum(op, cl)
        valid_ext = (
            (~dup_arr)
            & clock_ok
            & (avail < DEV_CUTOFF_MS)
            & np.isfinite(op)
            & (op > 0.0)
            & np.isfinite(hi)
            & (hi > 0.0)
            & np.isfinite(lo)
            & (lo > 0.0)
            & np.isfinite(cl)
            & (cl > 0.0)
            & (hi >= max_oc - 1e-12)
            & (lo <= min_oc + 1e-12)
            & (hi >= lo - 1e-12)
        )
        if bool(valid_ext.all()):
            self._all_mark_extrema_valid = True
        else:
            valid_ext.flags.writeable = False
            self._mark_extrema_valid = valid_ext
            self._mark_extrema_valid_mv = memoryview(valid_ext)

        r = self.rows
        if r is not None:
            span = self._rows_len
            row_ok = (
                (~dup_arr)
                & clock_ok
                & np.isfinite(hi)
                & (lo > 0.0)
                & (lo <= min_oc)
                & (hi >= max_oc)
            )
            slot_ok = (r >= 0) & row_ok[np.maximum(r, 0)]
            if bool(slot_ok.all()) and (span <= 1 or bool((r[1:] == r[:-1] + 1).all())):
                self._all_scan_valid = True
            else:
                is_stop = np.empty(span + 1, dtype=bool)
                is_stop[0] = False
                is_stop[span] = True
                if span > 1:
                    is_stop[1:span] = (~slot_ok[1:]) | (r[1:] != r[:-1] + 1)
                stop_idx = np.flatnonzero(is_stop)
                if len(stop_idx) <= 4096:
                    self._scan_stops = stop_idx.tolist()
                    self._scan_bad_slots = frozenset(np.flatnonzero(~slot_ok).tolist())
                else:
                    grid_pos = np.arange(span, dtype=np.int32)
                    next_stop = stop_idx[np.searchsorted(stop_idx, grid_pos, side="right")]
                    scan_run = np.where(slot_ok, next_stop - grid_pos, 0).astype(np.int32)
                    scan_run.flags.writeable = False
                    self._scan_run = scan_run
                    self._scan_run_mv = memoryview(scan_run)

    def scan_slice_start(self, a: int, n: int) -> int:
        """Return contiguous row start index if dense slots [a, a + n) are all scan-valid, else -1."""
        if not self._mark_index_ready:
            self._ensure_mark_index()
        rows_mv = self._rows_mv
        if rows_mv is None or a < 0 or a + n > self._rows_len:
            return -1
        if self._all_scan_valid:
            return rows_mv[a]
        stops = self._scan_stops
        if stops is not None:
            if a in self._scan_bad_slots:
                return -1
            nxt = stops[bisect_right(stops, a)]
            return rows_mv[a] if (nxt - a) >= n else -1
        if self._scan_run_mv is not None:
            return rows_mv[a] if self._scan_run_mv[a] >= n else -1
        return -1

    def get(self, t):
        rows_mv = self._rows_mv
        if rows_mv is None:
            i = self.sparse.get(t, -1)
        else:
            diff = t - self.offset
            if diff < 0 or diff % FIVE_MIN_MS:
                return None
            k = diff // FIVE_MIN_MS
            if k >= self._rows_len:
                return None
            i = rows_mv[k]
        if i < 0:
            return None
        out = {}
        for key, col, is_mv in self._mv_cols:
            if is_mv:
                out[key] = col[i]
            else:
                v = col[i]
                out[key] = v.item() if isinstance(v, np.generic) else v
        return out

    def mark_ohlc_if_valid(self, t: int) -> tuple[float, float, float, float] | None:
        """Return (open, high, low, close) if t has a valid non-duplicate mark bar, else None."""
        if not self._mark_index_ready:
            self._ensure_mark_index()
        rows_mv = self._rows_mv
        if rows_mv is None:
            i = self.sparse.get(t, -1)
        else:
            diff = t - self.offset
            if diff < 0 or diff % FIVE_MIN_MS:
                return None
            k = diff // FIVE_MIN_MS
            if k >= self._rows_len:
                return None
            i = rows_mv[k]
        if i < 0:
            return None
        if not self._all_mark_extrema_valid:
            mv = self._mark_extrema_valid_mv
            if mv is None or not mv[i]:
                return None
        return (self._open_mv[i], self._high_mv[i], self._low_mv[i], self._close_mv[i])

    def ready(self, t):
        ft = self._first_time
        return ft is not None and ft <= t

    def price(self, t):
        if self._fast_price:
            diff = t - FIVE_MIN_MS - self.offset
            if diff < 0:
                return None
            k = diff // FIVE_MIN_MS
            if k >= self._rows_len:
                row = self._n_times - 1
            else:
                row = self._rows_mv[k]
                if row < 0:
                    idx = int(self.times.searchsorted(t, side="right"))
                    if not idx:
                        return None
                    row = idx - 1
            px = self._close_mv[row]
            return px if math.isfinite(px) and px > 0.0 else None
        k = int(self.times.searchsorted(t, side="right"))
        if k:
            px = float(self.columns["close"][self.latest[k - 1]])
            if math.isfinite(px) and px > 0:
                return px
        return None


@dataclass(frozen=True, slots=True)
class PreparedMarketTape:
    """Owned snapshot. Reuse the original, unchanged DataFrames across arms.

    Identity is checked per symbol without reading rows. Copies (even equal ones)
    require a new tape. In-place changes never refresh an existing snapshot.
    """

    _sources: tuple
    _mismatches: frozenset
    _tables: Mapping
    _frame: Callable
    _risk_sink: Callable | None = None

    def _check(self, perp, mark):
        for expected, actual in zip(self._sources, (perp, mark), strict=True):
            if len(expected) != len(actual) or any(
                actual.get(k) is not v for k, v in expected.items()
            ):
                raise ValueError(
                    "prepared tape requires original source frames; prepare a new tape for copies"
                )


class _VisibleBars:
    """Release-ordered prefix index. Restore source order only for delayed rows."""

    def __init__(self, df, raw):
        self.frame = df
        self.raw = raw
        if df.empty:
            return
        valid = df["_clock_valid" if raw else "bar_valid"].to_numpy(dtype=bool)
        rows = np.flatnonzero(valid)
        times = np.maximum(df.close_ms.to_numpy()[rows], df.available_ms.to_numpy()[rows])
        self.ordered = bool(np.all(times[1:] >= times[:-1]))
        if not self.ordered:
            order = times.argsort(kind="stable")
            times, rows = times[order], rows[order]
        self.times = times
        self.rows = None if self.ordered and len(rows) == len(df) else rows

    def visible(self, t):
        if self.frame.empty:
            return self.frame.copy()
        stop = self.times.searchsorted(t, side="right")
        if self.rows is None:
            sub = self.frame.iloc[:stop]
        else:
            rows = self.rows[:stop]
            sub = self.frame.iloc[rows if self.ordered else np.sort(rows, kind="stable")]
        if self.raw:
            sub = sub.drop(columns="_clock_valid")
        hidden = [c for c in sub if c.startswith(("next_5m_", "fill_", "executed_", "post_fill_"))]
        return sub.drop(columns=hidden).copy()


def prepare_market_tape(*, raw_5m_perp_by_symbol, raw_5m_mark_by_symbol):
    tables = {}
    mismatches = set()
    for kind, source in (("perp", raw_5m_perp_by_symbol), ("mark", raw_5m_mark_by_symbol)):
        for sym in source:
            assert_dev_24_symbol(sym)
        for sym in raw_5m_perp_by_symbol:
            raw = source.get(sym)
            if (
                raw is not None
                and "symbol" in raw
                and raw.symbol.dropna().astype(str).ne(sym).any()
            ):
                mismatches.add((kind, sym))
            tables[kind, sym] = _index_raw_5m_table(
                source.get(sym, pd.DataFrame()), label=f"{kind}_5m[{sym}]"
            )

    @cache
    def frame(sym, fr):
        df = tables["perp", sym][0]
        if fr is not None:
            from ...step4.lanes.common.eval_harness import build_causal_bars_v2

            df = build_causal_bars_v2(df, target_frame=fr)
        return _VisibleBars(df, fr is None)

    return PreparedMarketTape(
        tuple(
            MappingProxyType(dict(src)) for src in (raw_5m_perp_by_symbol, raw_5m_mark_by_symbol)
        ),
        frozenset(mismatches),
        MappingProxyType(tables),
        frame,
    )
