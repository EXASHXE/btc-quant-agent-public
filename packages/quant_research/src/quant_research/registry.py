"""Versioned, append-only experiment trials in a local research SQLite database."""

import json
import os
import re
import sqlite3
import stat
import threading
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, fields, is_dataclass
from decimal import Decimal
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType

DECIMAL_TEXT = re.compile(r"[+-]?[0-9]{1,40}(?:\.[0-9]{1,40})?\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
SCHEMA_VERSION = 1
SEALED_FINAL_HOLDOUT_APP_ID = 0x51525332


class ResearchError(ValueError):
    """Invalid, unsupported or incomplete offline research input."""


def _decimal(value):
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, str) and DECIMAL_TEXT.fullmatch(value):
        result = Decimal(value)
    else:
        raise ResearchError("Expected an exact Decimal string")
    if not result.is_finite():
        raise ResearchError("Non-finite Decimal")
    return result


def _digest_text(value):
    if not isinstance(value, str) or not DIGEST.fullmatch(value):
        raise ResearchError("Expected a SHA-256 digest")
    return value


def _jsonable(value):
    if is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _jsonable(item)
            for field in fields(value)
            if (item := getattr(value, field.name)) is not None
            or not field.metadata.get("omit_none")
        }
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise ResearchError("JSON object keys must be strings")
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(item) for item in value]
    if isinstance(value, Decimal):
        return format(_decimal(value), "f")
    if value is None or type(value) in {str, int, bool}:
        return value
    raise ResearchError(f"Unsupported canonical value: {type(value).__name__}")


