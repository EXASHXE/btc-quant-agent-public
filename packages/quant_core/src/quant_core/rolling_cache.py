"""Offline-safe causal SQLite rolling history cache for BINANCE_USDM bars."""

from __future__ import annotations

import errno
import json
import os
import re
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType

from quant_transport.routes import INTERVALS, KLINES, Request, is_symbol

APP_ID = 1396130627
USER_VERSION = 2
VENUE = "BINANCE_USDM"
NAMESPACES = ("LIVE_PUBLIC", "RESEARCH_OFFLINE")
NAMESPACE_DIRS = MappingProxyType({
    "LIVE_PUBLIC": "live_public",
    "RESEARCH_OFFLINE": "research_offline",
})
BASES = ("DURABLE_PUBLICATION", "ARCHIVE_FINAL_BAR", "SYNTHETIC")
NAMESPACE_BASES = MappingProxyType({
    "LIVE_PUBLIC": frozenset(("DURABLE_PUBLICATION",)),
    "RESEARCH_OFFLINE": frozenset(("ARCHIVE_FINAL_BAR", "SYNTHETIC")),
})
ACTIONS = ("ACCEPT", "CONFLICT", "INVALIDATE")
FRAMES_MS = MappingProxyType({
    "5m": 300_000,
    "15m": 900_000,
    "1h": 3_600_000,
    "4h": 14_400_000,
    "1d": 86_400_000,
})
RETENTION_OPENS = MappingProxyType({
    "5m": 4032,
    "15m": 96,
    "1h": 168,
    "4h": 90,
    "1d": 64,
})
MAX_VERSIONS_PER_KEY = 16
CHUNK_LIMIT = 499
MAX_CHUNKS = 2
CLOSE_GRACE_MS = 2000
MAX_INT64 = (1 << 63) - 1
MAX_DECIMAL_DIGITS = 40

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
FIXED_DECIMAL_RE = re.compile(r"^[0-9]{1,40}(?:\.[0-9]{1,40})?$")
FORBIDDEN_PATH_PARTS = frozenset({
    ".quant-v080",
    ".quant-v080-venv",
    ".hermes",
    ".quant-research-data",
})
OPERATOR_JOURNAL_MARKERS = ("decision.sqlite", "market_evidence.sqlite")
DB_FILENAME = "bars.sqlite"
ROOT_SUBDIR = "radar-v2"

META_DDL = """CREATE TABLE meta (
 id INTEGER PRIMARY KEY CHECK(id=1),
 namespace TEXT NOT NULL CHECK(namespace IN ('LIVE_PUBLIC','RESEARCH_OFFLINE')),
 generation INTEGER NOT NULL CHECK(generation>=0)
)"""
VERSIONS_DDL = """CREATE TABLE versions (
 symbol TEXT NOT NULL CHECK(length(symbol) BETWEEN 6 AND 24 AND substr(symbol,-4)='USDT'
   AND symbol NOT GLOB '*[^A-Z0-9]*'),
 frame TEXT NOT NULL CHECK(frame IN ('5m','15m','1h','4h','1d')),
 open_ms INTEGER NOT NULL CHECK(open_ms>=0),
 rev INTEGER NOT NULL CHECK(rev>=1),
 close_ms INTEGER NOT NULL CHECK(close_ms>open_ms),
 available_ms INTEGER NOT NULL CHECK(available_ms>=close_ms),
 receipt_ms INTEGER CHECK(receipt_ms IS NULL OR receipt_ms<=available_ms),
 generation INTEGER NOT NULL CHECK(generation>0),
 action TEXT NOT NULL CHECK(action IN ('ACCEPT','CONFLICT','INVALIDATE')),
 basis TEXT NOT NULL CHECK(basis IN ('DURABLE_PUBLICATION','ARCHIVE_FINAL_BAR','SYNTHETIC')),
 source_sha TEXT NOT NULL, row_sha TEXT NOT NULL, payload TEXT NOT NULL,
 chosen_rev INTEGER, evidence_sha TEXT NOT NULL,
 PRIMARY KEY(symbol,frame,open_ms,rev)
) WITHOUT ROWID"""

META_COLUMNS = ("id", "namespace", "generation")
VERSIONS_COLUMNS = (
    "symbol", "frame", "open_ms", "rev", "close_ms", "available_ms", "receipt_ms",
    "generation", "action", "basis", "source_sha", "row_sha", "payload", "chosen_rev",
    "evidence_sha",
)
VERSIONS_SELECT_COLS = (
    "open_ms, rev, close_ms, available_ms, receipt_ms, generation, action, basis, "
    "source_sha, row_sha, payload, chosen_rev, evidence_sha"
)


