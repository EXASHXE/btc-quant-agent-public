"""Project a physically isolated DEV SQLite store into the EXP-0 JCS format."""

import os
import sqlite3
import stat
from collections.abc import Iterable, Mapping
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType

from ._common import FRAMES, FUNDING_WIDTH, HOUR, ResearchError, local_path
from ._database import connection
from .data_store import APP_ID, DATA_VERSION, DEV_ONLY, KEYS, _decode, _metadata, _read_path
from .exp0_admission import (
    ABSENT_CLASSES,
    DEV_ARCHIVE_SOURCE,
    DEV_FILTER_FIDELITY,
    DEV_FILTER_SOURCE,
    DEV_STAGE2A_SCOPE,
    DEV_STAGE2A_VENUE,
    MIN_DEV_PURGE_EMBARGO_MS,
    VerifiedTape,
    _decode_series,
    _dev_funding_slot_ms,
    _excluded_decisions,
    _holdout_alias,
    _integer,
    _open_root,
    _series_event_grid,
    _validate_manifest,
    _validate_plan_bounds,
    canonical_json,
    canonical_value,
    series_digest,
    tape_digest,
)

ARCHIVE_CLOSE_TIME_UPPER_BOUND = "ARCHIVE_CLOSE_TIME_UPPER_BOUND"
_MIN_GUARD_MS = MIN_DEV_PURGE_EMBARGO_MS + 2 * FRAMES["5m"]


@dataclass(frozen=True, slots=True)
class DevProjectionBundle:
    output_root: Path
    manifest_bytes: bytes
    plan_bytes: bytes
    manifest_sha256: str
    plan_sha256: str
    tape_sha256: str
    chunk_files: tuple[Path, ...]
    receipt_basis: str
    row_counts: Mapping[tuple[str, str, str], int]


def build_archive_receipts_ms(tape: VerifiedTape) -> Mapping[tuple[str, str, int], int]:
    """Build modeled archive close-time bounds for the admitted DEV bars."""
    if type(tape) is not VerifiedTape or tape.admission.body["scope"] != DEV_STAGE2A_SCOPE:
        raise ResearchError(
            "Archive close-time receipt bounds require an admitted Stage 2A DEV tape"
        )
    return MappingProxyType(
        {
            (market.symbol, frame, bar.close_ms): bar.available_ms
            for market in tape.markets
            for frame, bars in market.bars.items()
            for bar in bars
        }
    )


def _observations(db, table, plan, symbol, frame=None):
    # Table and coordinate come from the fixed normalized SQLite schema.
    coordinate = KEYS[table][-1]
    start, end = plan["warmup_start_ms"], plan["end_ms"]
    frame_clause = " AND frame=?" if frame is not None else ""
    args = (symbol, start, end, start, end)
    if frame is not None:
        args += (frame,)
    return tuple(
        _decode(table, row)
        for row in db.execute(
            f"SELECT * FROM {table} WHERE symbol=? AND {coordinate}>=? AND {coordinate}<? "
            f"AND available_ms>=? AND available_ms<?{frame_clause} ORDER BY {coordinate}",
            args,
        )
    )


def _funding_cadence(rows, declared_ms):
    if declared_ms is not None:
        return declared_ms
    intervals = {row.interval_hours for row in rows}
    if not intervals:
        return FUNDING_WIDTH
    if len(intervals) != 1 or None in intervals:
        raise ResearchError("EXP-0 funding requires a single declared cadence per symbol")
    return intervals.pop() * HOUR


