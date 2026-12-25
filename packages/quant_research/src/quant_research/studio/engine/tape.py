"""Immutable release and execution indexes for the canonical replay."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import cache
from types import MappingProxyType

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
    work["open_ms"] = work["open_ms"].astype("int64")
    if "close_ms" not in work.columns:
        work["close_ms"] = work["open_ms"] + FIVE_MIN_MS
    else:
        work["close_ms"] = pd.to_numeric(work["close_ms"], errors="raise").astype("int64")
    if "available_ms" not in work.columns:
        work["available_ms"] = work["close_ms"]
    else:
        work["available_ms"] = pd.to_numeric(work["available_ms"], errors="raise").astype("int64")

    if bool((work["open_ms"] >= DEV_CUTOFF_MS).any()):
        raise HoldoutBoundaryError(f"{label} has open_ms >= W={DEV_CUTOFF_MS}")
    if bool((work["available_ms"] >= DEV_CUTOFF_MS).any()):
        raise HoldoutBoundaryError(
            f"{label} has available_ms >= W={DEV_CUTOFF_MS} (strict < W required)"
        )

    if not work.open_ms.is_monotonic_increasing or not work.open_ms.is_unique:
        work = work.sort_values(["open_ms", "available_ms"], kind="mergesort")
    work = work.reset_index(drop=True)
    # Validate raw bar clock consistency: exact 5m grid, close_ms == open_ms + 5m, available_ms >= close_ms.
    bad_grid = (work["open_ms"] % FIVE_MIN_MS) != 0
    bad_span = work["close_ms"] != (work["open_ms"] + FIVE_MIN_MS)
    bad_avail = work["available_ms"] < work["close_ms"]
    bad_clock = bad_grid | bad_span | bad_avail
    work["_clock_valid"] = ~bad_clock

    anomalies: list[tuple[int, str]] = []
    if bool(bad_clock.any()):
        for row in work.loc[bad_clock, ["open_ms", "close_ms", "available_ms"]].to_dict(
            orient="records"
        ):
            oms = int(row["open_ms"])
            cms = int(row["close_ms"])
            ams = int(row["available_ms"])
            anomalies.append(
                (
                    oms,
                    f"{label} malformed raw bar clock open_ms={oms} close_ms={cms} available_ms={ams}",
                )
            )

    # Flag duplicate open_ms rows so they cannot silently pass as clean slots.
    dup_mask = work["open_ms"].duplicated(keep=False)
    return work, _Indexed5mSeries(work, dup_mask), anomalies


class _Indexed5mSeries:
    """Dense grid offset -> first source row. Irregular clocks use a sparse fallback."""

    def __init__(self, frame, duplicates=None):
        self.columns = {}
        for name, column in frame.items():
            values = np.ascontiguousarray(column.to_numpy()).view()
            values.flags.writeable = False
            self.columns[name] = values
        self.columns["_is_duplicate"] = np.asarray(duplicates, dtype=bool)
        self.columns["_is_duplicate"].flags.writeable = False
        self.columns = MappingProxyType(self.columns)
        self.offset = 0
        self.rows = None
        self.sparse = {}
        if frame.empty:
            self.times = np.empty(0, dtype=np.int64)
            return
        opens = self.columns["open_ms"]
        self.offset = int(opens[0])
        span = (int(opens[-1]) - self.offset) // FIVE_MIN_MS + 1
        if span <= 4 * len(opens) and not (opens % FIVE_MIN_MS).any():
            self.rows = np.full(span, -1, dtype=np.int32)
            first = np.flatnonzero(~frame.open_ms.duplicated())
            self.rows[(opens[first] - self.offset) // FIVE_MIN_MS] = first
            self.rows.flags.writeable = False
        else:
            for i, t in enumerate(opens):
                self.sparse.setdefault(int(t), i)
        if self.columns["_clock_valid"].all() and frame.available_ms.is_monotonic_increasing:
            self.times = self.columns["available_ms"]
            self.latest = range(len(self.times))
            return
        valid = np.flatnonzero(self.columns["_clock_valid"])
        release = self.columns["available_ms"][valid]
        order = release.argsort(kind="stable")
        self.times = release[order]
        # R2 selects the last visible row in open order, even with delayed publications.
        self.latest = np.maximum.accumulate(valid[order])
        self.times.flags.writeable = self.latest.flags.writeable = False

    def get(self, t):
        if self.rows is None:
            i = self.sparse.get(t, -1)
        else:
            k, remainder = divmod(t - self.offset, FIVE_MIN_MS)
            i = self.rows[k] if not remainder and 0 <= k < len(self.rows) else -1
        if i < 0:
            return None
        return {
            key: a[i].item() if isinstance(a[i], np.generic) else a[i]
            for key, a in self.columns.items()
        }

    def ready(self, t):
        return bool(self.times.size and self.times[0] <= t)

    def price(self, t):
        k = self.times.searchsorted(t, side="right")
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
