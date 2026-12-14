"""R22 S2-C streaming normalization for local Binance BTC aggTrades archives.

Streams existing compressed ZIP (or CSV) archives in bounded chunks without unpacking
uncompressed CSVs to disk, enforces exact DEV calendar cutoffs BEFORE reading files,
handles header/no-header and ms/us transitions with full microsecond precision retained,
audits duplicate/out-of-order/missing IDs and chronological cross-file boundaries, and
writes isolated daily partitioned event Parquet + derived 1s summary Parquet + manifest.

Hard boundaries:
  - Never overwrites source archives, DATA-03/04 stores, or git repository files.
  - Never claims exchange broadcast/publication availability from archive event times.
  - Never reconstructs individual constituent trades, resting quotes, or book/queue state.
  - Never computes strategy returns, forward labels, or trade outcomes.
"""

from __future__ import annotations

import gc
import hashlib
import io
import json
import re
import resource
import time
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.csv as pacsv
import pyarrow.parquet as pq

from .._common import DAY, ResearchError, timestamp
from ..ml_data.contracts import normalize_market_type, normalize_symbol
from ..ml_data.readers import _period_bounds_ms
from ..records import LookaheadError
from .market import (
    DEV_CUTOFF_MS,
    DEV_START_MS,
    enforce_dev_window,
    validate_partition_path,
)
from .s2_event_aggregate import (
    AGG_1S_SCHEMA,
    aggregate_events_to_1s,
    merge_1s_partials,
    validate_non_outcome_columns,
)

SCHEMA_VERSION = "R22_S2_EVENT_PILOT_V1"
AVAILABILITY_BASIS_ARCHIVE_EVENT = "ARCHIVE_EVENT_TIME_UNVERIFIED_RECEIPT"
SECONDS_PER_DAY = 86_400

DuplicatePolicy = Literal["drop_exact_raise_conflict", "keep", "raise"]
CutoffRowPolicy = Literal["raise", "drop"]

_ARCHIVE_DATE_RE = re.compile(r"(\d{4}-\d{2}(?:-\d{2})?)(?:\.[^.]+)?$")
_INT_TOKEN_RE = re.compile(r"^[+-]?[0-9]+$")
_UTF8_BOM = b"\xef\xbb\xbf"

_HEADER_ALIASES: Mapping[str, str] = {
    "agg_trade_id": "agg_trade_id",
    "a": "agg_trade_id",
    "price": "price",
    "p": "price",
    "quantity": "quantity",
    "qty": "quantity",
    "q": "quantity",
    "first_trade_id": "first_trade_id",
    "f": "first_trade_id",
    "last_trade_id": "last_trade_id",
    "l": "last_trade_id",
    "transact_time": "transact_time",
    "timestamp": "transact_time",
    "time": "transact_time",
    "t": "transact_time",
    "is_buyer_maker": "is_buyer_maker",
    "m": "is_buyer_maker",
    "is_best_match": "is_best_match",
    "best_match": "is_best_match",
}

_CANONICAL_CSV_7 = (
    "agg_trade_id",
    "price",
    "quantity",
    "first_trade_id",
    "last_trade_id",
    "transact_time",
    "is_buyer_maker",
)
_CANONICAL_CSV_8 = (*_CANONICAL_CSV_7, "is_best_match")

EVENT_COLUMNS: tuple[str, ...] = (
    "agg_trade_id",
    "first_trade_id",
    "last_trade_id",
    "raw_timestamp",
    "raw_time_unit",
    "event_time_us",
    "event_time_ms",
    "price",
    "quantity",
    "is_buyer_maker",
    "aggressor_side",
    "is_best_match",
)

EVENT_SCHEMA: pa.Schema = pa.schema(
    [
        pa.field("agg_trade_id", pa.int64(), nullable=False),
        pa.field("first_trade_id", pa.int64(), nullable=False),
        pa.field("last_trade_id", pa.int64(), nullable=False),
        pa.field("raw_timestamp", pa.int64(), nullable=False),
        pa.field("raw_time_unit", pa.string(), nullable=False),
        pa.field("event_time_us", pa.int64(), nullable=False),
        pa.field("event_time_ms", pa.int64(), nullable=False),
        pa.field("price", pa.float64(), nullable=False),
        pa.field("quantity", pa.float64(), nullable=False),
        pa.field("is_buyer_maker", pa.bool_(), nullable=False),
        pa.field("aggressor_side", pa.int8(), nullable=False),
        pa.field("is_best_match", pa.bool_(), nullable=True),
    ]
)


@dataclass(frozen=True, slots=True)
class ArchivePeriod:
    """Calendar period parsed from an archive filename prior to opening."""

    token: str
    start_ms: int
    end_ms: int


@dataclass(frozen=True, slots=True)
class NormalizationConfig:
    """Bounded streaming normalization configuration."""

    chunk_block_bytes: int = 8 * 1024 * 1024  # 8 MiB CSV read blocks (~120k-160k rows/chunk)
    row_group_size: int = 131_072
    compression: str = "zstd"
    compression_level: int = 3
    start_ms: int | None = None
    end_ms: int | None = None
    enforce_dev: bool = True
    dev_start_ms: int = DEV_START_MS
    cutoff_ms: int = DEV_CUTOFF_MS
    allow_mixed_units_within_file: bool = False
    on_duplicate: DuplicatePolicy = "drop_exact_raise_conflict"
    on_cutoff_row: CutoffRowPolicy = "raise"
    silence_gap_threshold_ms: int = 60_000
    max_sample_spans: int = 20
    verify_source_sha256: bool = True
    early_stop_margin_ms: int = 60_000
    write_manifest: bool = True

    def __post_init__(self) -> None:
        if self.chunk_block_bytes < 4096:
            raise ResearchError("chunk_block_bytes must be >= 4096")
        if self.row_group_size < 1:
            raise ResearchError("row_group_size must be >= 1")
        if self.silence_gap_threshold_ms <= 0:
            raise ResearchError("silence_gap_threshold_ms must be > 0")


@dataclass(frozen=True, slots=True)
class SourceFileProvenance:
    """Verified provenance and format metadata for one input archive."""

    path: str
    period_token: str | None
    sha256: str | None
    checksum_file_path: str | None
    checksum_file_matches: bool | None
    compressed_bytes: int
    uncompressed_csv_bytes: int | None
    zip_member: str | None
    has_header: bool
    column_count: int
    detected_time_units: tuple[str, ...]
    mixed_units_within_file: bool
    rows_read: int
    rows_emitted: int
    early_stopped_at_end_ms: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "period_token": self.period_token,
            "sha256": self.sha256,
            "checksum_file_path": self.checksum_file_path,
            "checksum_file_matches": self.checksum_file_matches,
            "compressed_bytes": self.compressed_bytes,
            "uncompressed_csv_bytes": self.uncompressed_csv_bytes,
            "zip_member": self.zip_member,
            "has_header": self.has_header,
            "column_count": self.column_count,
            "detected_time_units": list(self.detected_time_units),
            "mixed_units_within_file": self.mixed_units_within_file,
            "rows_read": self.rows_read,
            "rows_emitted": self.rows_emitted,
            "early_stopped_at_end_ms": self.early_stopped_at_end_ms,
        }


@dataclass(frozen=True, slots=True)
class CrossFileBoundary:
    """Observed continuity and format transition across two consecutive input archives."""

    from_file: str
    to_file: str
    prev_agg_trade_id: int
    next_agg_trade_id: int
    agg_id_delta: int
    prev_last_trade_id: int
    next_first_trade_id: int
    trade_id_delta: int
    prev_event_time_us: int
    next_event_time_us: int
    time_delta_us: int
    unit_transition: str | None
    header_transition: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "from_file": self.from_file,
            "to_file": self.to_file,
            "prev_agg_trade_id": self.prev_agg_trade_id,
            "next_agg_trade_id": self.next_agg_trade_id,
            "agg_id_delta": self.agg_id_delta,
            "prev_last_trade_id": self.prev_last_trade_id,
            "next_first_trade_id": self.next_first_trade_id,
            "trade_id_delta": self.trade_id_delta,
            "prev_event_time_us": self.prev_event_time_us,
            "next_event_time_us": self.next_event_time_us,
            "time_delta_us": self.time_delta_us,
            "unit_transition": self.unit_transition,
            "header_transition": self.header_transition,
        }