def _make_series(plan, symbol, instrument, kind, frame, cadence, fidelity, rows, chunks):
    start, end = plan["warmup_start_ms"], plan["end_ms"]
    gaps = []
    if kind != "FILTERS":
        observed_slots = (
            {_dev_funding_slot_ms(row.event_ms, cadence) for row in rows}
            if kind == "FUNDING"
            else {row.event_ms for row in rows}
        )
        gaps = [
            slot
            for slot in _series_event_grid(kind, start, end, cadence)
            if slot not in observed_slots
        ]
    native = canonical_value(rows)
    series = {
        "venue": DEV_STAGE2A_VENUE,
        "symbol": symbol,
        "class": kind,
        "frame": frame,
        "instrument": instrument,
        "source": DEV_FILTER_SOURCE if kind == "FILTERS" else DEV_ARCHIVE_SOURCE,
        "parser": "JCS_JSON_V1",
        "normalization": "EXP0_NATIVE_ROWS_V1",
        "fidelity": fidelity,
        "warmup_start_ms": start,
        "label_start_ms": plan["start_ms"],
        "label_end_ms": end,
        "cadence_ms": cadence,
        "rows": len(native),
        "gaps_ms": gaps,
        "revisions": [],
        "chunks": [],
    }
    _decode_series(series, native, scope=DEV_STAGE2A_SCOPE)
    if native:
        name = f"{symbol}-{kind}-{frame}.json"
        raw = canonical_json(native)
        chunks[name] = raw
        series["chunks"] = [
            {"id": name, "source_sha256": sha256(raw).hexdigest(), "rows": len(native)}
        ]
    series["series_sha256"] = series_digest(series, native)
    return series


def _read_projection(source, plan, filters, frames, funding_cadence_ms, include_oi):
    source = local_path(source)
    if _holdout_alias(source.name) or not source.is_file():
        raise ResearchError("Expected a regular DEV SQLite source with a safe filename")
    _read_path(source)
    all_series, chunks = [], {}
    with connection(source, APP_ID, version=DATA_VERSION) as db:
        if _metadata(db).get("role") != DEV_ONLY:
            raise ResearchError("Projection requires store_metadata.role=DEV_ONLY")
        for symbol in plan["symbols"]:
            reference = filters[symbol]
            instrument = reference.get("instrument")
            inputs = [
                (
                    "BAR",
                    frame,
                    FRAMES[frame],
                    "FINAL_BAR",
                    _observations(db, "klines", plan, symbol, frame),
                )
                for frame in frames
            ]
            funding = _observations(db, "funding", plan, symbol)
            fidelity = (
                "ARCHIVED_MARK"
                if all(row.mark_price is not None for row in funding)
                else "LAST_CLOSED_5M_PROXY"
            )
            inputs.extend(
                (
                    ("FILTERS", "event", 0, DEV_FILTER_FIDELITY, (reference,)),
                    (
                        "FUNDING",
                        "event",
                        _funding_cadence(funding, funding_cadence_ms),
                        fidelity,
                        funding,
                    ),
                )
            )
            if include_oi:
                inputs.append(
                    (
                        "OI",
                        "event",
                        FRAMES["5m"],
                        "UNCERTIFIED",
                        _observations(db, "oi", plan, symbol),
                    )
                )
            all_series.extend(
                _make_series(plan, symbol, instrument, *series, chunks) for series in inputs
            )
    return all_series, chunks


def _open_directory(parent_fd, name):
    return os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=parent_fd)


def _require_empty_root(root_fd):
    if stat.S_IMODE(os.fstat(root_fd).st_mode) != 0o700 or os.listdir(root_fd):
        raise ResearchError("Projection root must be an empty 0700 directory")


def _write_chunks(root_fd, chunks):
    _require_empty_root(root_fd)
    written = []
    try:
        for name, raw in chunks.items():
            fd = os.open(
                name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=root_fd
            )
            written.append(name)
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(fd, 0o600)
                entry = os.fstat(fd)
                if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
                    raise ResearchError("Projection chunk must be a regular single-link file")
                stream.write(raw)
        if set(os.listdir(root_fd)) != chunks.keys():
            raise ResearchError("Projection root changed during export")
    except BaseException:
        for name in written:
            with suppress(FileNotFoundError):
                os.unlink(name, dir_fd=root_fd)
        raise