def _encode(value):
    return json.dumps(
        _jsonable(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _digest(value):
    return sha256(_encode(value).encode()).hexdigest()


def _local_path(path):
    resolved = Path(path).expanduser().resolve()
    if any(part in {".quant-v080", ".quant-v080-venv", ".hermes"} for part in resolved.parts):
        raise ResearchError("Operator runtime paths are outside research scope")
    return resolved


def _freeze(value):
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


_SQLITE_HEADER_MAGIC = b"SQLite format 3\x00"
_SQLITE_HEADER_LEN = 72
_SEALED_HOLDOUT_ERROR_MSG = "SEALED_FINAL_HOLDOUT: Final OOS holdout store is sealed"
_INODE_LOCK = threading.Lock()
_ACTIVE_INODES: dict[tuple[int, int], int] = {}


def _is_sealed_holdout_header(header: bytes) -> bool:
    return (
        len(header) >= _SQLITE_HEADER_LEN
        and header[:16] == _SQLITE_HEADER_MAGIC
        and int.from_bytes(header[68:72], "big") == SEALED_FINAL_HOLDOUT_APP_ID
    )


def _read_header_bytes(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    try:
        chunks: list[bytes] = []
        remaining = _SQLITE_HEADER_LEN
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _create_private_file(path: Path) -> os.stat_result | None:
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        return None
    try:
        os.fchmod(fd, 0o600)
        return os.fstat(fd)
    finally:
        os.close(fd)


def _load_shared_sqlite_util():
    """Return quant_transport.sqlite_util when available so process-wide inode tracking is unified."""
    try:
        from quant_transport import sqlite_util
    except ImportError:
        return None
    return sqlite_util


def _reject_sealed_holdout_file(path: Path) -> None:
    """Lock-safely reject renamed or direct sealed Final Holdout stores before SQLite opens them."""
    shared = _load_shared_sqlite_util()
    if shared is not None:
        try:
            shared.reject_sealed_holdout_sqlite(path)
        except shared.SealedHoldoutError as exc:
            raise ResearchError(str(exc)) from exc
        return
    with _INODE_LOCK:
        try:
            st = os.stat(path)
        except FileNotFoundError:
            return
        if not stat.S_ISREG(st.st_mode):
            return
        key = (st.st_dev, st.st_ino)
        if _ACTIVE_INODES.get(key, 0) > 0:
            return
        try:
            header = _read_header_bytes(path)
        except FileNotFoundError:
            return
        if _is_sealed_holdout_header(header):
            raise ResearchError(_SEALED_HOLDOUT_ERROR_MSG)


@contextmanager
def _guarded_sqlite_inode(path: Path, *, create_private: bool):
    """Enforce lock-safe pre-open Holdout check, optional 0600 creation, and active-inode tracking."""
    shared = _load_shared_sqlite_util()
    if shared is not None:
        try:
            with shared.guarded_sqlite_path(path, create_private=create_private):
                yield
        except (shared.SealedHoldoutError, PermissionError) as exc:
            raise ResearchError(str(exc)) from exc
        return
    key: tuple[int, int] | None = None
    with _INODE_LOCK:
        try:
            lstat_info = os.lstat(path)
        except FileNotFoundError:
            lstat_info = None
        if lstat_info is not None and stat.S_ISLNK(lstat_info.st_mode) and create_private:
            raise ResearchError(f"SQLITE_SYMLINK_FORBIDDEN: {path}")
        created_st: os.stat_result | None = None
        if create_private:
            try:
                created_st = _create_private_file(path)
            except FileNotFoundError:
                created_st = None
        if created_st is not None:
            key = (created_st.st_dev, created_st.st_ino)
            _ACTIVE_INODES[key] = _ACTIVE_INODES.get(key, 0) + 1
        else:
            try:
                st = os.stat(path)
            except FileNotFoundError:
                st = None
            if st is not None and stat.S_ISREG(st.st_mode):
                key = (st.st_dev, st.st_ino)
                if _ACTIVE_INODES.get(key, 0) == 0:
                    try:
                        header = _read_header_bytes(path)
                    except FileNotFoundError:
                        header = b""
                    if _is_sealed_holdout_header(header):
                        raise ResearchError(_SEALED_HOLDOUT_ERROR_MSG)
                _ACTIVE_INODES[key] = _ACTIVE_INODES.get(key, 0) + 1
    try:
        yield
    finally:
        if key is not None:
            with _INODE_LOCK:
                remaining = _ACTIVE_INODES.get(key, 0) - 1
                if remaining > 0:
                    _ACTIVE_INODES[key] = remaining
                else:
                    _ACTIVE_INODES.pop(key, None)


@contextmanager
def _connection(path, application_id, *, schema=None, version=SCHEMA_VERSION):
    raw_path = Path(path).expanduser()
    if schema is not None and raw_path.is_symlink():
        raise ResearchError(f"SQLITE_SYMLINK_FORBIDDEN: {raw_path}")
    path = _local_path(raw_path)
    mode = "rwc" if schema is not None else "ro"
    with _guarded_sqlite_inode(path, create_private=schema is not None):
        conn = sqlite3.connect(
            path.as_uri() + "?mode=" + mode, uri=True, timeout=10, isolation_level=None
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.execute("BEGIN IMMEDIATE" if schema is not None else "BEGIN")
            found = conn.execute("PRAGMA application_id").fetchone()[0]
            found_version = conn.execute("PRAGMA user_version").fetchone()[0]
            if (
                found == 0
                and found_version == 0
                and schema is not None
                and not conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            ):
                for statement in schema:
                    conn.execute(statement)
                conn.execute(f"PRAGMA application_id={application_id}")
                conn.execute(f"PRAGMA user_version={version}")
            elif (found, found_version) != (application_id, version):
                raise ResearchError("File is not a supported QUANT research SQLite database")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()


REGISTRY_SCHEMA = "QUANT_RESEARCH_EXPERIMENT_V1"
APP_ID = 0x51524531
SCHEMA = (
    """CREATE TABLE experiments (
    experiment_id TEXT PRIMARY KEY, dataset_manifest_hash TEXT NOT NULL, spec_hash TEXT NOT NULL,
    trial_index INTEGER NOT NULL, split_config TEXT NOT NULL, metrics_summary TEXT NOT NULL,
    promotion_status TEXT NOT NULL,
    UNIQUE(dataset_manifest_hash, trial_index)
) WITHOUT ROWID""",
)


class PromotionStatus(StrEnum):
    BASELINE = "BASELINE"
    CANDIDATE = "CANDIDATE"
    REJECTED = "REJECTED"
    PROMOTED = "PROMOTED"
    NON_PROMOTABLE = "NON_PROMOTABLE"
    AUDIT_ONLY = "AUDIT_ONLY"


@dataclass(frozen=True, slots=True)
class ExperimentRecord:
    experiment_id: str
    dataset_manifest_hash: str
    spec_hash: str
    trial_index: int
    split_config: Mapping
    metrics_summary: Mapping
    promotion_status: str
    schema_version: str = REGISTRY_SCHEMA


def _record(row):
    data = dict(row)
    for name in ("split_config", "metrics_summary"):
        data[name] = _freeze(json.loads(data[name]))
    return ExperimentRecord(**data)


P3_REGISTRY_PATH = "/root/.quant-research-data/p3_experiments.sqlite"
P3_TRIAL_CAP = 24
P3_SLOTS = {
    "TRACK_A_PRIMARY": tuple(f"TA-{i:02}" for i in range(1, 9)),
    "TRACK_B_PRIMARY": tuple(f"TB-{i:02}" for i in range(1, 7)),
    "TRACK_A_NEIGHBOR": tuple(f"RN-{i:02}" for i in range(1, 5)),
    "TRACK_B_NEIGHBOR": tuple(f"RN-{i:02}" for i in range(5, 9)),
    "AUDIT": ("AU-01", "AU-02"),
    "ANCHOR": ("T00",),
}
P3_TABLE = """CREATE TABLE IF NOT EXISTS p3_trials (
    dataset_manifest_hash TEXT NOT NULL, slot TEXT NOT NULL, spec_hash TEXT NOT NULL,
    slot_group TEXT NOT NULL, promotion_status TEXT NOT NULL, state TEXT NOT NULL,
    metrics_summary TEXT NOT NULL, PRIMARY KEY (dataset_manifest_hash,slot),
    UNIQUE (dataset_manifest_hash,spec_hash)
) WITHOUT ROWID"""


class ExperimentRegistry:
    def __init__(self, path):
        self._raw_path = Path(path).expanduser()
        self.path = _local_path(self._raw_path)

    def _check_writable_path(self):
        if self._raw_path.is_symlink():
            raise ResearchError(f"SQLITE_SYMLINK_FORBIDDEN: {self._raw_path}")

    def register(
        self,
        *,
        dataset_manifest_hash,
        spec_hash,
        split_config,
        metrics_summary,
        promotion_status=PromotionStatus.BASELINE,
    ):
        self._check_writable_path()
        if self.path.name == "p3_experiments.sqlite":
            raise ResearchError("The global P3 registry requires a preregistered trial slot")
        dataset_manifest_hash, spec_hash = map(_digest_text, (dataset_manifest_hash, spec_hash))
        try:
            status = PromotionStatus(promotion_status).value
        except ValueError as exc:
            raise ResearchError("Invalid promotion status") from exc
        split_text, metrics_text = _encode(split_config), _encode(metrics_summary)
        if not split_text.startswith("{") or not metrics_text.startswith("{"):
            raise ResearchError("Experiment split and metrics must be JSON objects")
        with _connection(self.path, APP_ID, schema=SCHEMA) as db:
            trial = (
                1
                + db.execute(
                    "SELECT COALESCE(MAX(trial_index),0) FROM experiments WHERE dataset_manifest_hash=?",
                    (dataset_manifest_hash,),
                ).fetchone()[0]
            )
            identity = _digest(
                [REGISTRY_SCHEMA, dataset_manifest_hash, spec_hash, trial, split_text]
            )
            db.execute(
                "INSERT INTO experiments VALUES (?,?,?,?,?,?,?)",
                (
                    identity,
                    dataset_manifest_hash,
                    spec_hash,
                    trial,
                    split_text,
                    metrics_text,
                    status,
                ),
            )
            row = db.execute(
                "SELECT * FROM experiments WHERE experiment_id=?", (identity,)
            ).fetchone()
            return _record(row)

    def get(self, experiment_id):
        with _connection(self.path, APP_ID) as db:
            row = db.execute(
                "SELECT * FROM experiments WHERE experiment_id=?", (_digest_text(experiment_id),)
            ).fetchone()
            return _record(row) if row is not None else None

    def list(self, dataset_manifest_hash=None):
        with _connection(self.path, APP_ID) as db:
            if dataset_manifest_hash is None:
                rows = db.execute(
                    "SELECT * FROM experiments ORDER BY dataset_manifest_hash,trial_index"
                )
            else:
                rows = db.execute(
                    "SELECT * FROM experiments WHERE dataset_manifest_hash=? ORDER BY trial_index",
                    (_digest_text(dataset_manifest_hash),),
                )
            return tuple(_record(row) for row in rows)

    def reserve_p3(self, *, dataset_manifest_hash, slot, spec_hash):
        self._check_writable_path()
        dataset_manifest_hash, spec_hash = map(_digest_text, (dataset_manifest_hash, spec_hash))
        group = next((group for group, slots in P3_SLOTS.items() if slot in slots), None)
        if group is None:
            raise ResearchError(
                f"Unregistered trial slot or beyond the {P3_TRIAL_CAP}-trial cap: {slot}"
            )
        status = (
            PromotionStatus.BASELINE
            if group == "ANCHOR"
            else PromotionStatus.NON_PROMOTABLE
            if group.endswith("_NEIGHBOR")
            else PromotionStatus.AUDIT_ONLY
            if group == "AUDIT"
            else PromotionStatus.CANDIDATE
        )
        with _connection(self.path, APP_ID, schema=SCHEMA) as db:
            db.execute(P3_TABLE)
            existing = db.execute(
                "SELECT * FROM p3_trials WHERE dataset_manifest_hash=? AND slot=?",
                (dataset_manifest_hash, slot),
            ).fetchone()
            if existing:
                if existing["spec_hash"] != spec_hash:
                    raise ResearchError(f"P3 trial slot {slot} is already frozen")
                return dict(existing)
            duplicate = db.execute(
                "SELECT slot FROM p3_trials WHERE dataset_manifest_hash=? AND spec_hash=?",
                (dataset_manifest_hash, spec_hash),
            ).fetchone()
            if duplicate:
                raise ResearchError(
                    f"Spec already registered at {duplicate['slot']}; stresses reuse that slot"
                )
            count = db.execute(
                "SELECT COUNT(DISTINCT spec_hash) FROM p3_trials WHERE dataset_manifest_hash=? AND slot!='T00'",
                (dataset_manifest_hash,),
            ).fetchone()[0]
            if slot != "T00" and count >= P3_TRIAL_CAP:
                raise ResearchError(f"P3 distinct-spec budget is exhausted ({P3_TRIAL_CAP})")
            values = (dataset_manifest_hash, slot, spec_hash, group, status.value, "RESERVED", "{}")
            db.execute("INSERT INTO p3_trials VALUES (?,?,?,?,?,?,?)", values)
            return dict(
                db.execute(
                    "SELECT * FROM p3_trials WHERE dataset_manifest_hash=? AND slot=?",
                    (dataset_manifest_hash, slot),
                ).fetchone()
            )

    def finish_p3(self, *, dataset_manifest_hash, slot, spec_hash, metrics_summary):
        self._check_writable_path()
        dataset_manifest_hash, spec_hash = map(_digest_text, (dataset_manifest_hash, spec_hash))
        summary = _encode(metrics_summary)
        with _connection(self.path, APP_ID, schema=SCHEMA) as db:
            old = db.execute(
                "SELECT * FROM p3_trials WHERE dataset_manifest_hash=? AND slot=?",
                (dataset_manifest_hash, slot),
            ).fetchone()
            if old is None or old["spec_hash"] != spec_hash:
                raise ResearchError("P3 result does not match a reserved spec")
            if old["state"] == "COMPLETED" and old["metrics_summary"] != summary:
                raise ResearchError("A completed P3 result is immutable")
            db.execute(
                "UPDATE p3_trials SET state='COMPLETED',metrics_summary=? WHERE dataset_manifest_hash=? AND slot=?",
                (summary, dataset_manifest_hash, slot),
            )

    def list_p3(self, dataset_manifest_hash):
        if not self.path.exists():
            return ()
        with _connection(self.path, APP_ID) as db:
            rows = db.execute(
                "SELECT * FROM p3_trials WHERE dataset_manifest_hash=? ORDER BY slot",
                (_digest_text(dataset_manifest_hash),),
            )
            return tuple(
                {**dict(row), "metrics_summary": json.loads(row["metrics_summary"])} for row in rows
            )

    def p3_budget(self, dataset_manifest_hash):
        rows = self.list_p3(dataset_manifest_hash)
        used = sum(row["slot"] != "T00" for row in rows)
        return {
            "cap": P3_TRIAL_CAP,
            "used": used,
            "remaining": P3_TRIAL_CAP - used,
            "remaining_by_group": {
                group: len(slots) - sum(row["slot"] in slots for row in rows)
                for group, slots in P3_SLOTS.items()
                if group != "ANCHOR"
            },
        }