@dataclass(frozen=True, slots=True)
class EventStreamDiagnostics:
    """Complete ID, ordering, duplicate, gap, unit, and cutoff diagnostics."""

    rows_read_total: int
    rows_emitted_total: int
    rows_outside_requested_window: int
    rows_excluded_cutoff: int
    rows_dropped_exact_duplicate: int
    exact_duplicate_agg_id_count: int
    conflicting_duplicate_agg_id_count: int
    out_of_order_agg_id_count: int
    missing_agg_id_span_count: int
    missing_agg_id_total: int
    missing_agg_id_samples: tuple[Mapping[str, Any], ...]
    invalid_trade_id_span_count: int
    trade_id_overlap_count: int
    trade_id_gap_span_count: int
    trade_id_gap_total: int
    out_of_order_timestamp_count: int
    max_timestamp_regression_us: int
    same_timestamp_event_count: int
    max_inter_event_gap_us: int
    silence_gap_threshold_ms: int
    silence_gap_count: int
    silence_gap_samples: tuple[Mapping[str, Any], ...]
    detected_time_units: tuple[str, ...]
    mixed_units_within_any_file: bool
    cross_file_unit_transition_count: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "rows_read_total": self.rows_read_total,
            "rows_emitted_total": self.rows_emitted_total,
            "rows_outside_requested_window": self.rows_outside_requested_window,
            "rows_excluded_cutoff": self.rows_excluded_cutoff,
            "rows_dropped_exact_duplicate": self.rows_dropped_exact_duplicate,
            "exact_duplicate_agg_id_count": self.exact_duplicate_agg_id_count,
            "conflicting_duplicate_agg_id_count": self.conflicting_duplicate_agg_id_count,
            "out_of_order_agg_id_count": self.out_of_order_agg_id_count,
            "missing_agg_id_span_count": self.missing_agg_id_span_count,
            "missing_agg_id_total": self.missing_agg_id_total,
            "missing_agg_id_samples": [dict(x) for x in self.missing_agg_id_samples],
            "invalid_trade_id_span_count": self.invalid_trade_id_span_count,
            "trade_id_overlap_count": self.trade_id_overlap_count,
            "trade_id_gap_span_count": self.trade_id_gap_span_count,
            "trade_id_gap_total": self.trade_id_gap_total,
            "out_of_order_timestamp_count": self.out_of_order_timestamp_count,
            "max_timestamp_regression_us": self.max_timestamp_regression_us,
            "same_timestamp_event_count": self.same_timestamp_event_count,
            "max_inter_event_gap_us": self.max_inter_event_gap_us,
            "silence_gap_threshold_ms": self.silence_gap_threshold_ms,
            "silence_gap_count": self.silence_gap_count,
            "silence_gap_samples": [dict(x) for x in self.silence_gap_samples],
            "detected_time_units": list(self.detected_time_units),
            "mixed_units_within_any_file": self.mixed_units_within_any_file,
            "cross_file_unit_transition_count": self.cross_file_unit_transition_count,
        }


@dataclass(frozen=True, slots=True)
class DailyPartitionEntry:
    """Manifest entry for one UTC daily event + derived 1s partition pair."""

    date_utc: str
    event_path: str
    event_sha256: str
    event_bytes: int
    event_rows: int
    individual_trades_spanned: int
    agg_1s_path: str
    agg_1s_sha256: str
    agg_1s_bytes: int
    agg_1s_rows: int
    empty_seconds: int
    min_event_time_us: int
    max_event_time_us: int
    min_agg_trade_id: int
    max_agg_trade_id: int
    taker_buy_agg_count: int
    taker_sell_agg_count: int
    total_volume: float
    total_quote_volume: float
    taker_buy_volume: float
    taker_sell_volume: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "date_utc": self.date_utc,
            "event_path": self.event_path,
            "event_sha256": self.event_sha256,
            "event_bytes": self.event_bytes,
            "event_rows": self.event_rows,
            "individual_trades_spanned": self.individual_trades_spanned,
            "agg_1s_path": self.agg_1s_path,
            "agg_1s_sha256": self.agg_1s_sha256,
            "agg_1s_bytes": self.agg_1s_bytes,
            "agg_1s_rows": self.agg_1s_rows,
            "empty_seconds": self.empty_seconds,
            "min_event_time_us": self.min_event_time_us,
            "max_event_time_us": self.max_event_time_us,
            "min_agg_trade_id": self.min_agg_trade_id,
            "max_agg_trade_id": self.max_agg_trade_id,
            "taker_buy_agg_count": self.taker_buy_agg_count,
            "taker_sell_agg_count": self.taker_sell_agg_count,
            "total_volume": round(self.total_volume, 8),
            "total_quote_volume": round(self.total_quote_volume, 6),
            "taker_buy_volume": round(self.taker_buy_volume, 8),
            "taker_sell_volume": round(self.taker_sell_volume, 8),
        }


@dataclass(frozen=True, slots=True)
class NormalizationRunManifest:
    """Complete self-contained manifest for an isolated S2-C event normalization run."""

    schema_version: str
    symbol: str
    market_type: str
    output_root: str
    dev_start_ms: int
    cutoff_ms: int
    requested_start_ms: int | None
    requested_end_ms: int | None
    availability_basis: str
    sources: tuple[SourceFileProvenance, ...]
    cross_file_boundaries: tuple[CrossFileBoundary, ...]
    diagnostics: EventStreamDiagnostics
    partitions: tuple[DailyPartitionEntry, ...]
    wall_s: float
    cpu_s: float
    peak_rss_mib: float
    temp_disk_bytes: int
    total_compressed_input_bytes: int
    total_uncompressed_csv_bytes: int | None
    total_event_output_bytes: int
    total_agg_1s_output_bytes: int
    semantics: Mapping[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "symbol": self.symbol,
            "market_type": self.market_type,
            "output_root": self.output_root,
            "dev_start_ms": self.dev_start_ms,
            "cutoff_ms": self.cutoff_ms,
            "requested_start_ms": self.requested_start_ms,
            "requested_end_ms": self.requested_end_ms,
            "availability_basis": self.availability_basis,
            "sources": [s.as_dict() for s in self.sources],
            "cross_file_boundaries": [b.as_dict() for b in self.cross_file_boundaries],
            "diagnostics": self.diagnostics.as_dict(),
            "partitions": [p.as_dict() for p in self.partitions],
            "resources": {
                "wall_s": round(self.wall_s, 4),
                "cpu_s": round(self.cpu_s, 4),
                "peak_rss_mib": round(self.peak_rss_mib, 2),
                "temp_disk_bytes": self.temp_disk_bytes,
                "total_compressed_input_bytes": self.total_compressed_input_bytes,
                "total_uncompressed_csv_bytes": self.total_uncompressed_csv_bytes,
                "total_event_output_bytes": self.total_event_output_bytes,
                "total_agg_1s_output_bytes": self.total_agg_1s_output_bytes,
            },
            "semantics": dict(self.semantics),
        }


def parse_archive_period(path: Path | str) -> ArchivePeriod | None:
    """Extract calendar period ``YYYY-MM`` or ``YYYY-MM-DD`` from an archive filename."""
    name = Path(path).name
    stem = name[:-4] if name.lower().endswith(".zip") else Path(name).stem
    match = _ARCHIVE_DATE_RE.search(stem)
    if match is None:
        return None
    token = match.group(1)
    p_start, p_end = _period_bounds_ms(token)
    return ArchivePeriod(token=token, start_ms=p_start, end_ms=p_end)