class CacheError(ValueError):
    """Typed cache policy, schema, integrity, or concurrency error."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def _require(condition: object, code: str, detail: str = "") -> None:
    if not condition:
        raise CacheError(code, detail)


@dataclass(frozen=True)
class CachedBar:
    """Immutable bar satisfying S6-FACTOR OhlcvBar structural fields."""

    symbol: str
    frame: str
    open_ms: int
    close_ms: int
    available_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    quote_volume: Decimal | None
    trade_count: int | None
    taker_buy_volume: Decimal | None
    taker_buy_quote_volume: Decimal | None


@dataclass(frozen=True)
class WriteBar(CachedBar):
    """Verified normalized bar handed off for cache ingest."""

    basis: str
    receipt_ms: int | None
    source_sha: str
    row_sha: str


@dataclass(frozen=True)
class Window:
    """Point-in-time read window result with causal completeness metadata."""

    status: str
    reason: str
    generation: int
    expected: int
    observed: int
    watermark_ms: int | None
    bars: tuple[CachedBar, ...]


@dataclass(frozen=True)
class _PreparedRow:
    symbol: str
    frame: str
    open_ms: int
    close_ms: int
    available_ms: int
    receipt_ms: int | None
    basis: str
    source_sha: str
    row_sha: str
    payload: str


def _check_int64(value: object, name: str, *, minimum: int = 0) -> int:
    if type(value) is not int or not (minimum <= value <= MAX_INT64):
        raise CacheError("INVALID_INTEGER", name)
    return value


def _check_sha256(value: object, name: str) -> str:
    if type(value) is not str or SHA256_RE.fullmatch(value) is None:
        raise CacheError("INVALID_DIGEST", name)
    return value


def _check_symbol(symbol: object) -> str:
    if not is_symbol(symbol):
        raise CacheError("INVALID_SYMBOL", str(symbol))
    return symbol


def _check_frame(frame: object) -> str:
    if type(frame) is not str or frame not in FRAMES_MS:
        raise CacheError("INVALID_FRAME", str(frame))
    if FRAMES_MS[frame] != INTERVALS.get(frame):
        raise CacheError("FRAME_WIDTH_MISMATCH", frame)
    return frame


def _format_decimal(value: object, name: str, *, positive: bool = False) -> tuple[Decimal, str]:
    if not isinstance(value, Decimal) or not value.is_finite() or value.is_signed():
        raise CacheError("INVALID_DECIMAL", name)
    _, digits, exp = value.as_tuple()
    if not isinstance(exp, int):
        raise CacheError("INVALID_DECIMAL", name)
    if exp < 0:
        if -exp > MAX_DECIMAL_DIGITS or max(1, len(digits) + exp) > MAX_DECIMAL_DIGITS:
            raise CacheError("INVALID_DECIMAL", name)
    elif digits != (0,):
        if len(digits) + exp > MAX_DECIMAL_DIGITS:
            raise CacheError("INVALID_DECIMAL", name)
    elif exp > MAX_DECIMAL_DIGITS:
        raise CacheError("INVALID_DECIMAL", name)
    text = format(value, "f")
    if FIXED_DECIMAL_RE.fullmatch(text) is None:
        raise CacheError("INVALID_DECIMAL", name)
    if positive and not (value > 0):
        raise CacheError("INVALID_DECIMAL", name)
    if not positive and not (value >= 0):
        raise CacheError("INVALID_DECIMAL", name)
    return value, text


def _decode_decimal_text(value: object, name: str, *, positive: bool = False) -> Decimal:
    if type(value) is not str or FIXED_DECIMAL_RE.fullmatch(value) is None:
        raise CacheError("CACHE_CORRUPT", f"invalid decimal payload: {name}")
    dec = Decimal(value)
    if not dec.is_finite() or dec.is_signed() or (positive and not (dec > 0)):
        raise CacheError("CACHE_CORRUPT", f"invalid decimal value: {name}")
    return dec


def _validate_and_encode_write_bar(bar: object, namespace: str) -> _PreparedRow:
    if not isinstance(bar, WriteBar):
        raise CacheError("INVALID_WRITE_BAR")
    symbol = _check_symbol(bar.symbol)
    frame = _check_frame(bar.frame)
    width = FRAMES_MS[frame]

    open_ms = _check_int64(bar.open_ms, "open_ms")
    _require(open_ms % width == 0, "UNALIGNED_OPEN_MS", frame)
    close_ms = _check_int64(bar.close_ms, "close_ms")
    _require(close_ms == open_ms + width, "INVALID_CLOSE_MS", frame)
    available_ms = _check_int64(bar.available_ms, "available_ms")
    _require(available_ms >= close_ms, "INVALID_AVAILABLE_MS")

    basis = bar.basis
    if type(basis) is not str or basis not in BASES:
        raise CacheError("INVALID_BASIS", str(basis))
    _require(basis in NAMESPACE_BASES[namespace], "BASIS_NAMESPACE_MISMATCH", f"{namespace}:{basis}")

    if namespace == "LIVE_PUBLIC":
        _require(bar.receipt_ms is not None, "LIVE_RECEIPT_REQUIRED")
        receipt_ms = _check_int64(bar.receipt_ms, "receipt_ms")
        _require(receipt_ms >= CLOSE_GRACE_MS, "FINALITY_GRACE_VIOLATION")
        completed_end = ((receipt_ms - CLOSE_GRACE_MS) // width) * width
        _require(close_ms <= completed_end, "FINALITY_GRACE_VIOLATION")
        _require(receipt_ms <= available_ms, "RECEIPT_AFTER_AVAILABLE")
    else:
        _require(bar.receipt_ms is None, "OFFLINE_RECEIPT_FORBIDDEN")
        receipt_ms = None

    source_sha = _check_sha256(bar.source_sha, "source_sha")
    row_sha = _check_sha256(bar.row_sha, "row_sha")

    o_dec, o_str = _format_decimal(bar.open, "open", positive=True)
    h_dec, h_str = _format_decimal(bar.high, "high", positive=True)
    l_dec, l_str = _format_decimal(bar.low, "low", positive=True)
    c_dec, c_str = _format_decimal(bar.close, "close", positive=True)
    _require(l_dec <= min(o_dec, c_dec) <= max(o_dec, c_dec) <= h_dec, "INVALID_OHLC_ENVELOPE")

    v_dec, v_str = _format_decimal(bar.volume, "volume", positive=False)
    if bar.quote_volume is None:
        qv_dec, qv_str = None, None
    else:
        qv_dec, qv_str = _format_decimal(bar.quote_volume, "quote_volume", positive=False)

    if bar.trade_count is None:
        tc: int | None = None
    else:
        tc = _check_int64(bar.trade_count, "trade_count", minimum=0)

    if bar.taker_buy_volume is None:
        tbv_str = None
    else:
        tbv_dec, tbv_str = _format_decimal(bar.taker_buy_volume, "taker_buy_volume", positive=False)
        _require(tbv_dec <= v_dec, "TAKER_EXCEEDS_VOLUME")

    if bar.taker_buy_quote_volume is None:
        tbqv_str = None
    else:
        _require(qv_dec is not None, "TAKER_QUOTE_WITHOUT_QUOTE_VOLUME")
        assert qv_dec is not None
        tbqv_dec, tbqv_str = _format_decimal(
            bar.taker_buy_quote_volume, "taker_buy_quote_volume", positive=False
        )
        _require(tbqv_dec <= qv_dec, "TAKER_EXCEEDS_QUOTE_VOLUME")

    payload = json.dumps(
        [o_str, h_str, l_str, c_str, v_str, qv_str, tc, tbv_str, tbqv_str],
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return _PreparedRow(
        symbol=symbol,
        frame=frame,
        open_ms=open_ms,
        close_ms=close_ms,
        available_ms=available_ms,
        receipt_ms=receipt_ms,
        basis=basis,
        source_sha=source_sha,
        row_sha=row_sha,
        payload=payload,
    )


def _decode_bar(symbol: str, frame: str, row: sqlite3.Row) -> CachedBar:
    try:
        arr = json.loads(row["payload"])
    except (ValueError, TypeError) as exc:
        raise CacheError("CACHE_CORRUPT", "invalid json payload") from exc
    if type(arr) is not list or len(arr) != 9:
        raise CacheError("CACHE_CORRUPT", "payload array length")
    o_dec = _decode_decimal_text(arr[0], "open", positive=True)
    h_dec = _decode_decimal_text(arr[1], "high", positive=True)
    l_dec = _decode_decimal_text(arr[2], "low", positive=True)
    c_dec = _decode_decimal_text(arr[3], "close", positive=True)
    if not (l_dec <= min(o_dec, c_dec) <= max(o_dec, c_dec) <= h_dec):
        raise CacheError("CACHE_CORRUPT", "payload OHLC envelope")
    v_dec = _decode_decimal_text(arr[4], "volume", positive=False)
    qv_dec = None if arr[5] is None else _decode_decimal_text(arr[5], "quote_volume", positive=False)
    if arr[6] is None:
        tc: int | None = None
    else:
        if type(arr[6]) is not int or not (0 <= arr[6] <= MAX_INT64):
            raise CacheError("CACHE_CORRUPT", "payload trade_count")
        tc = arr[6]
    if arr[7] is None:
        tbv_dec = None
    else:
        tbv_dec = _decode_decimal_text(arr[7], "taker_buy_volume", positive=False)
        if tbv_dec > v_dec:
            raise CacheError("CACHE_CORRUPT", "payload taker_buy_volume")
    if arr[8] is None:
        tbqv_dec = None
    else:
        if qv_dec is None:
            raise CacheError("CACHE_CORRUPT", "payload taker_buy_quote_volume")
        tbqv_dec = _decode_decimal_text(arr[8], "taker_buy_quote_volume", positive=False)
        if tbqv_dec > qv_dec:
            raise CacheError("CACHE_CORRUPT", "payload taker_buy_quote_volume")
    return CachedBar(
        symbol=symbol,
        frame=frame,
        open_ms=row["open_ms"],
        close_ms=row["close_ms"],
        available_ms=row["available_ms"],
        open=o_dec,
        high=h_dec,
        low=l_dec,
        close=c_dec,
        volume=v_dec,
        quote_volume=qv_dec,
        trade_count=tc,
        taker_buy_volume=tbv_dec,
        taker_buy_quote_volume=tbqv_dec,
    )


def _resolve_paths(path: Path, namespace: str) -> tuple[Path, Path]:
    if os.name != "posix":
        raise CacheError("UNSUPPORTED_PLATFORM_ACL")
    if type(namespace) is not str or namespace not in NAMESPACES:
        raise CacheError("INVALID_NAMESPACE", str(namespace))
    if not isinstance(path, Path):
        raise CacheError("INVALID_STATE_PATH", "Path required")
    raw_text = str(path)
    _require(
        path.is_absolute() and "\x00" not in raw_text and ".." not in path.parts
        and path.as_posix() == raw_text and len(path.parts) >= 2,
        "INVALID_STATE_PATH",
    )
    for part in path.parts:
        if part in FORBIDDEN_PATH_PARTS or part.casefold().replace("-", "_").startswith("final_holdout"):
            raise CacheError("FORBIDDEN_STATE_PATH", part)
    default_op = Path(os.path.expanduser("~")) / ".quant-v080"
    if path == default_op or path.is_relative_to(default_op):
        raise CacheError("FORBIDDEN_STATE_PATH", ".quant-v080")

    lane_dir = NAMESPACE_DIRS[namespace]
    if len(path.parts) >= 5 and path.parts[-3] == ROOT_SUBDIR and path.name == DB_FILENAME:
        if path.parts[-2] != lane_dir:
            raise CacheError("NAMESPACE_PATH_MISMATCH", f"{namespace}:{path.parts[-2]}")
        return path.parent.parent.parent, path
    if (
        ROOT_SUBDIR in path.parts[-3:]
        or path.suffix in {".sqlite", ".sqlite3", ".db"}
        or path.name.startswith(DB_FILENAME)
    ):
        raise CacheError("INVALID_STATE_PATH", raw_text)
    return path, path / ROOT_SUBDIR / lane_dir / DB_FILENAME


def _check_dir_stat(info: os.stat_result) -> None:
    _require(
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.getuid()
        and (stat.S_IMODE(info.st_mode) & ~0o700) == 0,
        "INSECURE_DIRECTORY_PERMISSIONS",
    )


def _check_file_stat(info: os.stat_result) -> None:
    _require(
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.getuid()
        and info.st_nlink == 1
        and (stat.S_IMODE(info.st_mode) & ~0o600) == 0,
        "INSECURE_FILE_PERMISSIONS",
    )


def _check_no_git_marker(dir_fd: int) -> None:
    try:
        os.stat(".git", dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise CacheError("FORBIDDEN_GIT_CHECKOUT")


def _check_no_operator_journals(dir_fd: int) -> None:
    for marker in OPERATOR_JOURNAL_MARKERS:
        try:
            os.stat(marker, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        raise CacheError("OPERATOR_JOURNAL_CONFLICT", marker)


def _map_open_oserror(exc: OSError) -> CacheError:
    if exc.errno == errno.ELOOP:
        return CacheError("SYMLINK_REJECTED")
    if exc.errno == errno.ENOTDIR:
        return CacheError("INVALID_STATE_PATH")
    return CacheError("STATE_OPEN_FAILED", exc.strerror or type(exc).__name__)


def _map_dir_open_oserror(exc: OSError, dir_fd: int, name: str) -> CacheError:
    if exc.errno == errno.ENOTDIR:
        try:
            info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                return CacheError("SYMLINK_REJECTED", name)
        except OSError:
            pass
    return _map_open_oserror(exc)


@contextmanager
def _open_dir_chain(target: Path) -> Iterator[int]:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open("/", flags)
    try:
        for child in target.parts[1:]:
            _check_no_git_marker(fd)
            try:
                next_fd = os.open(child, flags, dir_fd=fd)
            except FileNotFoundError:
                raise
            except OSError as exc:
                raise _map_dir_open_oserror(exc, fd, child) from exc
            os.close(fd)
            fd = next_fd
        _check_no_git_marker(fd)
        yield fd
    finally:
        os.close(fd)


def _open_or_create_subdir(parent_fd: int, name: str, *, create: bool) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
        except OSError as exc:
            raise _map_open_oserror(exc) from exc
    try:
        sub_fd = os.open(name, flags, dir_fd=parent_fd)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise _map_dir_open_oserror(exc, parent_fd, name) from exc
    try:
        _check_no_git_marker(sub_fd)
        _check_dir_stat(os.fstat(sub_fd))
    except BaseException:
        os.close(sub_fd)
        raise
    return sub_fd


def _check_sidecars(lane_fd: int) -> bool:
    for suffix in ("-wal", "-shm"):
        try:
            os.stat(DB_FILENAME + suffix, dir_fd=lane_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        raise CacheError("UNSUPPORTED_JOURNAL_MODE", suffix)
    try:
        jinfo = os.stat(DB_FILENAME + "-journal", dir_fd=lane_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(jinfo.st_mode):
        raise CacheError("SYMLINK_REJECTED", "-journal")
    _check_file_stat(jinfo)
    return True


def _verify_and_prepare_fs(root_dir: Path, lane_dir: str, *, create: bool) -> bool:
    if create:
        with _open_dir_chain(root_dir.parent) as parent_fd:
            try:
                os.mkdir(root_dir.name, 0o700, dir_fd=parent_fd)
            except FileExistsError:
                pass
            except OSError as exc:
                raise _map_open_oserror(exc) from exc
    with _open_dir_chain(root_dir) as root_fd:
        _check_dir_stat(os.fstat(root_fd))
        _check_no_operator_journals(root_fd)
        v2_fd = _open_or_create_subdir(root_fd, ROOT_SUBDIR, create=create)
        try:
            lane_fd = _open_or_create_subdir(v2_fd, lane_dir, create=create)
        finally:
            os.close(v2_fd)
        try:
            had_journal = _check_sidecars(lane_fd)
            oflags = (os.O_RDWR | os.O_CREAT) if create else os.O_RDONLY
            oflags |= os.O_NOFOLLOW | os.O_CLOEXEC
            try:
                db_fd = os.open(DB_FILENAME, oflags, 0o600, dir_fd=lane_fd)
            except FileNotFoundError:
                raise
            except OSError as exc:
                raise _map_open_oserror(exc) from exc
            try:
                _check_file_stat(os.fstat(db_fd))
            finally:
                os.close(db_fd)
            return had_journal
        finally:
            os.close(lane_fd)


def _is_readonly_recovery_error(exc: sqlite3.Error, *, had_journal: bool) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    readonly_codes = {sqlite3.SQLITE_READONLY}
    for attr in ("SQLITE_READONLY_RECOVERY", "SQLITE_READONLY_CANTLOCK"):
        val = getattr(sqlite3, attr, None)
        if isinstance(val, int):
            readonly_codes.add(val)
    if code in readonly_codes:
        return True
    msg = str(exc).lower()
    if "readonly" in msg:
        return True
    return had_journal and isinstance(exc, sqlite3.OperationalError) and "corrupt" not in msg


def _is_corrupt_error(exc: sqlite3.Error) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    corrupt_codes = {sqlite3.SQLITE_CORRUPT}
    for attr in ("SQLITE_NOTADB", "SQLITE_CORRUPT_VTAB", "SQLITE_CORRUPT_SEQUENCE"):
        val = getattr(sqlite3, attr, None)
        if isinstance(val, int):
            corrupt_codes.add(val)
    if code in corrupt_codes:
        return True
    msg = str(exc).lower()
    return any(
        tok in msg
        for tok in (
            "malformed",
            "not a database",
            "file is not a database",
            "corrupt",
            "could not decode to utf-8",
        )
    )


class SnapshotReader:
    """Consistent single-transaction read-only snapshot over RollingCache."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self._db = db
        self._closed = False

    def close(self) -> None:
        self._closed = True

    def _conn(self) -> sqlite3.Connection:
        if self._closed:
            raise CacheError("SNAPSHOT_CLOSED")
        return self._db

    def _select_visible(
        self, symbol: str, frame: str, end_ms: int, count: int, as_of_ms: int
    ) -> tuple[sqlite3.Connection, int, int, dict[int, sqlite3.Row]]:
        db = self._conn()
        symbol = _check_symbol(symbol)
        frame = _check_frame(frame)
        width = FRAMES_MS[frame]
        retention = RETENTION_OPENS[frame]

        end_ms = _check_int64(end_ms, "end_ms", minimum=width)
        _require(end_ms % width == 0, "UNALIGNED_END_MS", frame)
        if type(count) is not int or not (1 <= count <= retention):
            raise CacheError("INVALID_COUNT", frame)
        as_of_ms = _check_int64(as_of_ms, "as_of_ms")
        _require(as_of_ms >= end_ms, "AS_OF_BEFORE_END")

        start_ms = end_ms - count * width
        _require(start_ms >= 0, "INVALID_WINDOW_START")

        newest_row = db.execute(
            "SELECT close_ms FROM versions WHERE symbol=? AND frame=? "
            "ORDER BY open_ms DESC, rev DESC LIMIT 1",
            (symbol, frame),
        ).fetchone()
        if newest_row is not None:
            floor_ms = newest_row["close_ms"] - retention * width
            if start_ms < floor_ms:
                raise ValueError("OUT_OF_RETENTION")

        rows = db.execute(
            f"SELECT {VERSIONS_SELECT_COLS} FROM versions "
            "WHERE symbol=? AND frame=? AND open_ms>=? AND open_ms<? AND available_ms<=? "
            "ORDER BY open_ms ASC, rev ASC",
            (symbol, frame, start_ms, end_ms, as_of_ms),
        ).fetchall()

        selected: dict[int, sqlite3.Row] = {}
        for row in rows:
            open_ms = row["open_ms"]
            prev = selected.get(open_ms)
            if prev is not None and row["available_ms"] < prev["available_ms"]:
                raise CacheError("CACHE_CORRUPT", "non-monotonic version availability")
            selected[open_ms] = row
        return db, start_ms, width, selected

    def window(
        self, symbol: str, frame: str, *, end_ms: int, count: int, as_of_ms: int
    ) -> Window:
        db, start_ms, width, selected = self._select_visible(
            symbol, frame, end_ms, count, as_of_ms
        )
        expected = count
        generation = max((r["generation"] for r in selected.values()), default=0)
        observed = sum(1 for r in selected.values() if r["action"] == "ACCEPT")

        watermark_ms: int | None = None
        cursor = start_ms
        while cursor < end_ms:
            row = selected.get(cursor)
            if row is None or row["action"] != "ACCEPT":
                break
            watermark_ms = cursor + width
            cursor += width

        if any(r["action"] != "ACCEPT" for r in selected.values()):
            return Window(
                status="DATA_GAP",
                reason=f"DATA_GAP:{frame}",
                generation=generation,
                expected=expected,
                observed=observed,
                watermark_ms=watermark_ms,
                bars=(),
            )

        if observed == expected:
            bars = tuple(
                _decode_bar(symbol, frame, selected[k])
                for k in range(start_ms, end_ms, width)
            )
            return Window(
                status="OK",
                reason="",
                generation=generation,
                expected=expected,
                observed=observed,
                watermark_ms=watermark_ms,
                bars=bars,
            )

        suffix_start = end_ms - observed * width
        is_suffix = observed == 0 or min(selected) == suffix_start
        if not is_suffix:
            return Window(
                status="DATA_GAP",
                reason=f"DATA_GAP:{frame}",
                generation=generation,
                expected=expected,
                observed=observed,
                watermark_ms=watermark_ms,
                bars=(),
            )

        earlier = db.execute(
            "SELECT 1 FROM versions WHERE symbol=? AND frame=? AND open_ms<? AND available_ms<=? LIMIT 1",
            (symbol, frame, start_ms, as_of_ms),
        ).fetchone()
        if earlier is not None:
            return Window(
                status="DATA_GAP",
                reason=f"DATA_GAP:{frame}",
                generation=generation,
                expected=expected,
                observed=observed,
                watermark_ms=watermark_ms,
                bars=(),
            )

        return Window(
            status="WARMUP",
            reason=f"FEATURE_WARMUP:{frame}",
            generation=generation,
            expected=expected,
            observed=observed,
            watermark_ms=watermark_ms,
            bars=(),
        )

    def missing(
        self, symbol: str, frame: str, *, end_ms: int, count: int, as_of_ms: int
    ) -> tuple[tuple[int, int], ...]:
        _, start_ms, width, selected = self._select_visible(
            symbol, frame, end_ms, count, as_of_ms
        )
        spans: list[tuple[int, int]] = []
        run_start: int | None = None
        for open_ms in range(start_ms, end_ms, width):
            if open_ms not in selected:
                if run_start is None:
                    run_start = open_ms
            elif run_start is not None:
                spans.append((run_start, open_ms))
                run_start = None
        if run_start is not None:
            spans.append((run_start, end_ms))
        return tuple(spans)

    def collection_rows(self, symbol, frame, *, end_ms, count, as_of_ms):
        """Return the newest accepted close and usable rows for one collection window."""
        db, start, width, selected = self._select_visible(symbol, frame, end_ms, count, as_of_ms)
        newest = db.execute(
            "SELECT close_ms,available_ms FROM versions WHERE symbol=? AND frame=? "
            "ORDER BY open_ms DESC,rev DESC LIMIT 1", (symbol, frame),
        ).fetchone()
        if newest is None:
            return None, ()
        _require(newest["available_ms"] <= as_of_ms, "COLLECTION_WATERMARK_NOT_VISIBLE")
        _require(all(row["action"] == "ACCEPT" and start <= opened < end_ms and opened % width == 0
                     and row["close_ms"] == opened + width and row["available_ms"] >= row["close_ms"]
                     for opened, row in selected.items()), "COLLECTION_CACHE_ANOMALY")
        return newest["close_ms"], tuple(
            (_decode_bar(symbol, frame, row), _check_sha256(row["row_sha"], "row_sha"),
             _check_sha256(row["source_sha"], "source_sha"))
            for row in selected.values()
        )

    def version_refs(
        self, symbol: str, frame: str, *, end_ms: int, count: int, as_of_ms: int
    ) -> tuple[tuple[int, int, str, str, str, str], ...]:
        _, _, _, selected = self._select_visible(symbol, frame, end_ms, count, as_of_ms)
        return tuple(
            (
                row["open_ms"],
                row["rev"],
                row["action"],
                row["row_sha"],
                row["source_sha"],
                row["evidence_sha"],
            )
            for key in sorted(selected)
            for row in (selected[key],)
        )


