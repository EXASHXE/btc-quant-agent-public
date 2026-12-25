"""Point-in-time SQLite research data and bounded causal market snapshots."""

from bisect import bisect_left, bisect_right
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from operator import attrgetter
from types import MappingProxyType

from ._common import (
    DAY,
    FRAMES,
    FUNDING_WIDTH,
    ResearchError,
    decimal,
    encode,
    local_path,
    timestamp,
)
from ._database import connection
from .funding import Cadence
from .ingestion import ArchiveInput, read_archive
from .manifest import ArchiveReceipt, DatasetManifest, Gap, SeriesCoverage
from .records import (
    DECIMAL_FIELDS,
    TABLE_TYPES,
    Funding,
    Kline,
    LookaheadError,
    MarketSlice,
    OpenInterest,
    validate_symbol,
    values,
)
from .validation import guard_research_window, package2_plan

APP_ID = 0x51525331
SEALED_APP_ID = 0x51525332
DEV_ONLY = "DEV_ONLY"
SEALED_FINAL_HOLDOUT = "SEALED_FINAL_HOLDOUT"
DATA_VERSION = 2
WARMUP_BARS = 32
SCHEMA = (
    """CREATE TABLE klines (
        symbol TEXT NOT NULL, frame TEXT NOT NULL, open_ms INTEGER NOT NULL, close_ms INTEGER NOT NULL,
        available_ms INTEGER NOT NULL, open TEXT NOT NULL, high TEXT NOT NULL, low TEXT NOT NULL,
        close TEXT NOT NULL, volume TEXT NOT NULL, quote_volume TEXT, trade_count INTEGER,
        taker_buy_volume TEXT, taker_buy_quote_volume TEXT,
        availability_basis TEXT NOT NULL,
        PRIMARY KEY (symbol,frame,open_ms), CHECK (available_ms=close_ms)
    ) WITHOUT ROWID""",
    """CREATE TABLE funding (
        symbol TEXT NOT NULL, funding_time_ms INTEGER NOT NULL, available_ms INTEGER NOT NULL,
        rate TEXT NOT NULL, mark_price TEXT, interval_hours INTEGER, availability_basis TEXT NOT NULL,
        CHECK (available_ms=funding_time_ms),
        PRIMARY KEY (symbol,funding_time_ms)
    ) WITHOUT ROWID""",
    """CREATE TABLE oi (
        symbol TEXT NOT NULL, create_time_ms INTEGER NOT NULL, available_ms INTEGER NOT NULL,
        sum_open_interest TEXT NOT NULL, sum_open_interest_value TEXT, availability_basis TEXT NOT NULL,
        CHECK (available_ms>=create_time_ms),
        PRIMARY KEY (symbol,create_time_ms)
    ) WITHOUT ROWID""",
    """CREATE TABLE archives (
        filename TEXT NOT NULL, sha256 TEXT NOT NULL, source_kind TEXT NOT NULL,
        series TEXT NOT NULL, symbol TEXT NOT NULL, frame TEXT NOT NULL, rows INTEGER NOT NULL,
        first_available_ms INTEGER NOT NULL, last_available_ms INTEGER NOT NULL,
        PRIMARY KEY (series,symbol,frame,sha256,source_kind,filename)
    ) WITHOUT ROWID""",
    "CREATE INDEX kline_available ON klines(symbol,frame,available_ms)",
    "CREATE TABLE store_metadata (key TEXT PRIMARY KEY,value TEXT NOT NULL) WITHOUT ROWID",
    "CREATE INDEX funding_available ON funding(symbol,available_ms)",
    "CREATE INDEX oi_available ON oi(symbol,available_ms)",
)
KEYS = {
    "klines": ("symbol", "frame", "open_ms"),
    "funding": ("symbol", "funding_time_ms"),
    "oi": ("symbol", "create_time_ms"),
}
AVAILABLE = attrgetter("available_ms")


def _decode(series, row):
    data = dict(row)
    for field in DECIMAL_FIELDS[series]:
        if data[field] is not None:
            data[field] = decimal(data[field])
    return TABLE_TYPES[series](**data)


def _rows(db, series, symbol, frame, *, start=0, end=2**63 - 1):
    extra = " AND frame=?" if series == "klines" else ""
    args = (symbol, start, end, frame) if extra else (symbol, start, end)
    return db.execute(
        f"SELECT * FROM {_series_source(db, series)} WHERE symbol=? AND available_ms>=? AND available_ms<=?"
        f"{extra} ORDER BY available_ms",
        args,
    )