def validate_event_archive_path(
    path: Path | str,
    *,
    enforce_dev: bool = True,
    dev_start_ms: int = DEV_START_MS,
    cutoff_ms: int = DEV_CUTOFF_MS,
) -> tuple[Path, ArchivePeriod | None]:
    """Enforce path safety and exact DEV calendar cutoff BEFORE opening an archive."""
    resolved = validate_partition_path(path, cutoff_ms=cutoff_ms)
    period = parse_archive_period(resolved)
    if period is not None:
        if period.start_ms >= cutoff_ms:
            raise LookaheadError(
                f"Archive {resolved.name!r} period {period.token!r} starts at/after cutoff "
                f"({cutoff_ms}); rejected before read"
            )
        if enforce_dev and period.end_ms <= dev_start_ms:
            raise ResearchError(
                f"Archive {resolved.name!r} period {period.token!r} ends at/before DEV start "
                f"({dev_start_ms}); rejected before read"
            )
    return resolved, period


def validate_output_root_isolated(
    output_root: Path | str,
    source_paths: Sequence[Path],
    *,
    cutoff_ms: int = DEV_CUTOFF_MS,
) -> Path:
    """Ensure pilot outputs stay strictly isolated from source archives, active stores, and git."""
    resolved = validate_partition_path(output_root, cutoff_ms=cutoff_ms)
    forbidden_shared = Path("/root/workspace/quant/data/active").resolve()
    if resolved == forbidden_shared or resolved.is_relative_to(forbidden_shared):
        raise ResearchError(f"Output root must not target shared data store: {resolved}")

    for src in source_paths:
        src_parent = src.resolve().parent
        if resolved == src_parent or resolved.is_relative_to(src_parent):
            raise ResearchError(
                f"Output root {resolved} overlaps source archive directory {src_parent}"
            )

    for ancestor in (resolved, *resolved.parents):
        if (ancestor / ".git").exists():
            raise ResearchError(
                f"Output root {resolved} must not reside inside a Git checkout ({ancestor})"
            )
    return resolved