def project_dev_sqlite(
    source_sqlite: Path,
    output_root: Path,
    *,
    cohort: str,
    fold: str,
    partition: str,
    symbols: Iterable[str],
    warmup_start_ms: int,
    start_ms: int,
    end_ms: int,
    holdout_seal: str,
    holdout_start_ms: int,
    purge_ms: int,
    embargo_ms: int,
    guard_ms: int,
    instrument_filters: Mapping[str, Mapping],
    previous_partition_end_ms: int | None = None,
    bar_frames: Iterable[str] = tuple(FRAMES),
    funding_cadence_ms: int | None = None,
    include_oi: bool = False,
) -> DevProjectionBundle:
    """Project bounded DEV rows. The caller supplies one native filter row per symbol.

    Funding cadence comes from the archived interval declarations unless supplied
    by the caller. An empty series defaults to the standard eight-hour cadence.
    The bundle identifies chunk files and counts by (symbol, class, frame).
    """
    source, root = Path(source_sqlite), Path(output_root)
    if _holdout_alias(source.name):
        raise ResearchError("Holdout SQLite filenames are prohibited")
    plan = {
        "schema": "EXP0_PARTITION_PLAN_V1",
        "cohort": cohort,
        "fold": fold,
        "partition": partition,
        "venue": DEV_STAGE2A_VENUE,
        "symbols": list(symbols),
        "warmup_start_ms": warmup_start_ms,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "holdout_seal": holdout_seal,
        "holdout_start_ms": holdout_start_ms,
        "purge_ms": purge_ms,
        "embargo_ms": embargo_ms,
        "guard_ms": guard_ms,
        "excluded_decision_ms": [],
        "previous_partition_end_ms": previous_partition_end_ms,
    }
    _validate_plan_bounds(plan, DEV_STAGE2A_SCOPE)
    if guard_ms < _MIN_GUARD_MS:
        raise ResearchError("DEV projection boundary guard must cover at least 120h + 10m")
    plan["excluded_decision_ms"] = list(_excluded_decisions(plan))
    frames = tuple(bar_frames)
    if (
        any(type(frame) is not str or frame not in FRAMES for frame in frames)
        or len(set(frames)) != len(frames)
        or not {"4h", "5m"} <= set(frames)
        or type(include_oi) is not bool
    ):
        raise ResearchError("Invalid DEV projection bar frames or OI selection")
    if funding_cadence_ms is not None and (
        not HOUR <= _integer(funding_cadence_ms) <= FRAMES["1d"] or funding_cadence_ms % HOUR
    ):
        raise ResearchError("Declared funding cadence must cover a whole number of hours")
    if (
        not isinstance(instrument_filters, Mapping)
        or instrument_filters.keys() != set(plan["symbols"])
        or any(not isinstance(row, Mapping) for row in instrument_filters.values())
    ):
        raise ResearchError("Provide one effective instrument filter for each authorized symbol")
    filters = canonical_value(instrument_filters)
    for symbol, row in filters.items():
        _decode_series(
            {
                "class": "FILTERS",
                "symbol": symbol,
                "instrument": row.get("instrument"),
                "warmup_start_ms": warmup_start_ms,
                "label_end_ms": end_ms,
                "gaps_ms": [],
            },
            [row],
        )

    try:
        with _open_root(root, parent=True) as parent_fd, ExitStack() as stack:
            try:
                root_fd = _open_directory(parent_fd, root.name)
            except FileNotFoundError:
                root_fd = None
            else:
                stack.callback(os.close, root_fd)
                _require_empty_root(root_fd)
            series, chunks = _read_projection(
                source, plan, filters, sorted(frames), funding_cadence_ms, include_oi
            )
            manifest = {
                "schema": "EXP0_DATASET_MANIFEST_V1",
                "series": series,
                "tape_sha256": tape_digest(series),
                "absent_classes": list(ABSENT_CLASSES),
            }
            classes = sorted({item["class"] for item in series})
            _validate_manifest(manifest, plan, classes, DEV_STAGE2A_SCOPE)
            manifest_bytes, plan_bytes = canonical_json(manifest), canonical_json(plan)
            if root_fd is None:
                os.mkdir(root.name, mode=0o700, dir_fd=parent_fd)
                root_fd = _open_directory(parent_fd, root.name)
                stack.callback(os.close, root_fd)
            _write_chunks(root_fd, chunks)
    except (OSError, sqlite3.Error) as exc:
        raise ResearchError(
            "Could not safely read DEV SQLite or write the offline projection"
        ) from exc
    return DevProjectionBundle(
        output_root=root,
        manifest_bytes=manifest_bytes,
        plan_bytes=plan_bytes,
        manifest_sha256=sha256(manifest_bytes).hexdigest(),
        plan_sha256=sha256(plan_bytes).hexdigest(),
        tape_sha256=manifest["tape_sha256"],
        chunk_files=tuple(root / name for name in chunks),
        receipt_basis=ARCHIVE_CLOSE_TIME_UPPER_BOUND,
        row_counts=MappingProxyType(
            {(item["symbol"], item["class"], item["frame"]): item["rows"] for item in series}
        ),
    )