def _legacy(db):
    return db.execute("PRAGMA user_version").fetchone()[0] == 1


LEGACY_LOCAL_OI = """EXISTS (
    SELECT 1 FROM archives a WHERE a.series='oi' AND a.symbol=o.symbol
    AND a.source_kind='LOCAL_PUBLIC_ARCHIVE'
    AND o.create_time_ms BETWEEN a.first_available_ms AND a.last_available_ms
)"""


def _legacy_oi_projection(table):
    return f"""SELECT o.symbol, o.create_time_ms,
        o.create_time_ms + CASE WHEN {LEGACY_LOCAL_OI} THEN 300000 ELSE 0 END AS available_ms,
        o.sum_open_interest, o.sum_open_interest_value,
        CASE WHEN {LEGACY_LOCAL_OI}
             THEN 'MODELED_CONSERVATIVE_LAG' ELSE 'RECORDED_EVENT_TIME' END AS availability_basis
        FROM {table} o"""


def _series_source(db, series):
    if series == "oi" and _legacy(db):
        return "(" + _legacy_oi_projection("oi") + ")"
    if series == "funding" and _legacy(db):
        return "(SELECT *,8 AS interval_hours,'ARCHIVE_SETTLEMENT_EVENT' AS availability_basis FROM funding)"
    return series


def _migrate(db):
    db.execute("DROP INDEX funding_slot")
    db.execute(
        "ALTER TABLE klines ADD COLUMN availability_basis TEXT NOT NULL DEFAULT 'ARCHIVE_FINAL_BAR'"
    )
    db.execute("ALTER TABLE funding ADD COLUMN interval_hours INTEGER DEFAULT 8")
    db.execute(
        "ALTER TABLE funding ADD COLUMN availability_basis TEXT NOT NULL DEFAULT 'ARCHIVE_SETTLEMENT_EVENT'"
    )
    db.execute("ALTER TABLE oi RENAME TO old_oi")
    db.execute("DROP INDEX oi_available")
    db.execute(SCHEMA[2])
    db.execute("INSERT INTO oi " + _legacy_oi_projection("old_oi"))
    db.execute("DROP TABLE old_oi")
    db.execute(SCHEMA[-1])
    db.execute(next(sql for sql in SCHEMA if "CREATE TABLE store_metadata" in sql))
    db.execute("UPDATE OR IGNORE archives SET frame='settlement' WHERE series='funding'")
    db.execute("DELETE FROM archives WHERE series='funding' AND frame='8h'")
    db.execute("""UPDATE archives
        SET first_available_ms=first_available_ms+300000, last_available_ms=last_available_ms+300000
        WHERE series='oi' AND source_kind='LOCAL_PUBLIC_ARCHIVE'""")


def _read_path(path):
    # SQLite's application ID lives in the header. Reject the sealed role before
    # opening a SQLite connection, including if the sealed file has been renamed.
    with path.open("rb") as stream:
        header = stream.read(72)
    if (
        header.startswith(b"SQLite format 3\x00")
        and int.from_bytes(header[68:72], "big") == SEALED_APP_ID
    ):
        raise ResearchError("SEALED_FINAL_HOLDOUT is excluded from ordinary research")


@contextmanager
def _store_read(path):
    _read_path(path)
    with connection(path, APP_ID, version=DATA_VERSION, legacy=True) as db:
        if not _legacy(db) and _metadata(db).get("role") == SEALED_FINAL_HOLDOUT:
            raise ResearchError("SEALED_FINAL_HOLDOUT is excluded from ordinary research")
        yield db


def _metadata(db):
    return dict(db.execute("SELECT key,value FROM store_metadata"))