def _stream_sha256(path: Path, *, chunk_bytes: int = 4 * 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            buf = f.read(chunk_bytes)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def _check_adjacent_checksum(path: Path, computed_sha256: str) -> tuple[str | None, bool | None]:
    checksum_path = Path(f"{path}.CHECKSUM")
    if not checksum_path.is_file():
        return None, None
    text = checksum_path.read_text(encoding="utf-8", errors="replace").strip()
    if not text:
        return str(checksum_path), False
    expected = text.split()[0].strip().lower()
    return str(checksum_path), expected == computed_sha256.lower()


def _classify_scalar_unit_int64(val: int) -> str:
    if val < 0:
        raise ResearchError(f"Negative epoch timestamp is invalid: {val}")
    if 1_000_000_000 <= val < 100_000_000_000:
        return "s"
    if 1_000_000_000_000 <= val < 100_000_000_000_000:
        return "ms"
    if 1_000_000_000_000_000 <= val < 100_000_000_000_000_000:
        return "us"
    if val >= 1_000_000_000_000_000_000:
        return "ns"
    raise ResearchError(f"Unsupported epoch timestamp magnitude: {val}")


def detect_timestamp_units_int64(
    raw_ts: np.ndarray,
    *,
    allow_mixed_units: bool = False,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, tuple[str, ...], bool]:
    """Convert raw int64 epoch timestamps to (event_time_us, event_time_ms, unit_array).

    Retains full microsecond precision in pure int64 (never casts through float64).
    """
    arr = np.asarray(raw_ts, dtype="int64")
    if arr.size == 0:
        empty_i64 = np.empty(0, dtype="int64")
        empty_u = np.empty(0, dtype=object)
        return empty_i64, empty_i64, empty_u, (), False

    min_v = int(arr.min())
    max_v = int(arr.max())
    if min_v < 0:
        raise ResearchError(f"Negative epoch timestamp detected: {min_v}")

    min_u = _classify_scalar_unit_int64(min_v)
    max_u = _classify_scalar_unit_int64(max_v)
    if min_u == max_u:
        if min_u == "s":
            ev_us = arr * 1_000_000
            ev_ms = arr * 1_000
        elif min_u == "ms":
            ev_us = arr * 1_000
            ev_ms = arr
        elif min_u == "us":
            ev_us = arr
            ev_ms = arr // 1_000
        else:
            ev_us = arr // 1_000
            ev_ms = arr // 1_000_000
        unit_arr = np.full(arr.size, min_u, dtype=object)
        return ev_us, ev_ms, unit_arr, (min_u,), False

    # Mixed units within the same array.
    mask_s = (arr >= 1_000_000_000) & (arr < 100_000_000_000)
    mask_ms = (arr >= 1_000_000_000_000) & (arr < 100_000_000_000_000)
    mask_us = (arr >= 1_000_000_000_000_000) & (arr < 100_000_000_000_000_000)
    mask_ns = arr >= 1_000_000_000_000_000_000
    covered = mask_s | mask_ms | mask_us | mask_ns
    if not covered.all():
        bad_val = int(arr[~covered][0])
        raise ResearchError(f"Unsupported epoch timestamp magnitude: {bad_val}")

    units_seen = tuple(
        u for u, m in (("s", mask_s), ("ms", mask_ms), ("us", mask_us), ("ns", mask_ns)) if m.any()
    )
    if not allow_mixed_units:
        raise ResearchError(
            f"Mixed timestamp units detected within chunk ({', '.join(units_seen)}); "
            "set allow_mixed_units_within_file=True to normalize row-by-row"
        )

    ev_us = np.empty_like(arr)
    ev_ms = np.empty_like(arr)
    unit_arr = np.empty(arr.size, dtype=object)
    if mask_s.any():
        ev_us[mask_s] = arr[mask_s] * 1_000_000
        ev_ms[mask_s] = arr[mask_s] * 1_000
        unit_arr[mask_s] = "s"
    if mask_ms.any():
        ev_us[mask_ms] = arr[mask_ms] * 1_000
        ev_ms[mask_ms] = arr[mask_ms]
        unit_arr[mask_ms] = "ms"
    if mask_us.any():
        ev_us[mask_us] = arr[mask_us]
        ev_ms[mask_us] = arr[mask_us] // 1_000
        unit_arr[mask_us] = "us"
    if mask_ns.any():
        ev_us[mask_ns] = arr[mask_ns] // 1_000
        ev_ms[mask_ns] = arr[mask_ns] // 1_000_000
        unit_arr[mask_ns] = "ns"
    return ev_us, ev_ms, unit_arr, units_seen, True


def _inspect_csv_header(
    buffered: io.BufferedReader,
) -> tuple[bool, tuple[str, ...], bool]:
    """Peek the first line of a buffered CSV stream without seeking.

    Returns ``(has_header, canonical_column_names, is_empty)``.
    """
    peek_bytes = buffered.peek(8192)
    if not peek_bytes:
        return False, (), True
    if peek_bytes.startswith(_UTF8_BOM):
        buffered.read(len(_UTF8_BOM))
        peek_bytes = buffered.peek(8192)
        if not peek_bytes:
            return False, (), True

    newline_idx = peek_bytes.find(b"\n")
    first_raw = peek_bytes[:newline_idx] if newline_idx >= 0 else peek_bytes
    first_line = first_raw.decode("utf-8", errors="strict").strip()
    if not first_line:
        return False, (), True

    tokens = [tok.strip() for tok in first_line.split(",")]
    if len(tokens) not in (7, 8):
        raise ResearchError(
            f"Unsupported aggTrades CSV column count ({len(tokens)}); expected 7 or 8"
        )

    if _INT_TOKEN_RE.fullmatch(tokens[0]):
        cols = _CANONICAL_CSV_7 if len(tokens) == 7 else _CANONICAL_CSV_8
        return False, cols, False

    mapped: list[str] = []
    for tok in tokens:
        canon = _HEADER_ALIASES.get(tok.strip().lower())
        if canon is None:
            raise ResearchError(f"Unrecognized aggTrades header column: {tok!r}")
        mapped.append(canon)
    validate_non_outcome_columns(mapped)
    expected_prefix = list(_CANONICAL_CSV_7)
    if mapped[:7] != expected_prefix:
        raise ResearchError(
            f"Unexpected aggTrades header order {mapped}; expected prefix {expected_prefix}"
        )
    if len(mapped) == 8 and mapped[7] != "is_best_match":
        raise ResearchError(f"Unexpected 8th column {mapped[7]!r}; expected 'is_best_match'")
    return True, tuple(mapped), False


class _StreamAuditor:
    """Incremental chunk- and cross-file-aware auditor for aggTrades streams."""

    def __init__(self, config: NormalizationConfig) -> None:
        self.cfg = config
        self.rows_read_total = 0
        self.rows_emitted_total = 0
        self.rows_outside_requested_window = 0
        self.rows_excluded_cutoff = 0
        self.rows_dropped_exact_duplicate = 0

        self.exact_duplicate_agg_id_count = 0
        self.conflicting_duplicate_agg_id_count = 0
        self.out_of_order_agg_id_count = 0
        self.missing_agg_id_span_count = 0
        self.missing_agg_id_total = 0
        self.missing_agg_id_samples: list[dict[str, Any]] = []

        self.invalid_trade_id_span_count = 0
        self.trade_id_overlap_count = 0
        self.trade_id_gap_span_count = 0
        self.trade_id_gap_total = 0

        self.out_of_order_timestamp_count = 0
        self.max_timestamp_regression_us = 0
        self.same_timestamp_event_count = 0
        self.max_inter_event_gap_us = 0
        self.silence_gap_count = 0
        self.silence_gap_samples: list[dict[str, Any]] = []

        self.detected_units: set[str] = set()
        self.mixed_units_within_any_file = False
        self.cross_file_boundaries: list[CrossFileBoundary] = []
        self.cross_file_unit_transition_count = 0

        self.prev_agg_id: int | None = None
        self.prev_first_tid: int | None = None
        self.prev_last_tid: int | None = None
        self.prev_ev_us: int | None = None
        self.prev_raw_ts: int | None = None
        self.prev_price: float | None = None
        self.prev_qty: float | None = None
        self.prev_ibm: bool | None = None

        self.prev_file_path: str | None = None
        self.prev_file_last_unit: str | None = None
        self.prev_file_has_header: bool | None = None
        self._pending_boundary_from: tuple[str, str | None, bool | None] | None = None

        # Bounded recent-ID cache to detect non-adjacent duplicates when IDs arrive out of order.
        self._recent_ids: dict[int, tuple[float, float, int, int, int, bool]] = {}

    def start_file(self, path: str, has_header: bool) -> None:
        if self.prev_file_path is not None and self.prev_agg_id is not None:
            self._pending_boundary_from = (
                self.prev_file_path,
                self.prev_file_last_unit,
                self.prev_file_has_header,
            )
        self._current_file_path = path
        self._current_file_has_header = has_header

    def finish_file(self, last_unit: str | None) -> None:
        if self.prev_agg_id is not None:
            self.prev_file_path = self._current_file_path
            self.prev_file_last_unit = last_unit
            self.prev_file_has_header = self._current_file_has_header

    def audit_and_filter_chunk(
        self,
        *,
        agg_id: np.ndarray,
        first_tid: np.ndarray,
        last_tid: np.ndarray,
        raw_ts: np.ndarray,
        unit_arr: np.ndarray,
        ev_us: np.ndarray,
        price: np.ndarray,
        qty: np.ndarray,
        ibm: np.ndarray,
    ) -> np.ndarray:
        """Audit ID/timestamp invariants and return boolean keep-mask for emitted rows."""
        n = agg_id.size
        if n == 0:
            return np.empty(0, dtype=bool)

        invalid_spans = int((last_tid < first_tid).sum())
        if invalid_spans > 0:
            self.invalid_trade_id_span_count += invalid_spans
            raise ResearchError(
                f"Invalid aggTrades trade ID span (last_trade_id < first_trade_id) "
                f"in {invalid_spans} rows"
            )

        if not (np.isfinite(price).all() and (price > 0.0).all()):
            raise ResearchError("Non-finite or non-positive price detected in aggTrades stream")
        if not (np.isfinite(qty).all() and (qty >= 0.0).all()):
            raise ResearchError("Non-finite or negative quantity detected in aggTrades stream")

        # Record cross-file boundary if this is the first emitted chunk of a subsequent file.
        if self._pending_boundary_from is not None and self.prev_agg_id is not None:
            from_path, from_unit, from_header = self._pending_boundary_from
            to_unit = str(unit_arr[0])
            unit_trans = (
                f"{from_unit}->{to_unit}"
                if from_unit is not None and from_unit != to_unit
                else None
            )
            if unit_trans is not None:
                self.cross_file_unit_transition_count += 1
            header_trans = (
                f"{from_header}->{self._current_file_has_header}"
                if from_header is not None and from_header != self._current_file_has_header
                else None
            )
            assert self.prev_last_tid is not None and self.prev_ev_us is not None
            self.cross_file_boundaries.append(
                CrossFileBoundary(
                    from_file=from_path,
                    to_file=self._current_file_path,
                    prev_agg_trade_id=int(self.prev_agg_id),
                    next_agg_trade_id=int(agg_id[0]),
                    agg_id_delta=int(agg_id[0]) - int(self.prev_agg_id),
                    prev_last_trade_id=int(self.prev_last_tid),
                    next_first_trade_id=int(first_tid[0]),
                    trade_id_delta=int(first_tid[0]) - int(self.prev_last_tid),
                    prev_event_time_us=int(self.prev_ev_us),
                    next_event_time_us=int(ev_us[0]),
                    time_delta_us=int(ev_us[0]) - int(self.prev_ev_us),
                    unit_transition=unit_trans,
                    header_transition=header_trans,
                )
            )
            self._pending_boundary_from = None

        # Fast vectorized consecutive checks (including chunk boundary from prev_*).
        keep = np.ones(n, dtype=bool)
        if self.prev_agg_id is None:
            agg_deltas = np.diff(agg_id)
            tid_deltas = first_tid[1:] - last_tid[:-1]
            ts_deltas = np.diff(ev_us)
            idx_offset = 1
        else:
            agg_deltas = np.empty(n, dtype="int64")
            agg_deltas[0] = agg_id[0] - self.prev_agg_id
            agg_deltas[1:] = np.diff(agg_id)

            tid_deltas = np.empty(n, dtype="int64")
            tid_deltas[0] = first_tid[0] - int(self.prev_last_tid or 0)
            tid_deltas[1:] = first_tid[1:] - last_tid[:-1]

            ts_deltas = np.empty(n, dtype="int64")
            ts_deltas[0] = ev_us[0] - int(self.prev_ev_us or 0)
            ts_deltas[1:] = np.diff(ev_us)
            idx_offset = 0

        # Timestamp diagnostics (vectorized).
        if ts_deltas.size > 0:
            neg_ts = ts_deltas < 0
            if neg_ts.any():
                self.out_of_order_timestamp_count += int(neg_ts.sum())
                reg = int((-ts_deltas[neg_ts]).max())
                self.max_timestamp_regression_us = max(self.max_timestamp_regression_us, reg)
            self.same_timestamp_event_count += int((ts_deltas == 0).sum())
            max_gap = int(ts_deltas.max())
            self.max_inter_event_gap_us = max(self.max_inter_event_gap_us, max_gap)

            thresh_us = self.cfg.silence_gap_threshold_ms * 1_000
            big_gaps = np.flatnonzero(ts_deltas >= thresh_us)
            if big_gaps.size > 0:
                self.silence_gap_count += int(big_gaps.size)
                for pos in big_gaps.tolist():
                    if len(self.silence_gap_samples) >= self.cfg.max_sample_spans:
                        break
                    curr_i = pos + idx_offset
                    prev_t = int(self.prev_ev_us) if curr_i == 0 else int(ev_us[curr_i - 1])
                    prev_a = int(self.prev_agg_id) if curr_i == 0 else int(agg_id[curr_i - 1])
                    self.silence_gap_samples.append(
                        {
                            "prev_agg_trade_id": prev_a,
                            "next_agg_trade_id": int(agg_id[curr_i]),
                            "prev_event_time_us": prev_t,
                            "next_event_time_us": int(ev_us[curr_i]),
                            "gap_ms": round(float(ts_deltas[pos]) / 1000.0, 3),
                        }
                    )

        # Missing agg_trade_id spans (vectorized).
        if agg_deltas.size > 0:
            gap_pos = np.flatnonzero(agg_deltas > 1)
            if gap_pos.size > 0:
                self.missing_agg_id_span_count += int(gap_pos.size)
                self.missing_agg_id_total += int((agg_deltas[gap_pos] - 1).sum())
                for pos in gap_pos.tolist():
                    if len(self.missing_agg_id_samples) >= self.cfg.max_sample_spans:
                        break
                    curr_i = pos + idx_offset
                    prev_a = int(self.prev_agg_id) if curr_i == 0 else int(agg_id[curr_i - 1])
                    prev_t = int(self.prev_ev_us) if curr_i == 0 else int(ev_us[curr_i - 1])
                    self.missing_agg_id_samples.append(
                        {
                            "prev_agg_trade_id": prev_a,
                            "next_agg_trade_id": int(agg_id[curr_i]),
                            "missing_count": int(agg_deltas[pos] - 1),
                            "prev_event_time_us": prev_t,
                            "next_event_time_us": int(ev_us[curr_i]),
                        }
                    )

            # Individual trade ID continuity where agg_trade_id strictly advances.
            adv_mask = agg_deltas > 0
            if adv_mask.any():
                adv_tid = tid_deltas[adv_mask]
                overlap_cnt = int((adv_tid <= 0).sum())
                if overlap_cnt > 0:
                    self.trade_id_overlap_count += overlap_cnt
                tid_gap_mask = adv_tid > 1
                if tid_gap_mask.any():
                    self.trade_id_gap_span_count += int(tid_gap_mask.sum())
                    self.trade_id_gap_total += int((adv_tid[tid_gap_mask] - 1).sum())

            # Duplicate & out-of-order agg_trade_id handling (rare path -> exact inspection).
            non_inc = np.flatnonzero(agg_deltas <= 0)
            if non_inc.size > 0:
                # Seed lookback dictionary with chunk rows preceding disorder for non-adjacent checks.
                has_disorder = bool((agg_deltas < 0).any())
                seen: dict[int, tuple[float, float, int, int, int, bool]] = dict(self._recent_ids)
                if self.prev_agg_id is not None:
                    seen[int(self.prev_agg_id)] = (
                        float(self.prev_price or 0.0),
                        float(self.prev_qty or 0.0),
                        int(self.prev_first_tid or 0),
                        int(self.prev_last_tid or 0),
                        int(self.prev_raw_ts or 0),
                        bool(self.prev_ibm),
                    )
                if has_disorder:
                    # Walk chunk rows carefully to classify exact vs conflicting duplicates
                    # and out-of-order agg_ids cleanly.
                    prev_a_loop = self.prev_agg_id
                    for i in range(n):
                        aid = int(agg_id[i])
                        payload = (
                            float(price[i]),
                            float(qty[i]),
                            int(first_tid[i]),
                            int(last_tid[i]),
                            int(raw_ts[i]),
                            bool(ibm[i]),
                        )
                        if prev_a_loop is not None and aid < prev_a_loop:
                            self.out_of_order_agg_id_count += 1
                        if aid in seen:
                            if seen[aid] == payload:
                                self.exact_duplicate_agg_id_count += 1
                                if self.cfg.on_duplicate == "raise":
                                    raise ResearchError(
                                        f"Duplicate agg_trade_id={aid} rejected (on_duplicate='raise')"
                                    )
                                if self.cfg.on_duplicate == "drop_exact_raise_conflict":
                                    keep[i] = False
                                    self.rows_dropped_exact_duplicate += 1
                            else:
                                self.conflicting_duplicate_agg_id_count += 1
                                if self.cfg.on_duplicate in ("raise", "drop_exact_raise_conflict"):
                                    raise ResearchError(
                                        f"Conflicting duplicate agg_trade_id={aid}: "
                                        f"prev={seen[aid]} vs curr={payload}"
                                    )
                        else:
                            seen[aid] = payload
                        if keep[i]:
                            prev_a_loop = aid
                    # Retain bounded recent tail (last 4096 IDs) for cross-chunk disorder checks.
                    tail_keys = list(seen.keys())[-4096:]
                    self._recent_ids = {k: seen[k] for k in tail_keys}
                else:
                    # Adjacent duplicates only (agg_deltas == 0, no negative deltas).
                    for pos in non_inc.tolist():
                        curr_i = pos + idx_offset
                        aid = int(agg_id[curr_i])
                        curr_payload = (
                            float(price[curr_i]),
                            float(qty[curr_i]),
                            int(first_tid[curr_i]),
                            int(last_tid[curr_i]),
                            int(raw_ts[curr_i]),
                            bool(ibm[curr_i]),
                        )
                        if curr_i == 0:
                            prev_payload = (
                                float(self.prev_price or 0.0),
                                float(self.prev_qty or 0.0),
                                int(self.prev_first_tid or 0),
                                int(self.prev_last_tid or 0),
                                int(self.prev_raw_ts or 0),
                                bool(self.prev_ibm),
                            )
                        else:
                            prev_payload = (
                                float(price[curr_i - 1]),
                                float(qty[curr_i - 1]),
                                int(first_tid[curr_i - 1]),
                                int(last_tid[curr_i - 1]),
                                int(raw_ts[curr_i - 1]),
                                bool(ibm[curr_i - 1]),
                            )
                        if curr_payload == prev_payload:
                            self.exact_duplicate_agg_id_count += 1
                            if self.cfg.on_duplicate == "raise":
                                raise ResearchError(
                                    f"Duplicate agg_trade_id={aid} rejected (on_duplicate='raise')"
                                )
                            if self.cfg.on_duplicate == "drop_exact_raise_conflict":
                                keep[curr_i] = False
                                self.rows_dropped_exact_duplicate += 1
                        else:
                            self.conflicting_duplicate_agg_id_count += 1
                            if self.cfg.on_duplicate in ("raise", "drop_exact_raise_conflict"):
                                raise ResearchError(
                                    f"Conflicting duplicate agg_trade_id={aid}: "
                                    f"prev={prev_payload} vs curr={curr_payload}"
                                )

        # Advance state from the last kept row in this chunk.
        kept_idx = np.flatnonzero(keep)
        if kept_idx.size > 0:
            last_i = int(kept_idx[-1])
            self.prev_agg_id = int(agg_id[last_i])
            self.prev_first_tid = int(first_tid[last_i])
            self.prev_last_tid = int(last_tid[last_i])
            self.prev_ev_us = int(ev_us[last_i])
            self.prev_raw_ts = int(raw_ts[last_i])
            self.prev_price = float(price[last_i])
            self.prev_qty = float(qty[last_i])
            self.prev_ibm = bool(ibm[last_i])
            # Keep last 64 IDs in bounded lookback cache.
            tail_idx = kept_idx[-64:]
            self._recent_ids = {
                int(agg_id[j]): (
                    float(price[j]),
                    float(qty[j]),
                    int(first_tid[j]),
                    int(last_tid[j]),
                    int(raw_ts[j]),
                    bool(ibm[j]),
                )
                for j in tail_idx.tolist()
            }
        return keep

    def finalize(self) -> EventStreamDiagnostics:
        return EventStreamDiagnostics(
            rows_read_total=self.rows_read_total,
            rows_emitted_total=self.rows_emitted_total,
            rows_outside_requested_window=self.rows_outside_requested_window,
            rows_excluded_cutoff=self.rows_excluded_cutoff,
            rows_dropped_exact_duplicate=self.rows_dropped_exact_duplicate,
            exact_duplicate_agg_id_count=self.exact_duplicate_agg_id_count,
            conflicting_duplicate_agg_id_count=self.conflicting_duplicate_agg_id_count,
            out_of_order_agg_id_count=self.out_of_order_agg_id_count,
            missing_agg_id_span_count=self.missing_agg_id_span_count,
            missing_agg_id_total=self.missing_agg_id_total,
            missing_agg_id_samples=tuple(self.missing_agg_id_samples),
            invalid_trade_id_span_count=self.invalid_trade_id_span_count,
            trade_id_overlap_count=self.trade_id_overlap_count,
            trade_id_gap_span_count=self.trade_id_gap_span_count,
            trade_id_gap_total=self.trade_id_gap_total,
            out_of_order_timestamp_count=self.out_of_order_timestamp_count,
            max_timestamp_regression_us=self.max_timestamp_regression_us,
            same_timestamp_event_count=self.same_timestamp_event_count,
            max_inter_event_gap_us=self.max_inter_event_gap_us,
            silence_gap_threshold_ms=self.cfg.silence_gap_threshold_ms,
            silence_gap_count=self.silence_gap_count,
            silence_gap_samples=tuple(self.silence_gap_samples),
            detected_time_units=tuple(sorted(self.detected_units)),
            mixed_units_within_any_file=self.mixed_units_within_any_file,
            cross_file_unit_transition_count=self.cross_file_unit_transition_count,
        )


@dataclass
class _OpenDayState:
    day_index: int
    date_utc: str
    event_path: Path
    agg_1s_path: Path
    writer: pq.ParquetWriter
    partials_1s: list[pd.DataFrame] = field(default_factory=list)
    event_rows: int = 0
    individual_trades_spanned: int = 0
    min_ev_us: int | None = None
    max_ev_us: int | None = None
    min_agg_id: int | None = None
    max_agg_id: int | None = None
    taker_buy_agg: int = 0
    taker_sell_agg: int = 0
    total_volume: float = 0.0
    total_quote_volume: float = 0.0
    taker_buy_volume: float = 0.0
    taker_sell_volume: float = 0.0


class _DailyPartitionManager:
    """Streaming daily Parquet writer for events and derived 1s summaries."""

    def __init__(
        self,
        *,
        output_root: Path,
        symbol: str,
        market_type: str,
        config: NormalizationConfig,
    ) -> None:
        self.output_root = output_root
        self.symbol = symbol
        self.market_type = market_type
        self.cfg = config
        self._open: dict[int, _OpenDayState] = {}
        self._closed: list[DailyPartitionEntry] = []
        self._max_day_seen: int = -1
        self._seq_counter: int = 0

    def _day_to_date(self, day_idx: int) -> str:
        return datetime.fromtimestamp(day_idx * SECONDS_PER_DAY, tz=UTC).strftime("%Y-%m-%d")

    def _get_or_open(self, day_idx: int) -> _OpenDayState:
        state = self._open.get(day_idx)
        if state is not None:
            return state
        date_utc = self._day_to_date(day_idx)
        ev_dir = (
            self.output_root
            / "events"
            / f"market={self.market_type}"
            / f"symbol={self.symbol}"
            / f"date={date_utc}"
        )
        s1_dir = (
            self.output_root
            / "agg_1s"
            / f"market={self.market_type}"
            / f"symbol={self.symbol}"
            / f"date={date_utc}"
        )
        ev_dir.mkdir(parents=True, exist_ok=True)
        s1_dir.mkdir(parents=True, exist_ok=True)
        ev_path = ev_dir / "part-000.parquet"
        s1_path = s1_dir / "part-000.parquet"
        writer = pq.ParquetWriter(
            ev_path,
            EVENT_SCHEMA,
            compression=self.cfg.compression,
            compression_level=self.cfg.compression_level,
            write_statistics=True,
        )
        state = _OpenDayState(
            day_index=day_idx,
            date_utc=date_utc,
            event_path=ev_path,
            agg_1s_path=s1_path,
            writer=writer,
        )
        self._open[day_idx] = state
        return state

    def write_chunk(self, df: pd.DataFrame) -> None:
        if df.empty:
            return
        day_indices = df["event_time_ms"].to_numpy(dtype="int64", copy=False) // DAY
        unique_days = np.unique(day_indices)
        for day_idx_np in unique_days:
            day_idx = int(day_idx_np)
            sub = df if unique_days.size == 1 else df.loc[day_indices == day_idx]
            state = self._get_or_open(day_idx)
            tbl = pa.Table.from_pandas(
                sub[list(EVENT_COLUMNS)], schema=EVENT_SCHEMA, preserve_index=False
            )
            state.writer.write_table(tbl, row_group_size=self.cfg.row_group_size)

            partial = aggregate_events_to_1s(sub, seq_offset=self._seq_counter, include_seq=True)
            self._seq_counter += len(sub)
            state.partials_1s.append(partial)

            n = len(sub)
            first_tid = sub["first_trade_id"].to_numpy(dtype="int64", copy=False)
            last_tid = sub["last_trade_id"].to_numpy(dtype="int64", copy=False)
            ev_us = sub["event_time_us"].to_numpy(dtype="int64", copy=False)
            agg_id = sub["agg_trade_id"].to_numpy(dtype="int64", copy=False)
            price = sub["price"].to_numpy(dtype="float64", copy=False)
            qty = sub["quantity"].to_numpy(dtype="float64", copy=False)
            ibm = sub["is_buyer_maker"].to_numpy(dtype=bool, copy=False)

            state.event_rows += n
            state.individual_trades_spanned += int((last_tid - first_tid + 1).sum())
            c_min_t, c_max_t = int(ev_us.min()), int(ev_us.max())
            state.min_ev_us = c_min_t if state.min_ev_us is None else min(state.min_ev_us, c_min_t)
            state.max_ev_us = c_max_t if state.max_ev_us is None else max(state.max_ev_us, c_max_t)
            c_min_a, c_max_a = int(agg_id.min()), int(agg_id.max())
            state.min_agg_id = (
                c_min_a if state.min_agg_id is None else min(state.min_agg_id, c_min_a)
            )
            state.max_agg_id = (
                c_max_a if state.max_agg_id is None else max(state.max_agg_id, c_max_a)
            )
            buy_mask = ~ibm
            state.taker_buy_agg += int(buy_mask.sum())
            state.taker_sell_agg += int(ibm.sum())
            state.total_volume += float(qty.sum())
            state.total_quote_volume += float((price * qty).sum())
            state.taker_buy_volume += float(qty[buy_mask].sum())
            state.taker_sell_volume += float(qty[ibm].sum())

            self._max_day_seen = max(self._max_day_seen, day_idx)

        # Flush days strictly behind the 1-day jitter watermark to keep RSS flat.
        to_flush = sorted(d for d in self._open if d < self._max_day_seen - 1)
        for d in to_flush:
            self._close_day(d)

    def _close_day(self, day_idx: int) -> None:
        state = self._open.pop(day_idx)
        state.writer.close()
        merged_1s = merge_1s_partials(state.partials_1s)
        state.partials_1s.clear()
        s1_tbl = pa.Table.from_pandas(merged_1s, schema=AGG_1S_SCHEMA, preserve_index=False)
        pq.write_table(
            s1_tbl,
            state.agg_1s_path,
            compression=self.cfg.compression,
            compression_level=self.cfg.compression_level,
            row_group_size=min(self.cfg.row_group_size, 32_768),
            write_statistics=True,
        )
        agg_1s_rows = len(merged_1s)
        del merged_1s, s1_tbl
        gc.collect()
        pa.default_memory_pool().release_unused()
        ev_bytes = state.event_path.stat().st_size
        s1_bytes = state.agg_1s_path.stat().st_size
        self._closed.append(
            DailyPartitionEntry(
                date_utc=state.date_utc,
                event_path=str(state.event_path),
                event_sha256=_stream_sha256(state.event_path),
                event_bytes=ev_bytes,
                event_rows=state.event_rows,
                individual_trades_spanned=state.individual_trades_spanned,
                agg_1s_path=str(state.agg_1s_path),
                agg_1s_sha256=_stream_sha256(state.agg_1s_path),
                agg_1s_bytes=s1_bytes,
                agg_1s_rows=agg_1s_rows,
                empty_seconds=max(0, SECONDS_PER_DAY - agg_1s_rows),
                min_event_time_us=int(state.min_ev_us or 0),
                max_event_time_us=int(state.max_ev_us or 0),
                min_agg_trade_id=int(state.min_agg_id or 0),
                max_agg_trade_id=int(state.max_agg_id or 0),
                taker_buy_agg_count=state.taker_buy_agg,
                taker_sell_agg_count=state.taker_sell_agg,
                total_volume=state.total_volume,
                total_quote_volume=state.total_quote_volume,
                taker_buy_volume=state.taker_buy_volume,
                taker_sell_volume=state.taker_sell_volume,
            )
        )

    def close_all(self) -> tuple[DailyPartitionEntry, ...]:
        for d in sorted(self._open.keys()):
            self._close_day(d)
        self._closed.sort(key=lambda item: item.date_utc)
        return tuple(self._closed)

    def abort_all(self) -> None:
        for state in list(self._open.values()):
            try:
                state.writer.close()
            finally:
                state.partials_1s.clear()
        self._open.clear()


def _open_csv_member(path: Path) -> tuple[Any, Any, str | None, int | None]:
    """Open either a ZIP's CSV member or a plain CSV file for streaming reads."""
    if path.suffix.lower() == ".zip":
        zf = zipfile.ZipFile(path, "r")
        csv_infos = [
            info
            for info in zf.infolist()
            if not info.is_dir() and info.filename.lower().endswith(".csv")
        ]
        if not csv_infos:
            zf.close()
            raise ResearchError(f"ZIP archive contains no CSV member: {path}")
        if len(csv_infos) > 1:
            zf.close()
            raise ResearchError(
                f"ZIP archive contains multiple CSV members ({[i.filename for i in csv_infos]}): {path}"
            )
        info = csv_infos[0]
        raw_stream = zf.open(info, "r")
        return zf, raw_stream, info.filename, int(info.file_size)
    raw_stream = path.open("rb")
    return None, raw_stream, None, int(path.stat().st_size)


def normalize_aggtrades_archives(
    archive_paths: Sequence[Path | str],
    *,
    symbol: str,
    market_type: str,
    output_root: Path | str,
    config: NormalizationConfig | None = None,
) -> NormalizationRunManifest:
    """Stream one or more chronological BTC aggTrades archives into isolated daily Parquet + 1s.

    All path safety, DEV calendar boundaries, and output isolation checks execute BEFORE
    opening any archive file.
    """
    cfg = config or NormalizationConfig()
    sym = normalize_symbol(symbol)
    mkt = normalize_market_type(market_type)
    if not archive_paths:
        raise ResearchError("archive_paths must contain at least one archive path")

    # Pre-read window validation.
    req_start = cfg.start_ms
    req_end = cfg.end_ms
    if cfg.enforce_dev:
        lo_check = cfg.dev_start_ms if req_start is None else req_start
        hi_check = cfg.cutoff_ms if req_end is None else req_end
        enforce_dev_window(
            lo_check,
            hi_check,
            dev_start_ms=cfg.dev_start_ms,
            cutoff_ms=cfg.cutoff_ms,
        )
    elif req_start is not None and req_end is not None:
        if timestamp(req_start) >= timestamp(req_end):
            raise ResearchError(
                f"Invalid time window: start_ms ({req_start}) >= end_ms ({req_end})"
            )

    # Pre-read archive path & filename period validation BEFORE opening any file.
    validated_sources: list[tuple[Path, ArchivePeriod | None]] = []
    for raw_p in archive_paths:
        v_path, period = validate_event_archive_path(
            raw_p,
            enforce_dev=cfg.enforce_dev,
            dev_start_ms=cfg.dev_start_ms,
            cutoff_ms=cfg.cutoff_ms,
        )
        if not v_path.is_file():
            raise ResearchError(f"Archive file does not exist: {v_path}")
        validated_sources.append((v_path, period))

    out_root = validate_output_root_isolated(
        output_root, [p for p, _ in validated_sources], cutoff_ms=cfg.cutoff_ms
    )
    out_root.mkdir(parents=True, exist_ok=True)

    t_wall0 = time.monotonic()
    t_cpu0 = time.process_time()

    auditor = _StreamAuditor(cfg)
    writer_mgr = _DailyPartitionManager(
        output_root=out_root,
        symbol=sym,
        market_type=mkt,
        config=cfg,
    )
    source_provs: list[SourceFileProvenance] = []
    total_compressed_bytes = 0
    total_uncompressed_bytes: int | None = 0

    try:
        for src_path, period in validated_sources:
            comp_bytes = int(src_path.stat().st_size)
            total_compressed_bytes += comp_bytes
            src_sha = _stream_sha256(src_path) if cfg.verify_source_sha256 else None
            chk_path, chk_match = (
                _check_adjacent_checksum(src_path, src_sha) if src_sha is not None else (None, None)
            )
            if chk_match is False:
                raise ResearchError(
                    f"Source archive SHA-256 mismatch vs {chk_path}: computed={src_sha}"
                )

            zf, raw_stream, member_name, uncomp_bytes = _open_csv_member(src_path)
            if uncomp_bytes is None:
                total_uncompressed_bytes = None
            elif total_uncompressed_bytes is not None:
                total_uncompressed_bytes += uncomp_bytes

            file_rows_read = 0
            file_rows_emitted = 0
            file_units: set[str] = set()
            file_mixed = False
            early_stopped = False
            has_header = False
            col_names: tuple[str, ...] = ()
            last_unit_in_file: str | None = None

            try:
                buffered = io.BufferedReader(raw_stream, buffer_size=1024 * 1024)
                has_header, col_names, is_empty = _inspect_csv_header(buffered)
                auditor.start_file(str(src_path), has_header)
                if not is_empty:
                    col_types: dict[str, pa.DataType] = {
                        "agg_trade_id": pa.int64(),
                        "price": pa.float64(),
                        "quantity": pa.float64(),
                        "first_trade_id": pa.int64(),
                        "last_trade_id": pa.int64(),
                        "transact_time": pa.int64(),
                        "is_buyer_maker": pa.bool_(),
                    }
                    if "is_best_match" in col_names:
                        col_types["is_best_match"] = pa.bool_()

                    read_opts = pacsv.ReadOptions(
                        use_threads=False,
                        block_size=cfg.chunk_block_bytes,
                        skip_rows=1 if has_header else 0,
                        column_names=list(col_names),
                    )
                    convert_opts = pacsv.ConvertOptions(
                        column_types=col_types,
                        true_values=["true", "True", "TRUE", "1"],
                        false_values=["false", "False", "FALSE", "0"],
                    )
                    try:
                        csv_reader = pacsv.open_csv(
                            buffered,
                            read_options=read_opts,
                            convert_options=convert_opts,
                        )
                    except pa.ArrowInvalid as exc:
                        if "Empty CSV file" in str(exc):
                            csv_reader = None
                        else:
                            raise ResearchError(
                                f"Failed to parse CSV stream {src_path}: {exc}"
                            ) from exc

                    if csv_reader is not None:
                        for batch in csv_reader:
                            if batch.num_rows == 0:
                                continue
                            b_rows = batch.num_rows
                            file_rows_read += b_rows
                            auditor.rows_read_total += b_rows

                            agg_id = (
                                batch.column("agg_trade_id")
                                .to_numpy(zero_copy_only=False)
                                .astype("int64", copy=False)
                            )
                            price = (
                                batch.column("price")
                                .to_numpy(zero_copy_only=False)
                                .astype("float64", copy=False)
                            )
                            qty = (
                                batch.column("quantity")
                                .to_numpy(zero_copy_only=False)
                                .astype("float64", copy=False)
                            )
                            first_tid = (
                                batch.column("first_trade_id")
                                .to_numpy(zero_copy_only=False)
                                .astype("int64", copy=False)
                            )
                            last_tid = (
                                batch.column("last_trade_id")
                                .to_numpy(zero_copy_only=False)
                                .astype("int64", copy=False)
                            )
                            raw_ts = (
                                batch.column("transact_time")
                                .to_numpy(zero_copy_only=False)
                                .astype("int64", copy=False)
                            )
                            ibm = (
                                batch.column("is_buyer_maker")
                                .to_numpy(zero_copy_only=False)
                                .astype(bool, copy=False)
                            )
                            if "is_best_match" in col_names:
                                best_match: np.ndarray | None = (
                                    batch.column("is_best_match")
                                    .to_numpy(zero_copy_only=False)
                                    .astype(bool, copy=False)
                                )
                            else:
                                best_match = None

                            ev_us, ev_ms, unit_arr, units_seen, mixed = (
                                detect_timestamp_units_int64(
                                    raw_ts,
                                    allow_mixed_units=cfg.allow_mixed_units_within_file,
                                )
                            )
                            batch_min_ms = int(ev_ms.min())
                            file_units.update(units_seen)
                            auditor.detected_units.update(units_seen)
                            if mixed or len(file_units) > 1:
                                if not cfg.allow_mixed_units_within_file:
                                    raise ResearchError(
                                        f"Mixed timestamp units detected across chunks in {src_path}: "
                                        f"{sorted(file_units)}"
                                    )
                                file_mixed = True
                                auditor.mixed_units_within_any_file = True

                            # Enforce hard calendar cutoff BEFORE any emission.
                            cutoff_mask = ev_ms >= cfg.cutoff_ms
                            if cutoff_mask.any():
                                n_cut = int(cutoff_mask.sum())
                                if cfg.on_cutoff_row == "raise":
                                    raise LookaheadError(
                                        f"Archive {src_path.name!r} contains {n_cut} row(s) at/after "
                                        f"cutoff {cfg.cutoff_ms}"
                                    )
                                auditor.rows_excluded_cutoff += n_cut

                            # Enforce DEV start and optional caller sub-window [req_start, req_end).
                            win_mask = ~cutoff_mask
                            if cfg.enforce_dev:
                                win_mask &= ev_ms >= cfg.dev_start_ms
                            if req_start is not None:
                                win_mask &= ev_ms >= req_start
                            if req_end is not None:
                                win_mask &= ev_ms < req_end

                            outside_cnt = int((~cutoff_mask & ~win_mask).sum())
                            auditor.rows_outside_requested_window += outside_cnt

                            if win_mask.any():
                                if not win_mask.all():
                                    agg_id = agg_id[win_mask]
                                    price = price[win_mask]
                                    qty = qty[win_mask]
                                    first_tid = first_tid[win_mask]
                                    last_tid = last_tid[win_mask]
                                    raw_ts = raw_ts[win_mask]
                                    unit_arr = unit_arr[win_mask]
                                    ev_us = ev_us[win_mask]
                                    ev_ms = ev_ms[win_mask]
                                    ibm = ibm[win_mask]
                                    if best_match is not None:
                                        best_match = best_match[win_mask]

                                keep_mask = auditor.audit_and_filter_chunk(
                                    agg_id=agg_id,
                                    first_tid=first_tid,
                                    last_tid=last_tid,
                                    raw_ts=raw_ts,
                                    unit_arr=unit_arr,
                                    ev_us=ev_us,
                                    price=price,
                                    qty=qty,
                                    ibm=ibm,
                                )
                                if keep_mask.any():
                                    if not keep_mask.all():
                                        agg_id = agg_id[keep_mask]
                                        price = price[keep_mask]
                                        qty = qty[keep_mask]
                                        first_tid = first_tid[keep_mask]
                                        last_tid = last_tid[keep_mask]
                                        raw_ts = raw_ts[keep_mask]
                                        unit_arr = unit_arr[keep_mask]
                                        ev_us = ev_us[keep_mask]
                                        ev_ms = ev_ms[keep_mask]
                                        ibm = ibm[keep_mask]
                                        if best_match is not None:
                                            best_match = best_match[keep_mask]

                                    aggressor = np.where(ibm, -1, 1).astype("int8")
                                    chunk_df = pd.DataFrame(
                                        {
                                            "agg_trade_id": agg_id,
                                            "first_trade_id": first_tid,
                                            "last_trade_id": last_tid,
                                            "raw_timestamp": raw_ts,
                                            "raw_time_unit": unit_arr,
                                            "event_time_us": ev_us,
                                            "event_time_ms": ev_ms,
                                            "price": price,
                                            "quantity": qty,
                                            "is_buyer_maker": ibm,
                                            "aggressor_side": aggressor,
                                            "is_best_match": (
                                                pd.array(best_match, dtype="boolean")
                                                if best_match is not None
                                                else pd.array(
                                                    [pd.NA] * len(agg_id), dtype="boolean"
                                                )
                                            ),
                                        }
                                    )
                                    writer_mgr.write_chunk(chunk_df)
                                    n_emit = len(chunk_df)
                                    file_rows_emitted += n_emit
                                    auditor.rows_emitted_total += n_emit
                                    last_unit_in_file = str(unit_arr[-1])

                            # Early stop once chronological archive passes req_end + safety margin.
                            if (
                                req_end is not None
                                and batch_min_ms >= req_end + cfg.early_stop_margin_ms
                            ):
                                early_stopped = True
                                break
            finally:
                raw_stream.close()
                if zf is not None:
                    zf.close()

            auditor.finish_file(last_unit_in_file)
            source_provs.append(
                SourceFileProvenance(
                    path=str(src_path),
                    period_token=period.token if period is not None else None,
                    sha256=src_sha,
                    checksum_file_path=chk_path,
                    checksum_file_matches=chk_match,
                    compressed_bytes=comp_bytes,
                    uncompressed_csv_bytes=uncomp_bytes,
                    zip_member=member_name,
                    has_header=has_header,
                    column_count=len(col_names),
                    detected_time_units=tuple(sorted(file_units)),
                    mixed_units_within_file=file_mixed,
                    rows_read=file_rows_read,
                    rows_emitted=file_rows_emitted,
                    early_stopped_at_end_ms=early_stopped,
                )
            )
        partitions = writer_mgr.close_all()
    except BaseException:
        writer_mgr.abort_all()
        raise

    wall_s = time.monotonic() - t_wall0
    cpu_s = time.process_time() - t_cpu0
    peak_rss_mib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
    total_ev_bytes = sum(p.event_bytes for p in partitions)
    total_s1_bytes = sum(p.agg_1s_bytes for p in partitions)

    manifest = NormalizationRunManifest(
        schema_version=SCHEMA_VERSION,
        symbol=sym,
        market_type=mkt,
        output_root=str(out_root),
        dev_start_ms=cfg.dev_start_ms,
        cutoff_ms=cfg.cutoff_ms,
        requested_start_ms=req_start,
        requested_end_ms=req_end,
        availability_basis=AVAILABILITY_BASIS_ARCHIVE_EVENT,
        sources=tuple(source_provs),
        cross_file_boundaries=tuple(auditor.cross_file_boundaries),
        diagnostics=auditor.finalize(),
        partitions=partitions,
        wall_s=wall_s,
        cpu_s=cpu_s,
        peak_rss_mib=peak_rss_mib,
        temp_disk_bytes=0,
        total_compressed_input_bytes=total_compressed_bytes,
        total_uncompressed_csv_bytes=total_uncompressed_bytes,
        total_event_output_bytes=total_ev_bytes,
        total_agg_1s_output_bytes=total_s1_bytes,
        semantics={
            "availability_basis": AVAILABILITY_BASIS_ARCHIVE_EVENT,
            "exchange_availability_verified": False,
            "receiver_latency_observed": False,
            "individual_trades_reconstructible": False,
            "book_or_queue_reconstructible": False,
            "aggressor_convention": (
                "is_buyer_maker=False => aggressor_side=+1 (buyer-initiated / taker buy); "
                "is_buyer_maker=True => aggressor_side=-1 (seller-initiated / taker sell)"
            ),
            "time_precision_policy": (
                "raw_timestamp and raw_time_unit preserved verbatim; event_time_us retains full "
                "microsecond precision (ms*1000 for ms sources); event_time_ms = event_time_us // 1000"
            ),
            "agg_1s_grid_mode": (
                "active_seconds_only; half-open UTC [bucket_open_ms, bucket_close_ms); "
                "zero-trade seconds omitted without forward-fill"
            ),
            "non_outcome_boundary": (
                "No strategy returns, forward labels, signals, or P&L computed or stored"
            ),
        },
    )
    if cfg.write_manifest:
        manifest_path = out_root / "manifest.json"
        manifest_path.write_text(
            json.dumps(manifest.as_dict(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    return manifest
