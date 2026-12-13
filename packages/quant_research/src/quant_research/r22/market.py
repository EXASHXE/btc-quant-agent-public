"""R22 S1-B causal market-data projection helpers and documented record interface.

This module provides read-only, non-outcome, pre-cutoff projection helpers over
verified local DEV market stores (DATA-03 R2 Parquet and DATA-04 v2 feature store)
as well as pure in-memory streams for synthetic testing and fixture exchange.

Interface contract (S1-A / S1-B boundary):
  - ``MarketRecord`` exposes ``instrument``, ``source``, ``event_time_ms``,
    ``interval_open_ms``, ``interval_close_ms``, ``available_ms``, ``time_unit``,
    ``value``, ``quality`` (``MarketQuality``), and ``provenance``
    (``MarketProvenance``).
  - ``ProjectedStream`` pairs typed pandas columns with ``StreamDiagnostics`` and
    ``MarketProvenance`` and converts cleanly to ``tuple[MarketRecord, ...]``.

No trade outcomes, forward labels, P&L, policy evaluation, or Holdout access are
permitted in this module.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from .._common import FUNDING_GRACE, HOUR, ResearchError, timestamp
from ..ml_data.contracts import (
    CANONICAL_COLUMNS,
    FRAME_MS,
    KLINE_DATASETS,
    DatasetKind,
    DelayedAvailabilityPolicy,
    GapSpan,
    MarketType,
    TimeUnit,
    detect_epoch_unit,
    normalize_dataset_kind,
    normalize_frame,
    normalize_market_type,
    normalize_symbol,
    to_utc_ms,
)
from ..ml_data.joins import JoinCoverage, asof_join_frame
from ..ml_data.readers import _check_safe_path, _period_bounds_ms, research_holdout_start_ms
from ..records import (
    ARCHIVE_FINAL_BAR,
    ARCHIVE_SETTLEMENT_EVENT,
    MODELED_CONSERVATIVE_LAG,
    RECORDED_EVENT_TIME,
    LookaheadError,
)

DEV_START_MS: int = 1_638_316_800_000  # 2021-12-01T00:00:00Z
DEV_CUTOFF_MS: int = research_holdout_start_ms()  # 2026-05-01T00:00:00Z

TermBasis = Literal["VERIFIED_EXCHANGE_SPEC", "PROXY_ASSUMPTION"]
FilterStatus = Literal[
    "NOT_APPLICABLE",
    "UNVERIFIED_PROXY",
    "WITHIN_REFERENCE_FILTER",
    "OFF_REFERENCE_TICK",
]

_NUMERIC_RE = re.compile(r"^[+-]?[0-9]+(?:\.[0-9]+)?$")
_FORBIDDEN_PATH_TOKENS = frozenset({"holdout", "final_holdout", "l3"})
_FORBIDDEN_COLUMN_SUBSTRINGS = (
    "forward_",
    "future_",
    "target_",
    "label",
    "pnl",
    "net_r",
    "outcome",
    "trade_return",
    "policy_",
    "signal_",
)
_PERIOD_DIR_PREFIX = "period="


@dataclass(frozen=True, slots=True)
class MarketProvenance:
    """Immutable provenance attached to every projected stream and market record."""

    source_backend: str
    source_paths: tuple[str, ...]
    availability_basis: str
    source_time_unit: str
    cutoff_ms: int = DEV_CUTOFF_MS
    manifest_sha256: str | None = None
    repair_lineage: tuple[str, ...] = ()
    notes: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "source_paths", tuple(str(p) for p in self.source_paths))
        object.__setattr__(self, "repair_lineage", tuple(str(r) for r in self.repair_lineage))
        object.__setattr__(
            self,
            "notes",
            MappingProxyType({str(k): str(v) for k, v in self.notes.items()}),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "source_backend": self.source_backend,
            "source_paths": list(self.source_paths),
            "manifest_sha256": self.manifest_sha256,
            "availability_basis": self.availability_basis,
            "source_time_unit": self.source_time_unit,
            "cutoff_ms": self.cutoff_ms,
            "repair_lineage": list(self.repair_lineage),
            "notes": dict(self.notes),
        }


@dataclass(frozen=True, slots=True)
class MarketQuality:
    """Explicit quality, timing-lag, gap, and filter status for one market record."""

    is_complete: bool
    missing_fields: tuple[str, ...] = ()
    gap_before: bool = False
    is_delayed: bool = False
    release_lag_ms: int = 0
    is_warmup: bool = False
    off_grid_ms: int = 0
    filter_status: FilterStatus = "NOT_APPLICABLE"

    def __post_init__(self) -> None:
        object.__setattr__(self, "missing_fields", tuple(str(f) for f in self.missing_fields))
        if self.release_lag_ms < 0:
            raise LookaheadError(f"Negative release_lag_ms is invalid: {self.release_lag_ms}")
        if self.off_grid_ms < 0:
            raise ResearchError(f"Negative off_grid_ms is invalid: {self.off_grid_ms}")

    def as_dict(self) -> dict[str, Any]:
        return {
            "is_complete": self.is_complete,
            "missing_fields": list(self.missing_fields),
            "gap_before": self.gap_before,
            "is_delayed": self.is_delayed,
            "release_lag_ms": self.release_lag_ms,
            "is_warmup": self.is_warmup,
            "off_grid_ms": self.off_grid_ms,
            "filter_status": self.filter_status,
        }


@dataclass(frozen=True, slots=True)
class MarketRecord:
    """Documented R22 inter-package observation record (S1-A / S1-B contract)."""

    instrument: str
    source: str
    event_time_ms: int
    available_ms: int
    time_unit: str
    value: Mapping[str, Any]
    quality: MarketQuality
    provenance: MarketProvenance
    interval_open_ms: int | None = None
    interval_close_ms: int | None = None

    def __post_init__(self) -> None:
        if not self.instrument or not self.source:
            raise ResearchError("MarketRecord requires non-empty instrument and source")
        if self.time_unit != "ms":
            raise ResearchError(
                f"Normalized MarketRecord time_unit must be 'ms', got {self.time_unit!r}"
            )
        ev = timestamp(self.event_time_ms)
        av = timestamp(self.available_ms)
        if av < ev:
            raise LookaheadError(
                f"MarketRecord available_ms ({av}) precedes event_time_ms ({ev}) for {self.source}"
            )
        if av >= self.provenance.cutoff_ms or ev >= self.provenance.cutoff_ms:
            raise LookaheadError(
                f"MarketRecord reaches or exceeds cutoff ({self.provenance.cutoff_ms}) for {self.source}"
            )
        if self.interval_open_ms is not None or self.interval_close_ms is not None:
            if self.interval_open_ms is None or self.interval_close_ms is None:
                raise ResearchError(
                    "Interval record must define both interval_open_ms and interval_close_ms"
                )
            op = timestamp(self.interval_open_ms)
            cl = timestamp(self.interval_close_ms)
            if not op < cl <= av:
                raise LookaheadError(
                    f"Invalid interval chronology: open={op}, close={cl}, available={av}"
                )
        object.__setattr__(self, "value", MappingProxyType(dict(self.value)))

    def as_dict(self) -> dict[str, Any]:
        return {
            "instrument": self.instrument,
            "source": self.source,
            "event_time_ms": self.event_time_ms,
            "interval_open_ms": self.interval_open_ms,
            "interval_close_ms": self.interval_close_ms,
            "available_ms": self.available_ms,
            "time_unit": self.time_unit,
            "value": dict(self.value),
            "quality": self.quality.as_dict(),
            "provenance": self.provenance.as_dict(),
        }


@dataclass(frozen=True, slots=True)
class EffectiveInstrumentFilter:
    """Effective-dated instrument filter & fee specification with explicit provenance basis."""

    instrument: str
    effective_from_ms: int
    effective_to_ms: int | None
    tick_size: Decimal
    lot_step: Decimal
    min_qty: Decimal
    min_notional: Decimal
    maker_fee_bps: Decimal
    taker_fee_bps: Decimal
    funding_interval_hours: int
    term_basis: TermBasis
    source_note: str

    def __post_init__(self) -> None:
        if self.tick_size <= 0 or self.lot_step <= 0 or self.min_qty <= 0 or self.min_notional < 0:
            raise ResearchError("Instrument filter sizes must be strictly positive")
        if self.effective_to_ms is not None and self.effective_to_ms <= self.effective_from_ms:
            raise ResearchError("effective_to_ms must exceed effective_from_ms")
        if self.funding_interval_hours not in (1, 2, 4, 8):
            raise ResearchError(
                f"Unsupported funding_interval_hours: {self.funding_interval_hours}"
            )

    def applies_at(self, ts_ms: int) -> bool:
        if ts_ms < self.effective_from_ms:
            return False
        return not (self.effective_to_ms is not None and ts_ms >= self.effective_to_ms)

    def as_dict(self) -> dict[str, Any]:
        return {
            "instrument": self.instrument,
            "effective_from_ms": self.effective_from_ms,
            "effective_to_ms": self.effective_to_ms,
            "tick_size": str(self.tick_size),
            "lot_step": str(self.lot_step),
            "min_qty": str(self.min_qty),
            "min_notional": str(self.min_notional),
            "maker_fee_bps": str(self.maker_fee_bps),
            "taker_fee_bps": str(self.taker_fee_bps),
            "funding_interval_hours": self.funding_interval_hours,
            "term_basis": self.term_basis,
            "source_note": self.source_note,
        }


@dataclass(frozen=True, slots=True)
class InstrumentFilterSchedule:
    """Ordered effective-dated instrument filter schedule for one instrument."""

    instrument: str
    entries: tuple[EffectiveInstrumentFilter, ...]

    def __post_init__(self) -> None:
        if not self.entries:
            raise ResearchError("InstrumentFilterSchedule requires at least one entry")
        ordered = tuple(sorted(self.entries, key=lambda item: item.effective_from_ms))
        for item in ordered:
            if item.instrument != self.instrument:
                raise ResearchError(
                    f"Schedule instrument mismatch: {item.instrument!r} != {self.instrument!r}"
                )
        for prev, curr in itertools.pairwise(ordered):
            if prev.effective_to_ms is None or prev.effective_to_ms > curr.effective_from_ms:
                raise ResearchError("Overlapping effective-dated instrument filter entries")
        object.__setattr__(self, "entries", ordered)

    def resolve(self, ts_ms: int) -> EffectiveInstrumentFilter | None:
        for entry in self.entries:
            if entry.applies_at(ts_ms):
                return entry
        return None


DEFAULT_PROXY_INSTRUMENT_SCHEDULES: Mapping[str, InstrumentFilterSchedule] = MappingProxyType(
    {
        "BTCUSDT": InstrumentFilterSchedule(
            "BTCUSDT",
            (
                EffectiveInstrumentFilter(
                    instrument="BTCUSDT",
                    effective_from_ms=DEV_START_MS,
                    effective_to_ms=None,
                    tick_size=Decimal("0.10"),
                    lot_step=Decimal("0.001"),
                    min_qty=Decimal("0.001"),
                    min_notional=Decimal("50"),
                    maker_fee_bps=Decimal("2.0"),
                    taker_fee_bps=Decimal("5.0"),
                    funding_interval_hours=8,
                    term_basis="PROXY_ASSUMPTION",
                    source_note=(
                        "Reference profile from quant_research.v2.contracts.INSTRUMENTS; "
                        "historical Binance USD-M tick/lot/min-notional/fee effective dates unverified"
                    ),
                ),
            ),
        ),
        "ETHUSDT": InstrumentFilterSchedule(
            "ETHUSDT",
            (
                EffectiveInstrumentFilter(
                    instrument="ETHUSDT",
                    effective_from_ms=DEV_START_MS,
                    effective_to_ms=None,
                    tick_size=Decimal("0.01"),
                    lot_step=Decimal("0.001"),
                    min_qty=Decimal("0.001"),
                    min_notional=Decimal("20"),
                    maker_fee_bps=Decimal("2.0"),
                    taker_fee_bps=Decimal("5.0"),
                    funding_interval_hours=8,
                    term_basis="PROXY_ASSUMPTION",
                    source_note=(
                        "Reference profile from quant_research.v2.contracts.INSTRUMENTS; "
                        "historical Binance USD-M tick/lot/min-notional/fee effective dates unverified"
                    ),
                ),
            ),
        ),
        "SOLUSDT": InstrumentFilterSchedule(
            "SOLUSDT",
            (
                EffectiveInstrumentFilter(
                    instrument="SOLUSDT",
                    effective_from_ms=DEV_START_MS,
                    effective_to_ms=None,
                    tick_size=Decimal("0.01"),
                    lot_step=Decimal("0.01"),
                    min_qty=Decimal("0.01"),
                    min_notional=Decimal("5"),
                    maker_fee_bps=Decimal("2.0"),
                    taker_fee_bps=Decimal("5.0"),
                    funding_interval_hours=8,
                    term_basis="PROXY_ASSUMPTION",
                    source_note=(
                        "Reference profile from quant_research.v2.contracts.INSTRUMENTS "
                        "(live tick 0.01 verified in Charter; historical tick/lot/fee effective dates "
                        "and Nov-2022 8h->4h->2h->8h cadence schedule require venue notice audit)"
                    ),
                ),
            ),
        ),
    }
)


@dataclass(frozen=True, slots=True)
class PrecisionAudit:
    """Observed market-price grid audit against an effective-dated instrument filter schedule."""

    instrument: str
    rows_checked: int
    off_tick_rows: int
    off_tick_cells: int
    uncovered_rows: int
    term_bases_observed: tuple[str, ...]
    off_tick_months: tuple[str, ...]
    finest_observed_decimals: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "instrument": self.instrument,
            "rows_checked": self.rows_checked,
            "off_tick_rows": self.off_tick_rows,
            "off_tick_cells": self.off_tick_cells,
            "uncovered_rows": self.uncovered_rows,
            "term_bases_observed": list(self.term_bases_observed),
            "off_tick_months": list(self.off_tick_months),
            "finest_observed_decimals": self.finest_observed_decimals,
        }


@dataclass(frozen=True, slots=True)
class StreamDiagnostics:
    """Quality, coverage, timing, lag, and boundary diagnostics for a projected stream."""

    row_count: int
    expected_grid_count: int | None
    missing_buckets: int
    gaps: tuple[GapSpan, ...]
    warmup_rows: int
    delayed_rows: int
    release_lag_min_ms: int | None
    release_lag_max_ms: int | None
    off_grid_event_count: int
    off_grid_max_ms: int
    field_null_counts: Mapping[str, int]
    field_null_rates: Mapping[str, float]
    mixed_time_units_detected: bool
    detected_time_units: tuple[str, ...]
    cutoff_enforced_ms: int
    partition_paths_read: tuple[str, ...]
    columns_read: tuple[str, ...]
    funding_continuity: Mapping[str, Any] | None = None
    precision_audit: PrecisionAudit | None = None

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "row_count": self.row_count,
            "expected_grid_count": self.expected_grid_count,
            "missing_buckets": self.missing_buckets,
            "gap_count": len(self.gaps),
            "gaps": [
                {
                    "after_ms": g.after_ms,
                    "before_ms": g.before_ms,
                    "missing_count": g.missing_count,
                }
                for g in self.gaps
            ],
            "warmup_rows": self.warmup_rows,
            "delayed_rows": self.delayed_rows,
            "release_lag_min_ms": self.release_lag_min_ms,
            "release_lag_max_ms": self.release_lag_max_ms,
            "off_grid_event_count": self.off_grid_event_count,
            "off_grid_max_ms": self.off_grid_max_ms,
            "field_null_counts": dict(self.field_null_counts),
            "field_null_rates": {k: round(v, 6) for k, v in self.field_null_rates.items()},
            "mixed_time_units_detected": self.mixed_time_units_detected,
            "detected_time_units": list(self.detected_time_units),
            "cutoff_enforced_ms": self.cutoff_enforced_ms,
            "partition_paths_read": list(self.partition_paths_read),
            "columns_read": list(self.columns_read),
        }
        if self.funding_continuity is not None:
            payload["funding_continuity"] = dict(self.funding_continuity)
        if self.precision_audit is not None:
            payload["precision_audit"] = self.precision_audit.as_dict()
        return payload


@dataclass(frozen=True, slots=True)
class ProjectedStream:
    """Typed columnar projection paired with provenance, diagnostics, and record iterator."""

    instrument: str
    source: str
    dataset: str
    frame: str
    data: pd.DataFrame
    provenance: MarketProvenance
    diagnostics: StreamDiagnostics
    payload_columns: tuple[str, ...]
    time_unit: str = "ms"

    @property
    def empty(self) -> bool:
        return self.data.empty

    def to_records(self, *, limit: int | None = None) -> tuple[MarketRecord, ...]:
        """Materialize immutable ``MarketRecord`` instances from the typed table."""
        df = self.data if limit is None else self.data.iloc[:limit]
        has_interval = "open_ms" in df.columns and "close_ms" in df.columns
        records: list[MarketRecord] = []
        for row in df.to_dict(orient="records"):
            values: dict[str, Any] = {}
            missing_fields: list[str] = []
            for col in self.payload_columns:
                val = row.get(col)
                if val is None or (isinstance(val, float) and math.isnan(val)) or pd.isna(val):
                    values[col] = None
                    missing_fields.append(col)
                else:
                    values[col] = val.item() if isinstance(val, np.generic) else val

            lag_ms = int(row["quality_release_lag_ms"])
            off_grid = int(row.get("quality_off_grid_ms", 0))
            filter_status: FilterStatus = row.get("quality_filter_status", "NOT_APPLICABLE")
            quality = MarketQuality(
                is_complete=len(missing_fields) == 0,
                missing_fields=tuple(missing_fields),
                gap_before=bool(row["quality_gap_before"]),
                is_delayed=lag_ms > 0,
                release_lag_ms=lag_ms,
                is_warmup=bool(row["quality_is_warmup"]),
                off_grid_ms=off_grid,
                filter_status=filter_status,
            )
            records.append(
                MarketRecord(
                    instrument=self.instrument,
                    source=self.source,
                    event_time_ms=int(row["event_time_ms"]),
                    interval_open_ms=int(row["open_ms"]) if has_interval else None,
                    interval_close_ms=int(row["close_ms"]) if has_interval else None,
                    available_ms=int(row["available_ms"]),
                    time_unit=self.time_unit,
                    value=values,
                    quality=quality,
                    provenance=self.provenance,
                )
            )
        return tuple(records)


@dataclass(frozen=True, slots=True)
class AlignedStreams:
    """Causally aligned anchor stream joined with one or more auxiliary streams."""

    anchor: ProjectedStream
    data: pd.DataFrame
    join_coverage: Mapping[str, JoinCoverage]
    aux_provenance: Mapping[str, MarketProvenance]
    warmup_rows: int
    ready_rows: int

    def summary(self) -> dict[str, Any]:
        return {
            "anchor_source": self.anchor.source,
            "rows": len(self.data),
            "warmup_rows": self.warmup_rows,
            "ready_rows": self.ready_rows,
            "join_coverage": {k: v.as_dict() for k, v in self.join_coverage.items()},
            "aux_provenance": {k: v.as_dict() for k, v in self.aux_provenance.items()},
        }


def enforce_dev_window(
    start_ms: int,
    end_ms: int,
    *,
    dev_start_ms: int = DEV_START_MS,
    cutoff_ms: int = DEV_CUTOFF_MS,
) -> tuple[int, int]:
    """Validate that a requested half-open window ``[start_ms, end_ms)`` stays inside DEV."""
    s = timestamp(start_ms)
    e = timestamp(end_ms)
    lo = timestamp(dev_start_ms)
    hi = timestamp(cutoff_ms)
    if s >= e:
        raise ResearchError(f"Invalid time window: start_ms ({s}) >= end_ms ({e})")
    if s >= hi or e > hi:
        raise LookaheadError(
            f"Requested window [{s}, {e}) crosses sealed cutoff ({hi}); rejected before read"
        )
    if s < lo:
        raise ResearchError(f"Requested start_ms ({s}) precedes authorized DEV start ({lo})")
    return s, e


def validate_partition_path(
    path: Path | str,
    *,
    allowed_root: Path | str | None = None,
    cutoff_ms: int = DEV_CUTOFF_MS,
) -> Path:
    """Enforce path safety and partition-period cutoff BEFORE opening any file."""
    raw_path = Path(path)
    if ".." in raw_path.parts:
        raise ResearchError(f"Relative parent traversal is forbidden: {raw_path}")
    for part in raw_path.parts:
        low = part.casefold().replace("-", "_")
        if any(tok == low or tok in low.split("_") for tok in _FORBIDDEN_PATH_TOKENS):
            raise LookaheadError(f"Sealed/holdout path component rejected before read: {raw_path}")
        if part.startswith(_PERIOD_DIR_PREFIX):
            period_token = part.removeprefix(_PERIOD_DIR_PREFIX)
            p_start, _ = _period_bounds_ms(period_token)
            if p_start >= cutoff_ms:
                raise LookaheadError(
                    f"Partition period {period_token!r} starts at/after cutoff ({cutoff_ms}); "
                    "rejected before read"
                )
    resolved = _check_safe_path(raw_path, enforce_research_boundary=True)
    if allowed_root is not None:
        root_resolved = _check_safe_path(allowed_root, enforce_research_boundary=True)
        if not resolved.is_relative_to(root_resolved):
            raise ResearchError(f"Partition path {resolved} escapes allowed root {root_resolved}")
    return resolved


def _reject_outcome_columns(columns: Sequence[str] | None) -> None:
    if not columns:
        return
    for col in columns:
        low = str(col).strip().casefold()
        if any(tok in low for tok in _FORBIDDEN_COLUMN_SUBSTRINGS):
            raise ResearchError(
                f"Non-market / outcome column {col!r} is forbidden in S1-B market projections"
            )


def _infer_element_unit(value: Any) -> str:
    if value is None or (isinstance(value, float) and math.isnan(value)) or pd.isna(value):
        raise ResearchError("Timestamp value cannot be null/NaT")
    if isinstance(value, bool):
        raise ResearchError("Boolean value is not a valid timestamp")
    if isinstance(value, (pd.Timestamp, datetime)):
        return "datetime"
    if isinstance(value, (int, np.integer)):
        return detect_epoch_unit(int(value))
    if isinstance(value, (float, np.floating)):
        return detect_epoch_unit(float(value))
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ResearchError("Empty timestamp string")
        if _NUMERIC_RE.fullmatch(text):
            num = float(text) if "." in text else int(text)
            return detect_epoch_unit(num)
        return "iso"
    raise ResearchError(f"Unsupported timestamp type: {type(value).__name__}")


def normalize_timestamps_checked(
    series: pd.Series,
    *,
    unit: TimeUnit = "auto",
    allow_mixed_units: bool = False,
    assume_utc: bool = True,
) -> tuple[pd.Series, tuple[str, ...], bool]:
    """Convert timestamps to UTC int64 ms while explicitly detecting mixed units.

    Unlike ``ml_data.contracts.normalize_timestamp_series``, this helper checks
    mixed epoch/string units across both numeric and object/string series and
    can either fail closed (default ``allow_mixed_units=False``) or normalize
    row-by-row with an explicit ``mixed_detected=True`` flag for archive audits.
    """
    if series.empty:
        default_u = "ms" if unit == "auto" else unit
        return pd.Series(dtype="int64", index=series.index), (default_u,), False
    if series.isna().any():
        raise ResearchError("Timestamp series contains null/NaT values")

    dtype = series.dtype
    if pd.api.types.is_bool_dtype(dtype):
        raise ResearchError("Boolean series is not a valid timestamp column")

    if isinstance(dtype, pd.DatetimeTZDtype):
        utc_s = series.dt.tz_convert("UTC")
        ms = utc_s.astype("datetime64[ms, UTC]").astype("int64")
        if (ms < 0).any():
            raise ResearchError("Timestamp series contains pre-1970 values")
        return ms.astype("int64"), (f"datetime64[{dtype.unit},UTC]",), False

    if pd.api.types.is_datetime64_any_dtype(dtype):
        if not assume_utc:
            raise ResearchError("Naive datetime64 rejected when assume_utc=False")
        ms = series.astype("datetime64[ms]").astype("int64")
        if (ms < 0).any():
            raise ResearchError("Timestamp series contains pre-1970 values")
        return ms.astype("int64"), ("datetime64[naive_utc]",), False

    if pd.api.types.is_numeric_dtype(dtype):
        arr = series.to_numpy(dtype="float64", copy=False)
        if not np.isfinite(arr).all():
            raise ResearchError("Timestamp series contains non-finite values")
        if (arr < 0).any():
            raise ResearchError("Timestamp series contains negative timestamps")
        if unit != "auto":
            if unit == "iso":
                raise ResearchError("Numeric timestamp series cannot use unit='iso'")
            converted = [to_utc_ms(v, unit=unit, assume_utc=assume_utc) for v in series.tolist()]
            return pd.Series(converted, index=series.index, dtype="int64"), (unit,), False

        nonzero = arr[arr > 0]
        if nonzero.size == 0:
            return pd.Series(np.zeros(len(arr), dtype="int64"), index=series.index), ("ms",), False

        min_u = detect_epoch_unit(float(nonzero.min()))
        max_u = detect_epoch_unit(float(nonzero.max()))
        if min_u == max_u:
            if min_u == "s":
                ms_arr = np.rint(arr * 1000.0).astype("int64")
            elif min_u == "ms":
                ms_arr = np.rint(arr).astype("int64")
            elif min_u == "us":
                ms_arr = series.to_numpy(dtype="int64", copy=False) // 1_000
            else:
                ms_arr = series.to_numpy(dtype="int64", copy=False) // 1_000_000
            return pd.Series(ms_arr, index=series.index, dtype="int64"), (min_u,), False

        units_seen = tuple(sorted({detect_epoch_unit(float(v)) for v in nonzero}))
        if not allow_mixed_units:
            raise ResearchError(
                f"Mixed timestamp units detected ({', '.join(units_seen)}); "
                "pass allow_mixed_units=True only for explicit raw-archive audits"
            )
        converted = [to_utc_ms(v, unit="auto", assume_utc=assume_utc) for v in series.tolist()]
        return pd.Series(converted, index=series.index, dtype="int64"), units_seen, True

    # Object / string series: inspect every element's unit cleanly.
    raw_items = series.tolist()
    units_seen = tuple(sorted({_infer_element_unit(val) for val in raw_items}))
    mixed = len(units_seen) > 1
    if unit == "auto" and mixed and not allow_mixed_units:
        raise ResearchError(
            f"Mixed timestamp units detected ({', '.join(units_seen)}); "
            "pass allow_mixed_units=True only for explicit raw-archive audits"
        )
    converted = [to_utc_ms(val, unit=unit, assume_utc=assume_utc) for val in raw_items]
    reported_units = units_seen if unit == "auto" else (unit,)
    return pd.Series(converted, index=series.index, dtype="int64"), reported_units, mixed


def _verify_file_sha256(path: Path, expected_sha256: str | None) -> str:
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    if expected_sha256 is not None and actual != expected_sha256:
        raise ResearchError(
            f"Manifest SHA-256 mismatch for {path}: expected {expected_sha256}, got {actual}"
        )
    return actual


def _detect_window_gaps(
    observed_ms: np.ndarray,
    *,
    width_ms: int,
    window_start_ms: int,
    window_end_ms: int,
) -> tuple[int, int, tuple[GapSpan, ...], np.ndarray]:
    """Detect missing grid slots on ``[window_start_ms, window_end_ms)`` with exact gap spans."""
    aligned_start = ((window_start_ms + width_ms - 1) // width_ms) * width_ms
    if aligned_start >= window_end_ms:
        return 0, 0, (), np.zeros(len(observed_ms), dtype=bool)
    expected_count = (window_end_ms - aligned_start + width_ms - 1) // width_ms
    n = len(observed_ms)
    gap_before = np.zeros(n, dtype=bool)
    gaps: list[GapSpan] = []

    if n == 0:
        gaps.append(GapSpan(aligned_start - width_ms, window_end_ms, expected_count))
        return expected_count, expected_count, tuple(gaps), gap_before

    first = int(observed_ms[0])
    if first > aligned_start:
        lead_miss = (first - aligned_start) // width_ms
        if lead_miss > 0:
            gaps.append(GapSpan(aligned_start - width_ms, first, lead_miss))
            gap_before[0] = True

    if n > 1:
        diffs = np.diff(observed_ms)
        jump_idx = np.flatnonzero(diffs > width_ms)
        for idx in jump_idx:
            after = int(observed_ms[idx])
            before = int(observed_ms[idx + 1])
            miss = (before - after) // width_ms - 1
            if miss > 0:
                gaps.append(GapSpan(after, before, miss))
                gap_before[idx + 1] = True

    last = int(observed_ms[-1])
    last_expected = aligned_start + (expected_count - 1) * width_ms
    if last < last_expected:
        tail_miss = (last_expected - last) // width_ms
        if tail_miss > 0:
            gaps.append(GapSpan(last, last_expected + width_ms, tail_miss))

    missing_total = sum(g.missing_count for g in gaps)
    return expected_count, missing_total, tuple(gaps), gap_before


def _decimal_places_from_float(val: float) -> int:
    text = f"{val:.8f}".rstrip("0").rstrip(".")
    if "." not in text:
        return 0
    return len(text.split(".", 1)[1])


def audit_price_precision(
    df: pd.DataFrame,
    schedule: InstrumentFilterSchedule,
    *,
    price_cols: Sequence[str] = ("open", "high", "low", "close"),
    time_col: str = "open_ms",
    tolerance: float = 1e-6,
) -> tuple[PrecisionAudit, pd.Series]:
    """Audit observed OHLC precision against an effective-dated tick schedule without rounding."""
    cols = [c for c in price_cols if c in df.columns]
    if df.empty or not cols:
        empty_status = pd.Series(dtype="object", index=df.index)
        return (
            PrecisionAudit(
                instrument=schedule.instrument,
                rows_checked=0,
                off_tick_rows=0,
                off_tick_cells=0,
                uncovered_rows=0,
                term_bases_observed=(),
                off_tick_months=(),
                finest_observed_decimals=0,
            ),
            empty_status,
        )

    times = df[time_col].to_numpy(dtype="int64", copy=False)
    statuses: list[FilterStatus] = []
    term_bases: set[str] = set()
    off_months: set[str] = set()
    off_rows = 0
    off_cells = 0
    uncovered = 0
    finest_dec = 0

    price_matrix = df.loc[:, cols].to_numpy(dtype="float64", copy=False)
    for row_idx, ts in enumerate(times):
        rule = schedule.resolve(int(ts))
        if rule is None:
            uncovered += 1
            statuses.append("UNVERIFIED_PROXY")
            continue
        term_bases.add(rule.term_basis)
        tick_f = float(rule.tick_size)
        row_off = False
        for val in price_matrix[row_idx]:
            if not math.isfinite(val):
                continue
            finest_dec = max(finest_dec, _decimal_places_from_float(float(val)))
            units = val / tick_f
            if abs(units - round(units)) > tolerance:
                off_cells += 1
                row_off = True
        if row_off:
            off_rows += 1
            ym = datetime.fromtimestamp(int(ts) / 1000.0, tz=UTC).strftime("%Y-%m")
            off_months.add(ym)
            statuses.append("OFF_REFERENCE_TICK")
        elif rule.term_basis == "PROXY_ASSUMPTION":
            statuses.append("UNVERIFIED_PROXY")
        else:
            statuses.append("WITHIN_REFERENCE_FILTER")

    audit = PrecisionAudit(
        instrument=schedule.instrument,
        rows_checked=len(df),
        off_tick_rows=off_rows,
        off_tick_cells=off_cells,
        uncovered_rows=uncovered,
        term_bases_observed=tuple(sorted(term_bases)),
        off_tick_months=tuple(sorted(off_months)),
        finest_observed_decimals=finest_dec,
    )
    return audit, pd.Series(statuses, index=df.index, dtype="object")


def _audit_funding_continuity(df: pd.DataFrame) -> tuple[dict[str, Any], int, tuple[GapSpan, ...]]:
    """Audit funding settlement continuity cleanly across Binance cadence transitions.

    When Binance switches cadence (e.g. SOLUSDT 8h->4h->2h->8h in Nov 2022), the
    transition row carries the *newly* declared ``interval_hours`` even when the
    preceding interval still used the *previous* cadence (or vice versa). An elapsed
    step matching either the previous or newly declared cadence within
    ``FUNDING_GRACE`` is continuous (0 missing); any strictly larger gap is counted.
    """
    if df.empty:
        return (
            {
                "settlement_count": 0,
                "observed_intervals_hours": [],
                "transitions": [],
                "missing_settlements": 0,
                "is_continuous": True,
                "gap_count": 0,
            },
            0,
            (),
        )

    times = df["funding_time_ms"].to_numpy(dtype="int64", copy=False)
    has_ih = "interval_hours" in df.columns
    ih_vals = df["interval_hours"].tolist() if has_ih else [None] * len(times)

    observed: set[int] = set()
    transitions: list[dict[str, int]] = []
    gaps: list[GapSpan] = []
    missing_total = 0
    prev_ms: int | None = None
    prev_ih: int | None = None

    for raw_ts, raw_ih in zip(times, ih_vals, strict=True):
        ts = int(raw_ts)
        cur_ih = None if (raw_ih is None or pd.isna(raw_ih)) else int(raw_ih)
        if cur_ih is not None:
            observed.add(cur_ih)
            if prev_ih is not None and cur_ih != prev_ih:
                transitions.append({"at_ms": ts, "from_hours": prev_ih, "to_hours": cur_ih})

        if prev_ms is not None:
            elapsed = ts - prev_ms
            candidate_hours = [h for h in (prev_ih, cur_ih) if h is not None]
            if not candidate_hours:
                candidate_hours = [8]
            matched_cadence = any(
                abs(elapsed - h * HOUR) <= 2 * FUNDING_GRACE for h in candidate_hours
            )
            if not matched_cadence:
                step_h = cur_ih if cur_ih is not None else candidate_hours[0]
                step_ms = step_h * HOUR
                if elapsed > step_ms + FUNDING_GRACE:
                    miss = max(1, round(elapsed / step_ms) - 1)
                    gaps.append(GapSpan(prev_ms, ts, miss))
                    missing_total += miss

        prev_ms = ts
        if cur_ih is not None:
            prev_ih = cur_ih

    report = {
        "settlement_count": len(times),
        "observed_intervals_hours": sorted(observed),
        "transitions": transitions,
        "missing_settlements": missing_total,
        "is_continuous": missing_total == 0,
        "gap_count": len(gaps),
    }
    return report, missing_total, tuple(gaps)


def _compute_funding_off_grid(df: pd.DataFrame) -> np.ndarray:
    if df.empty:
        return np.zeros(0, dtype="int64")
    times = df["funding_time_ms"].to_numpy(dtype="int64", copy=False)
    if "interval_hours" in df.columns and df["interval_hours"].notna().all():
        widths = df["interval_hours"].to_numpy(dtype="int64", copy=False) * HOUR
    else:
        widths = np.full(len(times), 8 * HOUR, dtype="int64")
    rem = times % widths
    return np.minimum(rem, widths - rem).astype("int64")


def _finalize_stream(
    *,
    df: pd.DataFrame,
    instrument: str,
    source: str,
    dataset: str,
    frame: str,
    payload_columns: tuple[str, ...],
    provenance: MarketProvenance,
    window_start_ms: int,
    window_end_ms: int,
    cutoff_ms: int,
    active_start_ms: int | None,
    warmup_bars: int,
    detected_units: tuple[str, ...],
    mixed_units: bool,
    partition_paths_read: tuple[str, ...],
    columns_read: tuple[str, ...],
    instrument_schedule: InstrumentFilterSchedule | None,
) -> ProjectedStream:
    work = df.copy()
    is_kline_like = dataset in KLINE_DATASETS or dataset == "features"
    width_ms = FRAME_MS.get(frame)

    if not work.empty:
        if (work["available_ms"] < work["event_time_ms"]).any():
            raise LookaheadError(f"Lookahead violation: available_ms < event_time_ms in {source}")
        if (work["available_ms"] >= cutoff_ms).any() or (work["event_time_ms"] >= cutoff_ms).any():
            raise LookaheadError(f"Cutoff violation: timestamp >= {cutoff_ms} in {source}")
        if is_kline_like:
            if (work["open_ms"] >= work["close_ms"]).any():
                raise LookaheadError(f"Invalid interval open_ms >= close_ms in {source}")
            if width_ms is not None and (
                ((work["open_ms"] % width_ms) != 0).any()
                or ((work["close_ms"] - work["open_ms"]) != width_ms).any()
            ):
                raise LookaheadError(f"Off-grid or wrong-width bar detected in {source}")
        if (
            not work["event_time_ms"].is_monotonic_increasing
            or work["event_time_ms"].duplicated().any()
        ):
            raise LookaheadError(f"Non-monotonic or duplicate event_time_ms in {source}")

    expected_grid: int | None = None
    missing_buckets = 0
    gaps: tuple[GapSpan, ...] = ()
    gap_before = np.zeros(len(work), dtype=bool)
    off_grid_arr = np.zeros(len(work), dtype="int64")
    funding_cont_dict: dict[str, Any] | None = None

    if dataset == "funding":
        funding_cont_dict, missing_buckets, gaps = _audit_funding_continuity(
            work.loc[:, [c for c in ("funding_time_ms", "interval_hours") if c in work.columns]]
        )
        expected_grid = len(work) + missing_buckets
        off_grid_arr = _compute_funding_off_grid(work)
        if gaps and not work.empty:
            gap_targets = {g.before_ms for g in gaps}
            gap_before = work["funding_time_ms"].isin(gap_targets).to_numpy(dtype=bool)
    elif width_ms is not None:
        if dataset == "features":
            grid_col = "close_ms"
            eff_start = max(window_start_ms, DEV_START_MS + width_ms)
            eff_end = min(window_end_ms, cutoff_ms)
        elif is_kline_like:
            grid_col = "open_ms"
            eff_start = window_start_ms
            # Terminal bar opening at cutoff_ms - width_ms closes at cutoff_ms and is excluded.
            eff_end = min(window_end_ms, cutoff_ms - width_ms)
        else:
            # Point snapshot on a fixed grid (e.g. oi_metrics 5m keyed on create_time_ms).
            # Exclude trailing slots whose modeled availability reaches cutoff_ms.
            grid_col = "event_time_ms"
            eff_start = window_start_ms
            lag_guard = int(provenance.notes.get("oi_effective_lag_ms", width_ms))
            eff_end = min(window_end_ms, cutoff_ms - max(width_ms, lag_guard))
        obs = (
            work[grid_col].to_numpy(dtype="int64", copy=False)
            if not work.empty
            else np.zeros(0, dtype="int64")
        )
        expected_grid, missing_buckets, gaps, gap_before = _detect_window_gaps(
            obs,
            width_ms=width_ms,
            window_start_ms=eff_start,
            window_end_ms=eff_end,
        )

    release_lags = (
        (work["available_ms"] - work["event_time_ms"]).to_numpy(dtype="int64", copy=False)
        if not work.empty
        else np.zeros(0, dtype="int64")
    )
    if warmup_bars < 0:
        raise ResearchError("warmup_bars must be non-negative")

    warmup_mask = np.zeros(len(work), dtype=bool)
    if not work.empty:
        if active_start_ms is not None:
            warmup_mask |= (
                work["available_ms"].to_numpy(dtype="int64", copy=False) < active_start_ms
            )
        if warmup_bars > 0:
            # Contiguous run-length warm-up: resets after any missing bucket!
            run_len = 0
            for idx in range(len(work)):
                run_len = 1 if gap_before[idx] else (run_len + 1)
                if run_len <= warmup_bars:
                    warmup_mask[idx] = True

    precision_audit: PrecisionAudit | None = None
    filter_status_series = pd.Series(
        ["NOT_APPLICABLE"] * len(work), index=work.index, dtype="object"
    )
    if (
        instrument_schedule is not None
        and is_kline_like
        and any(c in work.columns for c in ("open", "high", "low", "close"))
    ):
        precision_audit, filter_status_series = audit_price_precision(
            work,
            instrument_schedule,
            price_cols=("open", "high", "low", "close"),
            time_col="open_ms",
        )

    work["quality_gap_before"] = gap_before
    work["quality_release_lag_ms"] = release_lags
    work["quality_is_warmup"] = warmup_mask
    work["quality_off_grid_ms"] = off_grid_arr
    work["quality_filter_status"] = filter_status_series

    n_rows = len(work)
    null_counts: dict[str, int] = {}
    null_rates: dict[str, float] = {}
    for col in payload_columns:
        c_null = int(work[col].isna().sum()) if col in work.columns else n_rows
        null_counts[col] = c_null
        null_rates[col] = (c_null / n_rows) if n_rows > 0 else 0.0

    diag = StreamDiagnostics(
        row_count=n_rows,
        expected_grid_count=expected_grid,
        missing_buckets=missing_buckets,
        gaps=gaps,
        warmup_rows=int(warmup_mask.sum()),
        delayed_rows=int(np.sum(release_lags > 0)),
        release_lag_min_ms=int(release_lags.min()) if n_rows > 0 else None,
        release_lag_max_ms=int(release_lags.max()) if n_rows > 0 else None,
        off_grid_event_count=int(np.sum(off_grid_arr > 0)),
        off_grid_max_ms=int(off_grid_arr.max()) if n_rows > 0 else 0,
        field_null_counts=MappingProxyType(null_counts),
        field_null_rates=MappingProxyType(null_rates),
        mixed_time_units_detected=mixed_units,
        detected_time_units=detected_units,
        cutoff_enforced_ms=cutoff_ms,
        partition_paths_read=partition_paths_read,
        columns_read=columns_read,
        funding_continuity=MappingProxyType(funding_cont_dict) if funding_cont_dict else None,
        precision_audit=precision_audit,
    )
    return ProjectedStream(
        instrument=instrument,
        source=source,
        dataset=dataset,
        frame=frame,
        data=work.reset_index(drop=True),
        provenance=provenance,
        diagnostics=diag,
        payload_columns=payload_columns,
    )


def resolve_data03_partitions(
    manifest_path: Path | str,
    *,
    symbol: str,
    dataset: str,
    frame: str,
    market_type: str = "perp",
    venue: str = "binance",
    start_ms: int,
    end_ms: int,
    expected_manifest_sha256: str | None = None,
    cutoff_ms: int = DEV_CUTOFF_MS,
) -> tuple[tuple[Path, ...], str, dict[str, Any]]:
    """Select verified DATA-03 monthly Parquet files strictly inside ``[start_ms, end_ms)``.

    Enforces DEV cutoff and partition safety BEFORE opening any Parquet file.
    """
    s_ms, e_ms = enforce_dev_window(start_ms, end_ms, cutoff_ms=cutoff_ms)
    m_path = validate_partition_path(manifest_path, cutoff_ms=cutoff_ms)
    if not m_path.is_file():
        raise ResearchError(f"DATA-03 manifest not found: {m_path}")
    manifest_sha = _verify_file_sha256(m_path, expected_manifest_sha256)
    manifest = json.loads(m_path.read_text(encoding="utf-8"))

    v_norm = venue.strip().lower()
    mt_norm: MarketType = normalize_market_type(market_type)
    sym_norm = normalize_symbol(symbol)
    ds_norm: DatasetKind = normalize_dataset_kind(dataset)
    fr_norm = normalize_frame(frame, dataset=ds_norm)

    matched_entry: dict[str, Any] | None = None
    for entry in manifest.get("entries", ()):
        part = entry.get("partition", {})
        if (
            part.get("venue") == v_norm
            and part.get("market_type") == mt_norm
            and part.get("symbol") == sym_norm
            and part.get("dataset") == ds_norm
            and part.get("frame") == fr_norm
        ):
            matched_entry = entry
            break

    if matched_entry is None:
        raise ResearchError(
            f"Partition not found in DATA-03 manifest: {v_norm}/{mt_norm}/{sym_norm}/{ds_norm}/{fr_norm}"
        )

    selected: list[Path] = []
    for raw_loc in matched_entry.get("locator", ()):
        loc_path = Path(raw_loc)
        period_name = loc_path.parent.name
        if not period_name.startswith(_PERIOD_DIR_PREFIX):
            raise ResearchError(f"Unexpected partition directory name: {loc_path}")
        p_start, p_end = _period_bounds_ms(period_name.removeprefix(_PERIOD_DIR_PREFIX))
        if p_end <= s_ms or p_start >= e_ms:
            continue
        safe_loc = validate_partition_path(loc_path, cutoff_ms=cutoff_ms)
        if not safe_loc.is_file():
            raise ResearchError(f"Manifest partition file missing on disk: {safe_loc}")
        selected.append(safe_loc)

    return tuple(sorted(selected)), manifest_sha, matched_entry


def project_data03_stream(
    manifest_path: Path | str,
    *,
    symbol: str,
    dataset: str,
    frame: str,
    market_type: str = "perp",
    venue: str = "binance",
    start_ms: int,
    end_ms: int,
    columns: Sequence[str] | None = None,
    active_start_ms: int | None = None,
    warmup_bars: int = 0,
    oi_lag_override_ms: int | None = None,
    instrument_schedule: InstrumentFilterSchedule | None = None,
    expected_manifest_sha256: str | None = None,
    cutoff_ms: int = DEV_CUTOFF_MS,
) -> ProjectedStream:
    """Project a bounded non-outcome DEV stream from a pinned DATA-03 R2 manifest."""
    s_ms, e_ms = enforce_dev_window(start_ms, end_ms, cutoff_ms=cutoff_ms)
    _reject_outcome_columns(columns)

    v_norm = venue.strip().lower()
    mt_norm = normalize_market_type(market_type)
    sym_norm = normalize_symbol(symbol)
    ds_norm = normalize_dataset_kind(dataset)
    fr_norm = normalize_frame(frame, dataset=ds_norm)

    if oi_lag_override_ms is not None:
        if ds_norm != "oi_metrics":
            raise ResearchError("oi_lag_override_ms is only valid for dataset='oi_metrics'")
        if type(oi_lag_override_ms) is not int or oi_lag_override_ms < 0:
            raise ResearchError("oi_lag_override_ms must be a non-negative integer")

    files, manifest_sha, _ = resolve_data03_partitions(
        manifest_path,
        symbol=sym_norm,
        dataset=ds_norm,
        frame=fr_norm,
        market_type=mt_norm,
        venue=v_norm,
        start_ms=s_ms,
        end_ms=e_ms,
        expected_manifest_sha256=expected_manifest_sha256,
        cutoff_ms=cutoff_ms,
    )

    canonical_cols = CANONICAL_COLUMNS[ds_norm]
    if ds_norm in KLINE_DATASETS:
        time_cols = ("open_ms", "close_ms", "available_ms")
        event_src_col = "close_ms"
        default_basis = ARCHIVE_FINAL_BAR
        width_ms = FRAME_MS[fr_norm]
    elif ds_norm == "funding":
        time_cols = ("funding_time_ms", "available_ms")
        event_src_col = "funding_time_ms"
        default_basis = ARCHIVE_SETTLEMENT_EVENT
        width_ms = None
    else:
        time_cols = ("create_time_ms", "available_ms")
        event_src_col = "create_time_ms"
        default_basis = MODELED_CONSERVATIVE_LAG
        width_ms = FRAME_MS[fr_norm]

    if columns is None:
        payload_cols = tuple(c for c in canonical_cols if c not in time_cols)
    else:
        unknown = [c for c in columns if c not in canonical_cols]
        if unknown:
            raise ResearchError(f"Unknown columns for {ds_norm}: {unknown}")
        payload_cols = tuple(c for c in dict.fromkeys(columns) if c not in time_cols)

    read_cols = tuple(dict.fromkeys([*time_cols, *payload_cols]))
    if ds_norm == "funding" and "interval_hours" not in read_cols:
        read_cols = (*read_cols, "interval_hours")

    filters: list[tuple[str, str, int]] = [
        ("available_ms", ">=", DEV_START_MS),
        ("available_ms", "<", cutoff_ms),
    ]
    if ds_norm in KLINE_DATASETS and width_ms is not None:
        filters.extend(
            [
                ("open_ms", ">=", s_ms),
                ("open_ms", "<", min(e_ms, cutoff_ms - width_ms)),
                ("close_ms", "<", cutoff_ms),
            ]
        )
    elif ds_norm == "funding":
        filters.extend(
            [
                ("funding_time_ms", ">=", s_ms),
                ("funding_time_ms", "<", min(e_ms, cutoff_ms)),
            ]
        )
    else:
        filters.extend(
            [
                ("create_time_ms", ">=", s_ms),
                ("create_time_ms", "<", min(e_ms, cutoff_ms)),
            ]
        )

    tables: list[pa.Table] = []
    repair_roots: set[str] = set()
    for fp in files:
        if "r2_repairs" in fp.parts:
            repair_roots.add("r2_repairs")
        elif "normalized" in fp.parts:
            repair_roots.add("normalized")
        with fp.open("rb") as stream:
            tbl = pq.read_table(
                stream,
                columns=list(read_cols),
                filters=filters,
                partitioning=None,
                use_threads=False,
                pre_buffer=False,
            )
            if tbl.num_rows > 0:
                tables.append(tbl)

    if tables:
        combined = pa.concat_tables(tables) if len(tables) > 1 else tables[0]
        df = combined.to_pandas(use_threads=False)
    else:
        df = pd.DataFrame(columns=list(read_cols))

    if not df.empty:
        df["event_time_ms"] = df[event_src_col].astype("int64")
        df["available_ms"] = df["available_ms"].astype("int64")
        if oi_lag_override_ms is not None:
            df["available_ms"] = df["create_time_ms"].astype("int64") + int(oi_lag_override_ms)
            df = df.loc[df["available_ms"] < cutoff_ms].copy()
        df = df.sort_values("event_time_ms", kind="mergesort").reset_index(drop=True)
    else:
        df["event_time_ms"] = pd.Series(dtype="int64")
        df["available_ms"] = pd.Series(dtype="int64")

    basis = default_basis
    notes: dict[str, str] = {"dataset": ds_norm, "frame": fr_norm, "market_type": mt_norm}
    if ds_norm == "oi_metrics":
        if oi_lag_override_ms is not None:
            basis = MODELED_CONSERVATIVE_LAG if oi_lag_override_ms > 0 else RECORDED_EVENT_TIME
            notes["oi_lag_override_ms"] = str(oi_lag_override_ms)
            notes["oi_effective_lag_ms"] = str(oi_lag_override_ms)
        elif width_ms is not None:
            notes["oi_effective_lag_ms"] = str(width_ms)
        notes["publication_time_status"] = "UNOBSERVED_MODELED_LAG_ONLY"

    source_id = f"{v_norm}/{mt_norm}/{sym_norm}/{ds_norm}/{fr_norm}"
    provenance = MarketProvenance(
        source_backend="data03_r2_parquet",
        source_paths=tuple(str(p) for p in files),
        manifest_sha256=manifest_sha,
        availability_basis=basis,
        source_time_unit="ms",
        cutoff_ms=cutoff_ms,
        repair_lineage=tuple(sorted(repair_roots)),
        notes=notes,
    )
    return _finalize_stream(
        df=df,
        instrument=sym_norm,
        source=source_id,
        dataset=ds_norm,
        frame=fr_norm,
        payload_columns=payload_cols,
        provenance=provenance,
        window_start_ms=s_ms,
        window_end_ms=e_ms,
        cutoff_ms=cutoff_ms,
        active_start_ms=active_start_ms,
        warmup_bars=warmup_bars,
        detected_units=("ms",),
        mixed_units=False,
        partition_paths_read=tuple(str(p) for p in files),
        columns_read=read_cols,
        instrument_schedule=instrument_schedule,
    )


def project_data04_stream(
    store_root: Path | str,
    *,
    symbol: str,
    frame: str,
    start_ms: int,
    end_ms: int,
    columns: Sequence[str],
    venue: str = "binance",
    market_type: str = "perp",
    active_start_ms: int | None = None,
    warmup_bars: int = 0,
    expected_store_manifest_sha256: str | None = None,
    cutoff_ms: int = DEV_CUTOFF_MS,
) -> ProjectedStream:
    """Project bounded non-outcome causal features from a pinned DATA-04 v2 feature store."""
    s_ms, e_ms = enforce_dev_window(start_ms, end_ms, cutoff_ms=cutoff_ms)
    _reject_outcome_columns(columns)
    if not columns:
        raise ResearchError("project_data04_stream requires at least one feature/clock column")

    root = validate_partition_path(store_root, cutoff_ms=cutoff_ms)
    manifest_path = validate_partition_path(
        root / "feature_store_manifest.json", allowed_root=root, cutoff_ms=cutoff_ms
    )
    if not manifest_path.is_file():
        raise ResearchError(f"DATA-04 feature store manifest not found: {manifest_path}")
    manifest_sha = _verify_file_sha256(manifest_path, expected_store_manifest_sha256)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    v_norm = venue.strip().lower()
    mt_norm = normalize_market_type(market_type)
    sym_norm = normalize_symbol(symbol)
    fr_norm = normalize_frame(frame, dataset="klines")

    selected: list[Path] = []
    for entry in manifest.get("partitions", ()):
        if (
            entry.get("venue") != v_norm
            or entry.get("market_type") != mt_norm
            or entry.get("symbol") != sym_norm
            or entry.get("frame") != fr_norm
        ):
            continue
        p_start = int(entry["period_start_ms"])
        p_end = int(entry["period_end_ms"])
        if p_start >= cutoff_ms:
            raise LookaheadError(f"Feature store manifest contains post-cutoff partition: {entry}")
        if p_end <= s_ms or p_start >= e_ms:
            continue
        full_path = validate_partition_path(
            root / entry["relative_path"], allowed_root=root, cutoff_ms=cutoff_ms
        )
        if not full_path.is_file():
            raise ResearchError(f"DATA-04 partition file missing on disk: {full_path}")
        selected.append(full_path)

    selected_paths = tuple(sorted(selected))
    time_cols = ("open_ms", "close_ms", "available_ms")
    payload_cols = tuple(c for c in dict.fromkeys(columns) if c not in time_cols)
    read_cols = tuple(dict.fromkeys([*time_cols, "symbol", "frame", *payload_cols]))
    filters = [
        ("available_ms", ">=", s_ms),
        ("available_ms", "<", min(e_ms, cutoff_ms)),
        ("close_ms", "<", cutoff_ms),
    ]

    tables: list[pa.Table] = []
    for fp in selected_paths:
        with fp.open("rb") as stream:
            tbl = pq.read_table(
                stream,
                columns=list(read_cols),
                filters=filters,
                partitioning=None,
                use_threads=False,
                pre_buffer=False,
            )
            if tbl.num_rows > 0:
                tables.append(tbl)

    if tables:
        combined = pa.concat_tables(tables) if len(tables) > 1 else tables[0]
        df = combined.to_pandas(use_threads=False)
        if not df["symbol"].eq(sym_norm).all() or not df["frame"].eq(fr_norm).all():
            raise ResearchError(f"DATA-04 partition identity mismatch for {sym_norm}/{fr_norm}")
        df["event_time_ms"] = df["close_ms"].astype("int64")
        df["available_ms"] = df["available_ms"].astype("int64")
        df = df.sort_values("event_time_ms", kind="mergesort").reset_index(drop=True)
    else:
        df = pd.DataFrame(columns=[*read_cols, "event_time_ms"])
        df["event_time_ms"] = pd.Series(dtype="int64")
        df["available_ms"] = pd.Series(dtype="int64")

    provenance = MarketProvenance(
        source_backend="data04_v2_feature_store",
        source_paths=tuple(str(p) for p in selected_paths),
        manifest_sha256=manifest_sha,
        availability_basis=ARCHIVE_FINAL_BAR,
        source_time_unit="ms",
        cutoff_ms=cutoff_ms,
        notes={
            "registry_version": str(manifest.get("registry_version", "")),
            "registry_hash": str(manifest.get("registry_hash", "")),
            "reproducible_content_hash": str(manifest.get("reproducible_content_hash", "")),
        },
    )
    return _finalize_stream(
        df=df,
        instrument=sym_norm,
        source=f"data04/{mt_norm}/{sym_norm}/features/{fr_norm}",
        dataset="features",
        frame=fr_norm,
        payload_columns=payload_cols,
        provenance=provenance,
        window_start_ms=s_ms,
        window_end_ms=e_ms,
        cutoff_ms=cutoff_ms,
        active_start_ms=active_start_ms,
        warmup_bars=warmup_bars,
        detected_units=("ms",),
        mixed_units=False,
        partition_paths_read=tuple(str(p) for p in selected_paths),
        columns_read=read_cols,
        instrument_schedule=None,
    )


def project_memory_stream(
    raw: pd.DataFrame,
    *,
    instrument: str,
    dataset: str,
    frame: str,
    market_type: str = "perp",
    venue: str = "binance",
    start_ms: int,
    end_ms: int,
    time_unit: TimeUnit = "auto",
    allow_mixed_units: bool = False,
    availability_basis: str | None = None,
    active_start_ms: int | None = None,
    warmup_bars: int = 0,
    instrument_schedule: InstrumentFilterSchedule | None = None,
    cutoff_ms: int = DEV_CUTOFF_MS,
) -> ProjectedStream:
    """Build a verified ``ProjectedStream`` from an in-memory DataFrame (for tests & fixtures)."""
    s_ms, e_ms = enforce_dev_window(start_ms, end_ms, cutoff_ms=cutoff_ms)
    _reject_outcome_columns(list(raw.columns))

    v_norm = venue.strip().lower()
    mt_norm = normalize_market_type(market_type)
    sym_norm = normalize_symbol(instrument)
    ds_norm = normalize_dataset_kind(dataset)
    fr_norm = normalize_frame(frame, dataset=ds_norm)

    work = raw.copy()
    detected_units: set[str] = set()
    mixed_detected = False

    if ds_norm in KLINE_DATASETS:
        if "open_ms" not in work.columns:
            raise ResearchError("Kline input requires 'open_ms'")
        op_ms, u_op, m_op = normalize_timestamps_checked(
            work["open_ms"], unit=time_unit, allow_mixed_units=allow_mixed_units
        )
        detected_units.update(u_op)
        mixed_detected |= m_op
        width_ms = FRAME_MS[fr_norm]
        if "close_ms" in work.columns:
            cl_ms, u_cl, m_cl = normalize_timestamps_checked(
                work["close_ms"], unit=time_unit, allow_mixed_units=allow_mixed_units
            )
            detected_units.update(u_cl)
            mixed_detected |= m_cl
        else:
            cl_ms = op_ms + width_ms
        if "available_ms" in work.columns:
            av_ms, u_av, m_av = normalize_timestamps_checked(
                work["available_ms"], unit=time_unit, allow_mixed_units=allow_mixed_units
            )
            detected_units.update(u_av)
            mixed_detected |= m_av
        else:
            av_ms = cl_ms
        work["open_ms"] = op_ms
        work["close_ms"] = cl_ms
        work["event_time_ms"] = cl_ms
        work["available_ms"] = av_ms
        default_basis = ARCHIVE_FINAL_BAR
        time_cols = {"open_ms", "close_ms", "event_time_ms", "available_ms"}
    elif ds_norm == "funding":
        if "funding_time_ms" not in work.columns:
            raise ResearchError("Funding input requires 'funding_time_ms'")
        ft_ms, u_ft, m_ft = normalize_timestamps_checked(
            work["funding_time_ms"], unit=time_unit, allow_mixed_units=allow_mixed_units
        )
        detected_units.update(u_ft)
        mixed_detected |= m_ft
        if "available_ms" in work.columns:
            av_ms, u_av, m_av = normalize_timestamps_checked(
                work["available_ms"], unit=time_unit, allow_mixed_units=allow_mixed_units
            )
            detected_units.update(u_av)
            mixed_detected |= m_av
        else:
            av_ms = ft_ms
        work["funding_time_ms"] = ft_ms
        work["event_time_ms"] = ft_ms
        work["available_ms"] = av_ms
        default_basis = ARCHIVE_SETTLEMENT_EVENT
        time_cols = {"funding_time_ms", "event_time_ms", "available_ms"}
    else:
        if "create_time_ms" not in work.columns:
            raise ResearchError("OI metrics input requires 'create_time_ms'")
        ct_ms, u_ct, m_ct = normalize_timestamps_checked(
            work["create_time_ms"], unit=time_unit, allow_mixed_units=allow_mixed_units
        )
        detected_units.update(u_ct)
        mixed_detected |= m_ct
        if "available_ms" in work.columns:
            av_ms, u_av, m_av = normalize_timestamps_checked(
                work["available_ms"], unit=time_unit, allow_mixed_units=allow_mixed_units
            )
            detected_units.update(u_av)
            mixed_detected |= m_av
        else:
            av_ms = ct_ms + FRAME_MS[fr_norm]
        work["create_time_ms"] = ct_ms
        work["event_time_ms"] = ct_ms
        work["available_ms"] = av_ms
        default_basis = MODELED_CONSERVATIVE_LAG
        time_cols = {"create_time_ms", "event_time_ms", "available_ms"}

    payload_cols = tuple(c for c in work.columns if c not in time_cols)
    provenance = MarketProvenance(
        source_backend="memory",
        source_paths=(),
        availability_basis=availability_basis or default_basis,
        source_time_unit=(
            next(iter(detected_units))
            if len(detected_units) == 1
            else f"mixed({','.join(sorted(detected_units))})"
        ),
        cutoff_ms=cutoff_ms,
    )
    return _finalize_stream(
        df=work,
        instrument=sym_norm,
        source=f"{v_norm}/{mt_norm}/{sym_norm}/{ds_norm}/{fr_norm}",
        dataset=ds_norm,
        frame=fr_norm,
        payload_columns=payload_cols,
        provenance=provenance,
        window_start_ms=s_ms,
        window_end_ms=e_ms,
        cutoff_ms=cutoff_ms,
        active_start_ms=active_start_ms,
        warmup_bars=warmup_bars,
        detected_units=tuple(sorted(detected_units)) or ("ms",),
        mixed_units=mixed_detected,
        partition_paths_read=(),
        columns_read=tuple(work.columns),
        instrument_schedule=instrument_schedule,
    )


def align_causal_streams(
    anchor: ProjectedStream,
    auxiliaries: Mapping[str, ProjectedStream],
    *,
    max_staleness_ms: Mapping[str, int | None] | None = None,
    delayed_policy: DelayedAvailabilityPolicy = "latest_event",
    allow_exact_matches: bool = True,
    warmup_bars: int = 0,
    active_start_ms: int | None = None,
) -> AlignedStreams:
    """Causally align auxiliary streams onto an anchor stream (``aux.available_ms <= anchor.available_ms``).

    Reuses ``quant_research.ml_data.joins.asof_join_frame`` and enforces strict
    cutoff, non-lookahead, delayed-observation ordering, and gap-reset warm-up.
    """
    if warmup_bars < 0:
        raise ResearchError("warmup_bars must be non-negative")
    staleness_map = max_staleness_ms or {}
    cutoff = anchor.provenance.cutoff_ms

    joined = anchor.data.copy()
    join_cov: dict[str, JoinCoverage] = {}
    aux_prov: dict[str, MarketProvenance] = {}

    for raw_prefix, aux in auxiliaries.items():
        prefix = raw_prefix if raw_prefix.endswith("_") else f"{raw_prefix}_"
        if aux.provenance.cutoff_ms > cutoff:
            raise LookaheadError(
                f"Auxiliary stream {aux.source} cutoff ({aux.provenance.cutoff_ms}) exceeds anchor cutoff ({cutoff})"
            )
        aux_cols = [c for c in ("event_time_ms", *aux.payload_columns) if c in aux.data.columns]
        aux_frame = aux.data.loc[:, list(dict.fromkeys(["available_ms", *aux_cols]))]
        tol = staleness_map.get(raw_prefix, staleness_map.get(prefix))
        joined, cov = asof_join_frame(
            joined,
            aux_frame,
            prefix=prefix,
            on="available_ms",
            columns=aux_cols,
            max_staleness_ms=tol,
            allow_exact_matches=allow_exact_matches,
            include_age_ms=True,
            include_availability_flag=True,
            delayed_policy=delayed_policy,
            event_time_col="event_time_ms",
        )
        join_cov[prefix] = JoinCoverage(
            prefix=cov.prefix,
            partition_id=aux.source,
            matched_rows=cov.matched_rows,
            total_anchor_rows=cov.total_anchor_rows,
            match_rate=cov.match_rate,
            max_staleness_ms=cov.max_staleness_ms,
            observed_max_age_ms=cov.observed_max_age_ms,
            present=cov.present,
            delayed_policy=cov.delayed_policy,
            superseded_late_rows=cov.superseded_late_rows,
        )
        aux_prov[prefix] = aux.provenance

    n = len(joined)
    if n > 0:
        all_avail = np.ones(n, dtype=bool)
        for prefix in join_cov:
            all_avail &= joined[f"{prefix}is_available"].fillna(False).to_numpy(dtype=bool)
        joined["aligned_all_sources_available"] = all_avail

        gap_before = joined["quality_gap_before"].fillna(False).to_numpy(dtype=bool)
        is_warmup = joined["quality_is_warmup"].fillna(False).to_numpy(dtype=bool).copy()
        if active_start_ms is not None:
            is_warmup |= (
                joined["available_ms"].to_numpy(dtype="int64", copy=False) < active_start_ms
            )
        if warmup_bars > 0:
            run_len = 0
            for idx in range(n):
                if gap_before[idx] or not all_avail[idx]:
                    run_len = 1 if all_avail[idx] else 0
                else:
                    run_len += 1
                if run_len <= warmup_bars:
                    is_warmup[idx] = True
        joined["aligned_is_warmup"] = is_warmup
        joined["aligned_ready"] = (~is_warmup) & all_avail
        warmup_count = int(is_warmup.sum())
        ready_count = int(joined["aligned_ready"].sum())
    else:
        joined["aligned_all_sources_available"] = pd.Series(dtype="bool")
        joined["aligned_is_warmup"] = pd.Series(dtype="bool")
        joined["aligned_ready"] = pd.Series(dtype="bool")
        warmup_count = 0
        ready_count = 0

    return AlignedStreams(
        anchor=anchor,
        data=joined,
        join_coverage=MappingProxyType(join_cov),
        aux_provenance=MappingProxyType(aux_prov),
        warmup_rows=warmup_count,
        ready_rows=ready_count,
    )


def funding_known_mask(
    decision_ms: pd.Series,
    funding_stream: ProjectedStream,
    *,
    grace_ms: int = FUNDING_GRACE,
) -> pd.DataFrame:
    """Causally join latest known funding settlement onto decision timestamps.

    Preserves exact millisecond timestamps (no snapping) and applies DATA-04's
    cadence grace ``interval_hours * HOUR + grace_ms`` strictly to freshness of
    already-available settlements (a settlement 1..31ms in the future is never
    visible at an earlier decision clock).
    """
    if funding_stream.dataset != "funding":
        raise ResearchError("funding_known_mask requires a dataset='funding' ProjectedStream")
    dec_df = pd.DataFrame({"available_ms": decision_ms.astype("int64").reset_index(drop=True)})
    joined, _ = asof_join_frame(
        dec_df,
        funding_stream.data,
        prefix="funding_",
        on="available_ms",
        columns=("funding_time_ms", "funding_rate", "interval_hours"),
        max_staleness_ms=None,
        allow_exact_matches=True,
        include_age_ms=True,
        include_availability_flag=True,
        delayed_policy="latest_event",
        event_time_col="funding_time_ms",
    )
    age = pd.to_numeric(joined["funding_age_ms"], errors="coerce")
    ih = pd.to_numeric(joined["funding_interval_hours"], errors="coerce")
    within_cadence = (
        joined["funding_is_available"].fillna(False)
        & age.notna()
        & ih.notna()
        & (age <= ih * float(HOUR) + float(grace_ms))
    )
    joined["funding_within_cadence"] = within_cadence.astype("bool")
    return joined