class RollingCache:
    """Hardened single-namespace, single-basis causal SQLite bar cache."""

    def __init__(self, path: Path, namespace: str, *, create: bool = False) -> None:
        self.root, self.path = _resolve_paths(path, namespace)
        self.namespace = namespace
        self._lane_dir = NAMESPACE_DIRS[namespace]
        _verify_and_prepare_fs(self.root, self._lane_dir, create=create)
        if create:
            with self._write_connection(initial=True) as db:
                app = db.execute("PRAGMA application_id").fetchone()[0]
                uv = db.execute("PRAGMA user_version").fetchone()[0]
                has_schema = db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
                if app == 0 and uv == 0 and has_schema is None:
                    db.execute(META_DDL)
                    db.execute(VERSIONS_DDL)
                    db.execute(f"PRAGMA application_id={APP_ID}")
                    db.execute(f"PRAGMA user_version={USER_VERSION}")
                    db.execute(
                        "INSERT INTO meta(id, namespace, generation) VALUES (1, ?, 0)",
                        (self.namespace,),
                    )
                else:
                    self._check_quick(db)
                self._verify_identity(db)
                if uv == 1:
                    db.execute("ALTER TABLE versions RENAME TO versions_v1")
                    db.execute(VERSIONS_DDL)
                    db.execute("INSERT INTO versions SELECT * FROM versions_v1")
                    db.execute("DROP TABLE versions_v1")
                    db.execute(f"PRAGMA user_version={USER_VERSION}")
        else:
            with self._read_connection():
                pass

    @staticmethod
    def _check_quick(db: sqlite3.Connection) -> None:
        rows = [tuple(r) for r in db.execute("PRAGMA quick_check").fetchall()]
        if rows != [("ok",)]:
            raise CacheError("CACHE_CORRUPT", "quick_check failed")

    def _verify_identity(self, db: sqlite3.Connection) -> None:
        app = db.execute("PRAGMA application_id").fetchone()[0]
        uv = db.execute("PRAGMA user_version").fetchone()[0]
        _require(app == APP_ID and uv in (1, USER_VERSION), "INVALID_CACHE_SCHEMA_IDENTITY")

        jmode = str(db.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        _require(jmode == "delete", "UNSUPPORTED_JOURNAL_MODE", jmode)

        objs = {
            (row["type"], row["name"])
            for row in db.execute(
                "SELECT type, name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        _require(objs == {("table", "meta"), ("table", "versions")}, "INVALID_CACHE_SCHEMA_OBJECTS")

        tlist = {
            row["name"]: dict(row)
            for row in db.execute("PRAGMA table_list").fetchall()
            if row["name"] in {"meta", "versions"}
        }
        _require(
            set(tlist) == {"meta", "versions"} and tlist["versions"]["wr"] == 1,
            "INVALID_CACHE_SCHEMA_STRUCTURE",
        )

        meta_cols = tuple(r["name"] for r in db.execute("PRAGMA table_info('meta')").fetchall())
        ver_cols = tuple(r["name"] for r in db.execute("PRAGMA table_info('versions')").fetchall())
        _require(
            meta_cols == META_COLUMNS and ver_cols == VERSIONS_COLUMNS,
            "INVALID_CACHE_COLUMNS",
        )

        meta_rows = db.execute("SELECT id, namespace, generation FROM meta").fetchall()
        _require(len(meta_rows) == 1, "INVALID_META_ROW")
        mrow = meta_rows[0]
        _require(
            mrow["id"] == 1
            and mrow["namespace"] == self.namespace
            and type(mrow["generation"]) is int
            and mrow["generation"] >= 0,
            "NAMESPACE_OR_META_MISMATCH",
        )

        bases = [r[0] for r in db.execute("SELECT DISTINCT basis FROM versions").fetchall()]
        _require(len(bases) <= 1, "MIXED_STORE_BASIS")
        if bases:
            _require(bases[0] in NAMESPACE_BASES[self.namespace], "BASIS_NAMESPACE_MISMATCH")

    @contextmanager
    def _write_connection(self, *, initial: bool = False) -> Iterator[sqlite3.Connection]:
        had_journal = _verify_and_prepare_fs(self.root, self._lane_dir, create=False)
        uri = f"{self.path.as_uri()}?mode=rw"
        db = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=3.0)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA busy_timeout=3000")
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("PRAGMA synchronous=FULL")
            cur_mode = str(db.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            if cur_mode == "wal":
                raise CacheError("UNSUPPORTED_JOURNAL_MODE", "wal")
            mode = str(db.execute("PRAGMA journal_mode=DELETE").fetchone()[0]).lower()
            _require(mode == "delete", "UNSUPPORTED_JOURNAL_MODE", mode)
            db.execute("BEGIN IMMEDIATE")
            if not initial:
                if had_journal:
                    self._check_quick(db)
                self._verify_identity(db)
            yield db
            if db.in_transaction:
                db.execute("COMMIT")
        except sqlite3.Error as exc:
            if db.in_transaction:
                db.execute("ROLLBACK")
            if _is_corrupt_error(exc):
                raise CacheError("CACHE_CORRUPT", str(exc)) from exc
            raise CacheError("SQLITE_WRITE_ERROR", str(exc)) from exc
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            db.close()

    @contextmanager
    def _read_connection(self) -> Iterator[sqlite3.Connection]:
        had_journal = _verify_and_prepare_fs(self.root, self._lane_dir, create=False)
        uri = f"{self.path.as_uri()}?mode=ro"
        db = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=3.0)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA busy_timeout=3000")
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            self._verify_identity(db)
            yield db
            if db.in_transaction:
                db.execute("ROLLBACK")
        except sqlite3.Error as exc:
            if db.in_transaction:
                db.execute("ROLLBACK")
            if _is_readonly_recovery_error(exc, had_journal=had_journal):
                raise CacheError("SOURCE_UNAVAILABLE", str(exc)) from exc
            if _is_corrupt_error(exc):
                raise CacheError("CACHE_CORRUPT", str(exc)) from exc
            raise CacheError("SQLITE_READ_ERROR", str(exc)) from exc
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            db.close()

    @contextmanager
    def snapshot(self) -> Iterator[SnapshotReader]:
        with self._read_connection() as db:
            reader = SnapshotReader(db)
            try:
                yield reader
            finally:
                reader.close()

    def window(
        self, symbol: str, frame: str, *, end_ms: int, count: int, as_of_ms: int
    ) -> Window:
        with self.snapshot() as reader:
            return reader.window(symbol, frame, end_ms=end_ms, count=count, as_of_ms=as_of_ms)

    def missing(
        self, symbol: str, frame: str, *, end_ms: int, count: int, as_of_ms: int
    ) -> tuple[tuple[int, int], ...]:
        with self.snapshot() as reader:
            return reader.missing(symbol, frame, end_ms=end_ms, count=count, as_of_ms=as_of_ms)

    def version_refs(
        self, symbol: str, frame: str, *, end_ms: int, count: int, as_of_ms: int
    ) -> tuple[tuple[int, int, str, str, str, str], ...]:
        with self.snapshot() as reader:
            return reader.version_refs(
                symbol, frame, end_ms=end_ms, count=count, as_of_ms=as_of_ms
            )

    def ingest(self, rows: tuple[WriteBar, ...]) -> int:
        if not isinstance(rows, tuple):
            raise CacheError("INVALID_BATCH_TYPE", "tuple[WriteBar, ...] required")
        if not rows:
            with self._read_connection() as db:
                return int(db.execute("SELECT generation FROM meta WHERE id=1").fetchone()[0])

        prepared = [_validate_and_encode_write_bar(bar, self.namespace) for bar in rows]
        batch_symbol = prepared[0].symbol
        batch_basis = prepared[0].basis
        by_frame: dict[str, list[_PreparedRow]] = {}
        for item in prepared:
            _require(item.symbol == batch_symbol, "MIXED_SYMBOL_BATCH")
            _require(item.basis == batch_basis, "MIXED_BASIS_BATCH")
            bucket = by_frame.setdefault(item.frame, [])
            if bucket:
                prev_open = bucket[-1].open_ms
                if item.open_ms == prev_open:
                    raise CacheError("DUPLICATE_KEY_IN_BATCH", f"{item.frame}:{item.open_ms}")
                if item.open_ms < prev_open:
                    raise CacheError("REORDERED_KEY_IN_BATCH", f"{item.frame}:{item.open_ms}")
            bucket.append(item)

        with self._write_connection() as db:
            existing_bases = [r[0] for r in db.execute("SELECT DISTINCT basis FROM versions").fetchall()]
            if existing_bases and existing_bases != [batch_basis]:
                raise CacheError("BASIS_MISMATCH", f"{existing_bases[0]}!={batch_basis}")

            current_gen = int(db.execute("SELECT generation FROM meta WHERE id=1").fetchone()[0])
            frame_floors: dict[str, int] = {}
            pending_inserts: list[tuple[object, ...]] = []

            for frame, frame_rows in by_frame.items():
                width = FRAMES_MS[frame]
                retention = RETENTION_OPENS[frame]
                newest_row = db.execute(
                    "SELECT close_ms FROM versions WHERE symbol=? AND frame=? "
                    "ORDER BY open_ms DESC, rev DESC LIMIT 1",
                    (batch_symbol, frame),
                ).fetchone()
                existing_max_close = newest_row["close_ms"] if newest_row is not None else None
                incoming_max_close = frame_rows[-1].close_ms
                new_max_close = (
                    incoming_max_close
                    if existing_max_close is None
                    else max(existing_max_close, incoming_max_close)
                )
                floor_ms = new_max_close - retention * width
                if frame_rows[0].open_ms < floor_ms:
                    raise ValueError("OUT_OF_RETENTION")
                frame_floors[frame] = floor_ms

                existing_rows = db.execute(
                    f"SELECT {VERSIONS_SELECT_COLS} FROM versions "
                    "WHERE symbol=? AND frame=? AND open_ms>=? AND open_ms<=? "
                    "ORDER BY open_ms ASC, rev ASC",
                    (batch_symbol, frame, frame_rows[0].open_ms, frame_rows[-1].open_ms),
                ).fetchall()
                by_open: dict[int, list[sqlite3.Row]] = {}
                for erow in existing_rows:
                    by_open.setdefault(erow["open_ms"], []).append(erow)

                for item in frame_rows:
                    versions = by_open.get(item.open_ms)
                    if not versions:
                        pending_inserts.append((
                            item.symbol,
                            item.frame,
                            item.open_ms,
                            1,
                            item.close_ms,
                            item.available_ms,
                            item.receipt_ms,
                            0,
                            "ACCEPT",
                            item.basis,
                            item.source_sha,
                            item.row_sha,
                            item.payload,
                            None,
                            item.source_sha,
                        ))
                        continue

                    for prev in versions:
                        if prev["row_sha"] == item.row_sha and prev["payload"] != item.payload:
                            raise CacheError("ROW_SHA_PAYLOAD_MISMATCH")

                    if any(
                        prev["chosen_rev"] is None
                        and prev["action"] in ("ACCEPT", "CONFLICT")
                        and prev["source_sha"] == item.source_sha
                        and prev["row_sha"] == item.row_sha
                        and prev["payload"] == item.payload
                        and prev["available_ms"] == item.available_ms
                        and prev["receipt_ms"] == item.receipt_ms
                        for prev in versions
                    ):
                        continue

                    head = versions[-1]
                    if head["row_sha"] == item.row_sha and head["payload"] == item.payload:
                        continue

                    if item.available_ms < head["available_ms"]:
                        raise CacheError("OUT_OF_ORDER_AVAILABLE_MS")
                    next_rev = head["rev"] + 1
                    if next_rev > MAX_VERSIONS_PER_KEY:
                        raise CacheError("MAX_VERSIONS_EXCEEDED")

                    pending_inserts.append((
                        item.symbol,
                        item.frame,
                        item.open_ms,
                        next_rev,
                        item.close_ms,
                        item.available_ms,
                        item.receipt_ms,
                        0,
                        "CONFLICT",
                        item.basis,
                        item.source_sha,
                        item.row_sha,
                        item.payload,
                        None,
                        item.source_sha,
                    ))

            if not pending_inserts:
                return current_gen

            next_gen = current_gen + 1
            stamped_inserts = [
                (*row[:7], next_gen, *row[8:]) for row in pending_inserts
            ]
            db.executemany(
                "INSERT INTO versions(symbol,frame,open_ms,rev,close_ms,available_ms,"
                "receipt_ms,generation,action,basis,source_sha,row_sha,payload,"
                "chosen_rev,evidence_sha) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                stamped_inserts,
            )
            db.execute("UPDATE meta SET generation=? WHERE id=1", (next_gen,))
            for frame, floor_ms in frame_floors.items():
                db.execute(
                    "DELETE FROM versions WHERE symbol=? AND frame=? AND open_ms<?",
                    (batch_symbol, frame, floor_ms),
                )
            return next_gen

    def resolve(
        self,
        symbol: str,
        frame: str,
        open_ms: int,
        *,
        expected_rev: int,
        choose_rev: int | None,
        audit_ms: int,
        evidence_sha: str,
    ) -> int:
        symbol = _check_symbol(symbol)
        frame = _check_frame(frame)
        width = FRAMES_MS[frame]
        retention = RETENTION_OPENS[frame]
        open_ms = _check_int64(open_ms, "open_ms")
        _require(open_ms % width == 0, "UNALIGNED_OPEN_MS", frame)
        if type(expected_rev) is not int or not (1 <= expected_rev <= MAX_VERSIONS_PER_KEY):
            raise CacheError("INVALID_EXPECTED_REV")
        if choose_rev is not None and (
            type(choose_rev) is not int or not (1 <= choose_rev <= MAX_VERSIONS_PER_KEY)
        ):
            raise CacheError("INVALID_CHOOSE_REV")
        audit_ms = _check_int64(audit_ms, "audit_ms")
        evidence_sha = _check_sha256(evidence_sha, "evidence_sha")

        with self._write_connection() as db:
            newest_row = db.execute(
                "SELECT close_ms FROM versions WHERE symbol=? AND frame=? "
                "ORDER BY open_ms DESC, rev DESC LIMIT 1",
                (symbol, frame),
            ).fetchone()
            if newest_row is not None and open_ms < newest_row["close_ms"] - retention * width:
                raise ValueError("OUT_OF_RETENTION")

            versions = db.execute(
                f"SELECT {VERSIONS_SELECT_COLS} FROM versions "
                "WHERE symbol=? AND frame=? AND open_ms=? ORDER BY rev ASC",
                (symbol, frame, open_ms),
            ).fetchall()
            _require(bool(versions), "KEY_NOT_FOUND")

            for row in versions:
                if row["evidence_sha"] != evidence_sha:
                    continue
                is_resolve = (
                    (row["action"] == "ACCEPT" and row["chosen_rev"] is not None)
                    or (row["action"] == "INVALIDATE" and row["chosen_rev"] is None)
                )
                same_choice = (
                    (choose_rev is None and row["action"] == "INVALIDATE" and row["chosen_rev"] is None)
                    or (
                        choose_rev is not None
                        and row["action"] == "ACCEPT"
                        and row["chosen_rev"] == choose_rev
                    )
                )
                if (
                    is_resolve
                    and row["rev"] - 1 == expected_rev
                    and row["available_ms"] == audit_ms
                    and same_choice
                ):
                    return int(row["generation"])
                raise CacheError("AUDIT_DIGEST_CONFLICT")

            head = versions[-1]
            if expected_rev != head["rev"]:
                raise CacheError("REVISION_RACE", f"expected={expected_rev},head={head['rev']}")
            _require(audit_ms > head["available_ms"], "INVALID_AUDIT_MS")

            next_rev = head["rev"] + 1
            if next_rev > MAX_VERSIONS_PER_KEY:
                raise CacheError("MAX_VERSIONS_EXCEEDED")

            current_gen = int(db.execute("SELECT generation FROM meta WHERE id=1").fetchone()[0])
            next_gen = current_gen + 1

            if choose_rev is None:
                source_row = head
                action = "INVALIDATE"
                chosen_rev = None
            else:
                chosen = next((v for v in versions if v["rev"] == choose_rev), None)
                _require(
                    chosen is not None
                    and chosen["chosen_rev"] is None
                    and chosen["action"] in ("ACCEPT", "CONFLICT"),
                    "INVALID_CHOOSE_REV",
                )
                assert chosen is not None
                source_row = chosen
                action = "ACCEPT"
                chosen_rev = chosen["rev"]

            db.execute(
                "INSERT INTO versions(symbol,frame,open_ms,rev,close_ms,available_ms,"
                "receipt_ms,generation,action,basis,source_sha,row_sha,payload,"
                "chosen_rev,evidence_sha) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    symbol,
                    frame,
                    open_ms,
                    next_rev,
                    source_row["close_ms"],
                    audit_ms,
                    source_row["receipt_ms"],
                    next_gen,
                    action,
                    source_row["basis"],
                    source_row["source_sha"],
                    source_row["row_sha"],
                    source_row["payload"],
                    chosen_rev,
                    evidence_sha,
                ),
            )
            db.execute("UPDATE meta SET generation=? WHERE id=1", (next_gen,))
            return next_gen


def plan_chunks(
    symbol: str,
    frame: str,
    spans: tuple[tuple[int, int], ...],
    *,
    max_requests: int,
    max_weight: int,
) -> tuple[Request, ...]:
    """Plan up to 2 aligned offline kline Request chunks without sending."""
    symbol = _check_symbol(symbol)
    frame = _check_frame(frame)
    width = FRAMES_MS[frame]
    if not isinstance(spans, tuple):
        raise CacheError("INVALID_SPANS")
    if type(max_requests) is not int or max_requests < 0:
        raise CacheError("INVALID_MAX_REQUESTS")
    if type(max_weight) is not int or max_weight < 0:
        raise CacheError("INVALID_MAX_WEIGHT")

    normalized: list[tuple[int, int]] = []
    for span in spans:
        if not isinstance(span, tuple) or len(span) != 2:
            raise CacheError("INVALID_SPAN")
        start_ms, end_ms = span
        if type(start_ms) is not int or type(end_ms) is not int:
            raise CacheError("INVALID_SPAN")
        if not (0 < start_ms < end_ms <= MAX_INT64):
            raise CacheError("INVALID_SPAN")
        if start_ms % width != 0 or end_ms % width != 0:
            raise CacheError("UNALIGNED_SPAN")
        normalized.append((start_ms, end_ms))

    normalized.sort(key=lambda pair: pair[0])
    for idx in range(1, len(normalized)):
        if normalized[idx][0] < normalized[idx - 1][1]:
            raise CacheError("OVERLAPPING_SPANS")

    req_cap = min(max_requests, MAX_CHUNKS)
    if req_cap == 0 or max_weight == 0 or not normalized:
        return ()

    planned: list[Request] = []
    used_weight = 0
    for start_ms, end_ms in normalized:
        cursor = start_ms
        while cursor < end_ms:
            if len(planned) >= req_cap:
                return tuple(planned)
            remaining = (end_ms - cursor) // width
            limit = min(CHUNK_LIMIT, remaining)
            req = Request(
                KLINES,
                {
                    "symbol": symbol,
                    "interval": frame,
                    "startTime": cursor,
                    "endTime": cursor + (limit - 1) * width,
                    "limit": limit,
                },
            )
            weight, _ = req.validate(1, (symbol,))
            if used_weight + weight > max_weight:
                return tuple(planned)
            planned.append(req)
            used_weight += weight
            cursor += limit * width
    return tuple(planned)