def _series_coverage(db, series, symbol, frame, *, bounds=None):
    count = 0
    head = previous = None
    gaps = []
    payload = sha256()
    cadence = Cadence()
    width = FRAMES.get(frame)
    bases = set()
    kwargs = {} if bounds is None else {"start": bounds[0], "end": bounds[1] - 1}
    for row in _rows(db, series, symbol, frame, **kwargs):
        data = dict(row)
        available = data["available_ms"]
        if "availability_basis" in data:
            bases.add(data["availability_basis"])
        if series == "funding":
            missing = cadence.observe(available, data.get("interval_hours", 8))
        else:
            missing = 0 if previous is None else (available - previous + width // 2) // width - 1
        if previous is None:
            head = available
        elif missing > 0:
            gaps.append(Gap(previous, available, missing))
        previous = available
        payload.update(encode(data).encode() + b"\n")
        count += 1
    return SeriesCoverage(
        series,
        symbol,
        frame,
        count,
        head,
        previous,
        tuple(gaps),
        payload.hexdigest(),
        tuple(sorted(bases)),
    )


def _manifest(db, *, bounds=None):
    receipts = tuple(
        ArchiveReceipt(**dict(row))
        for row in db.execute(
            "SELECT * FROM archives ORDER BY series,symbol,frame,sha256,source_kind,filename",
        )
    )
    series = sorted({(row.series, row.symbol, row.frame) for row in receipts})
    return DatasetManifest(
        receipts, tuple(_series_coverage(db, *key, bounds=bounds) for key in series)
    )


@dataclass(frozen=True, slots=True)
class MarketTape:
    """Batch runner input. Strategies receive only MarketSlice, never the tape."""

    symbol: str
    bars: Mapping[str, tuple[Kline, ...]]
    funding: tuple[Funding, ...]
    oi: tuple[OpenInterest, ...]

    def slice(self, decision_ms, *, limit=WARMUP_BARS, warmup_bars=None):
        timestamp(decision_ms)
        if type(limit) is not int or limit < 1:
            raise ResearchError("Slice history limit must be positive")

        def visible(rows, count_limit=limit):
            count = bisect_right(rows, decision_ms, key=AVAILABLE)
            return rows[max(0, count - count_limit) : count]

        requirements = warmup_bars or {}
        bars = {
            frame: visible(rows, requirements.get(frame, limit))
            for frame, rows in self.bars.items()
            if requirements.get(frame, limit) > 0
        }
        for frame in FRAMES:
            count = requirements.get(frame, 0)
            if len(bars.get(frame, ())) < count:
                raise ResearchError(
                    f"Insufficient warmup for {self.symbol} {frame} at {decision_ms}: "
                    f"need {count}, found {len(bars.get(frame, ()))}"
                )
        return MarketSlice(
            self.symbol,
            decision_ms,
            bars,
            visible(self.funding, requirements.get("funding", limit)),
            visible(self.oi, requirements.get("oi", limit)),
        )

    def execution_bars(self, start_ms, end_ms):
        rows = self.bars["5m"]
        start = bisect_left(rows, start_ms, key=AVAILABLE)
        end = bisect_left(rows, end_ms, key=AVAILABLE)
        return rows[start:end]


def _history_floor(start_ms):
    holdout = package2_plan().final_holdout
    # Clip post-holdout warmup before reading any old unpartitioned store.
    return holdout.end_ms + 1 if start_ms >= holdout.end_ms else 0


class ResearchStore:
    def __init__(self, path):
        self.path = local_path(path)

    def ingest(self, sources: tuple[ArchiveInput, ...] | list[ArchiveInput]) -> DatasetManifest:
        if not sources:
            raise ResearchError("At least one local archive is required")
        if self.path.exists():
            _read_path(self.path)
        with connection(
            self.path, APP_ID, schema=SCHEMA, version=DATA_VERSION, migrate=_migrate
        ) as db:
            if _metadata(db):
                raise ResearchError("Partitioned stores are immutable")
            for source in sources:
                receipt, observations = read_archive(source)
                insert_archive(db, receipt, observations)
            return _manifest(db)

    def manifest(self):
        with _store_read(self.path) as db:
            return _manifest(db)

    def slice(self, symbol, decision_ms, *, limit=WARMUP_BARS):
        validate_symbol(symbol)
        timestamp(decision_ms)
        if type(limit) is not int or limit < 1:
            raise ResearchError("Slice history limit must be positive")
        guard_research_window(decision_ms, decision_ms + 1)
        with _store_read(self.path) as db:
            earliest = _history_floor(decision_ms)

            def visible(series, frame=None):
                frame_clause = " AND frame=?" if frame else ""
                args = (
                    (symbol, earliest, decision_ms, frame, limit)
                    if frame
                    else (symbol, earliest, decision_ms, limit)
                )
                rows = db.execute(
                    f"SELECT * FROM {_series_source(db, series)} WHERE symbol=? "
                    f"AND available_ms>=? AND available_ms<=?{frame_clause}"
                    " ORDER BY available_ms DESC LIMIT ?",
                    args,
                ).fetchall()
                return tuple(_decode(series, row) for row in reversed(rows))

            return MarketSlice(
                symbol,
                decision_ms,
                {frame: visible("klines", frame) for frame in FRAMES},
                visible("funding"),
                visible("oi"),
            )

    def bar_at(self, symbol, frame, open_ms, *, decision_ms):
        validate_symbol(symbol)
        timestamp(open_ms)
        timestamp(decision_ms)
        if frame not in FRAMES or open_ms % FRAMES[frame]:
            raise ResearchError("Invalid bar identity")
        if open_ms + FRAMES[frame] > decision_ms:
            raise LookaheadError("Requested bar is not closed at decision time")
        guard_research_window(open_ms, decision_ms + 1)
        with _store_read(self.path) as db:
            row = db.execute(
                "SELECT * FROM klines WHERE symbol=? AND frame=? AND open_ms=?",
                (symbol, frame, open_ms),
            ).fetchone()
        return (
            MarketSlice(symbol, decision_ms, {}).require_visible(_decode("klines", row))
            if row
            else None
        )

    def dataset(self, symbols, *, start_ms, end_ms, warmup_bars=None, include_manifest=True):
        """Read metadata and time-bounded tapes in one SQLite snapshot."""
        timestamp(start_ms)
        timestamp(end_ms)
        if not 0 <= start_ms < end_ms:
            raise ResearchError("Invalid dataset time range")
        symbols = tuple(symbols)
        if not symbols or len(set(symbols)) != len(symbols):
            raise ResearchError("Expected unique research symbols")
        for symbol in symbols:
            validate_symbol(symbol)
        guard_research_window(start_ms, end_ms)
        requirements = warmup_bars or {}
        with _store_read(self.path) as db:
            metadata = {} if _legacy(db) else _metadata(db)
            if metadata and not (
                int(metadata["start_ms"]) <= start_ms < end_ms <= int(metadata["end_ms"])
            ):
                raise ResearchError(
                    "Requested timestamps are outside the physical development store"
                )
            manifest = self._diagnostic_manifest(db) if include_manifest else None

            def read(symbol, series, frame=None):
                if series == "klines":
                    width = FRAMES[frame]
                    count = requirements.get(frame, WARMUP_BARS)
                    history_start = max(0, start_ms - count * width)
                else:
                    count = requirements.get(series, WARMUP_BARS)
                    if not count:
                        return ()
                    width = FUNDING_WIDTH if series == "funding" else FRAMES["5m"]
                    history_start = max(0, start_ms - max(32 * DAY, count * width + DAY))
                rows = _rows(
                    db,
                    series,
                    symbol,
                    frame,
                    start=max(history_start, _history_floor(start_ms)),
                    end=end_ms - 1,
                )
                return tuple(_decode(series, row) for row in rows)

            tapes = tuple(
                MarketTape(
                    symbol,
                    MappingProxyType({frame: read(symbol, "klines", frame) for frame in FRAMES}),
                    read(symbol, "funding"),
                    read(symbol, "oi"),
                )
                for symbol in sorted(symbols)
            )
        for tape in tapes:
            if requirements:
                tape.slice(start_ms, warmup_bars=requirements)
        return manifest, tapes

    def metadata(self):
        with _store_read(self.path) as db:
            return {} if _legacy(db) else _metadata(db)

    @staticmethod
    def _diagnostic_manifest(db):
        # Historical unpartitioned stores can contain holdout rows. New physical
        # dev stores are clipped at ingestion; for legacy stores exclude them here.
        holdout = package2_plan().final_holdout
        metadata = {} if _legacy(db) else _metadata(db)
        if metadata:
            return _manifest(db)
        return _manifest(db, bounds=(0, holdout.start_ms))


def insert_archive(db, receipt, observations):
    table = receipt.series
    keys = KEYS[table]
    where = " AND ".join(f"{key}=?" for key in keys)
    for record in observations:
        new = values(record)
        marks = ",".join("?" for _ in new)
        cursor = db.execute(f"INSERT OR IGNORE INTO {table} VALUES ({marks})", new)
        if not cursor.rowcount:
            old = db.execute(
                f"SELECT * FROM {table} WHERE {where}",
                tuple(getattr(record, key) for key in keys),
            ).fetchone()
            if old is None or tuple(old) != new:
                raise ResearchError(
                    f"Conflicting archived revision in {receipt.filename} at {record.available_ms}"
                )
    db.execute("INSERT OR IGNORE INTO archives VALUES (?,?,?,?,?,?,?,?,?)", values(receipt))
