"""Shared fail-closed SQLite connection helpers for QUANT stores (stdlib-only)."""

from __future__ import annotations

import os
import sqlite3
import stat
import threading
from collections.abc import Collection, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

DELIVERY_DOMAIN_DB = "bridge_outbox.sqlite"
DELIVERY_DOMAIN_APP_ID = 0x51424F58  # 'QBOX'
DELIVERY_DOMAIN_USER_VERSION = 1

RADAR_OPS_DOMAIN_DB = "radar_ops.sqlite"
RADAR_OPS_DOMAIN_APP_ID = 0x51524F50  # 'QROP'
RADAR_OPS_DOMAIN_USER_VERSION = 1

WORKSPACE_DOMAIN_DB = "workspace_state.sqlite"
WORKSPACE_DOMAIN_APP_ID = 0x51575354  # 'QWST'
WORKSPACE_DOMAIN_USER_VERSION = 1

SEALED_FINAL_HOLDOUT_APP_ID = 0x51525332
_SQLITE_HEADER_MAGIC = b"SQLite format 3\x00"
_SQLITE_HEADER_LEN = 72
_SEALED_HOLDOUT_ERROR_MSG = "SEALED_FINAL_HOLDOUT: Final OOS holdout store is sealed"

_INODE_LOCK = threading.Lock()
_ACTIVE_INODES: dict[tuple[int, int], int] = {}


class SealedHoldoutError(RuntimeError):
    """Fail-closed error raised before opening a sealed Final Holdout SQLite store."""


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
    """Atomically create a brand-new 0600 regular file if absent; return stat or None if it exists."""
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


def reject_sealed_holdout_sqlite(path: Path | str) -> None:
    """Lock-safely reject a sealed Final Holdout SQLite file before sqlite3.connect()."""
    target = Path(path)
    with _INODE_LOCK:
        try:
            st = os.stat(target)
        except FileNotFoundError:
            return
        if not stat.S_ISREG(st.st_mode):
            return
        key = (st.st_dev, st.st_ino)
        if _ACTIVE_INODES.get(key, 0) > 0:
            return
        try:
            header = _read_header_bytes(target)
        except FileNotFoundError:
            return
        if _is_sealed_holdout_header(header):
            raise SealedHoldoutError(_SEALED_HOLDOUT_ERROR_MSG)


@contextmanager
def guarded_sqlite_path(
    path: Path | str,
    *,
    create_private: bool = False,
) -> Iterator[None]:
    """Enforce lock-safe pre-open Holdout guard, optional 0600 creation, and active-inode tracking."""
    target = Path(path)
    key: tuple[int, int] | None = None
    with _INODE_LOCK:
        try:
            lstat_info = os.lstat(target)
        except FileNotFoundError:
            lstat_info = None
        if lstat_info is not None and stat.S_ISLNK(lstat_info.st_mode) and create_private:
            raise PermissionError(f"SQLITE_SYMLINK_FORBIDDEN: {target}")

        created_st: os.stat_result | None = None
        if create_private:
            try:
                created_st = _create_private_file(target)
            except FileNotFoundError:
                created_st = None
        if created_st is not None:
            key = (created_st.st_dev, created_st.st_ino)
            _ACTIVE_INODES[key] = _ACTIVE_INODES.get(key, 0) + 1
        else:
            try:
                st = os.stat(target)
            except FileNotFoundError:
                st = None
            if st is not None and stat.S_ISREG(st.st_mode):
                key = (st.st_dev, st.st_ino)
                if _ACTIVE_INODES.get(key, 0) == 0:
                    try:
                        header = _read_header_bytes(target)
                    except FileNotFoundError:
                        header = b""
                    if _is_sealed_holdout_header(header):
                        raise SealedHoldoutError(_SEALED_HOLDOUT_ERROR_MSG)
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


def sqlite_table_exists(db: sqlite3.Connection, name: str) -> bool:
    """Return True if a table with the exact name exists in main sqlite_schema."""
    return (
        db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?",
            (name,),
        ).fetchone()
        is not None
    )


def ensure_domain_schema(
    db: sqlite3.Connection,
    *,
    primary_app_id: int,
    accepted_app_ids: Collection[int] | None = None,
    primary_user_version: int | None = None,
    accepted_user_versions: Collection[int] | None = None,
    ddl: Iterable[str] = (),
    error_cls: type[Exception] = ValueError,
    error_code: str = "SQLITE_IDENTITY",
) -> tuple[int, int]:
    """Fail-closed domain DB identity guard with idempotent per-store DDL bootstrap."""
    actual_app = db.execute("PRAGMA application_id").fetchone()[0]
    actual_ver = db.execute("PRAGMA user_version").fetchone()[0]
    if actual_app == 0:
        if db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone() is not None:
            raise error_cls(error_code)
        for statement in ddl:
            db.execute(statement)
        db.execute(f"PRAGMA application_id={int(primary_app_id)}")
        if primary_user_version is not None:
            db.execute(f"PRAGMA user_version={int(primary_user_version)}")
            actual_ver = int(primary_user_version)
        return int(primary_app_id), actual_ver

    allowed_apps = {int(primary_app_id)}
    if accepted_app_ids is not None:
        allowed_apps.update(int(item) for item in accepted_app_ids)
    if actual_app not in allowed_apps:
        raise error_cls(error_code)
    if accepted_user_versions is not None:
        allowed_vers = {int(v) for v in accepted_user_versions}
        if actual_ver not in allowed_vers:
            raise error_cls(error_code)
    elif primary_user_version is not None and actual_ver != int(primary_user_version):
        raise error_cls(error_code)

    for statement in ddl:
        db.execute(statement)
    return actual_app, actual_ver


def _matches(actual: int, expected: int | Collection[int]) -> bool:
    if isinstance(expected, int):
        return actual == expected
    return actual in expected


def _verify_identity(
    db: sqlite3.Connection,
    *,
    app_id: int | Collection[int] | None,
    user_version: int | Collection[int] | None,
    error_cls: type[Exception],
    error_code: str,
) -> None:
    if app_id is not None:
        actual_app = db.execute("PRAGMA application_id").fetchone()[0]
        if not _matches(actual_app, app_id):
            raise error_cls(error_code)
    if user_version is not None:
        actual_ver = db.execute("PRAGMA user_version").fetchone()[0]
        if not _matches(actual_ver, user_version):
            raise error_cls(error_code)


@contextmanager
def open_readonly_sqlite(
    path: Path | str,
    *,
    app_id: int | Collection[int] | None = None,
    user_version: int | Collection[int] | None = None,
    timeout: float = 3.0,
    row_factory: Any = None,
    busy_timeout_ms: int | None = None,
    begin: bool = False,
    foreign_keys: bool = False,
    temp_store_memory: bool = False,
    require_delete_journal: bool = False,
    error_cls: type[Exception] = ValueError,
    error_code: str = "SQLITE_IDENTITY",
) -> Iterator[sqlite3.Connection]:
    """Open an existing SQLite database in strict read-only mode with guaranteed close."""
    target = Path(path)
    with guarded_sqlite_path(target, create_private=False):
        uri = target.absolute().as_uri() + "?mode=ro"
        db = sqlite3.connect(uri, uri=True, timeout=timeout)
        try:
            if row_factory is not None:
                db.row_factory = row_factory
            if busy_timeout_ms is not None:
                db.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
            if foreign_keys:
                db.execute("PRAGMA foreign_keys=ON")
            if temp_store_memory:
                db.execute("PRAGMA temp_store=MEMORY")
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            if db.execute("PRAGMA query_only").fetchone()[0] != 1:
                raise error_cls(error_code)
            if require_delete_journal and db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                raise error_cls(error_code)
            if begin:
                db.execute("BEGIN")
            _verify_identity(
                db,
                app_id=app_id,
                user_version=user_version,
                error_cls=error_cls,
                error_code=error_code,
            )
            yield db
        finally:
            db.close()


@contextmanager
def open_rw_sqlite(
    path: Path | str,
    *,
    mode: str = "rw",
    app_id: int | Collection[int] | None = None,
    user_version: int | Collection[int] | None = None,
    timeout: float = 3.0,
    row_factory: Any = None,
    busy_timeout_ms: int | None = None,
    synchronous: str | None = "FULL",
    foreign_keys: bool = False,
    temp_store_memory: bool = False,
    require_delete_journal: bool = False,
    isolation_level: str | None = "",
    begin: str | bool | None = None,
    init_ddl: Iterable[str] | None = None,
    error_cls: type[Exception] = ValueError,
    error_code: str = "SQLITE_IDENTITY",
) -> Iterator[sqlite3.Connection]:
    """Open a SQLite database read-write with strict pragmas, optional schema init, and guaranteed close."""
    target = Path(path)
    with guarded_sqlite_path(target, create_private=(mode == "rwc")):
        uri = target.absolute().as_uri() + f"?mode={mode}"
        db = sqlite3.connect(uri, uri=True, timeout=timeout, isolation_level=isolation_level)
        try:
            if row_factory is not None:
                db.row_factory = row_factory
            if busy_timeout_ms is not None:
                db.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
            if foreign_keys:
                db.execute("PRAGMA foreign_keys=ON")
            if temp_store_memory:
                db.execute("PRAGMA temp_store=MEMORY")
            db.execute("PRAGMA trusted_schema=OFF")
            if require_delete_journal and db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                raise error_cls(error_code)
            if synchronous:
                db.execute(f"PRAGMA synchronous={synchronous}")
            if begin:
                stmt = "BEGIN IMMEDIATE" if begin is True else f"BEGIN {begin}".strip()
                db.execute(stmt)
            if init_ddl is not None and isinstance(app_id, int):
                actual_app = db.execute("PRAGMA application_id").fetchone()[0]
                if actual_app == 0:
                    if db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone() is not None:
                        raise error_cls(error_code)
                    for statement in init_ddl:
                        db.execute(statement)
                    db.execute(f"PRAGMA application_id={app_id}")
                    target_ver = user_version if isinstance(user_version, int) else 1
                    db.execute(f"PRAGMA user_version={target_ver}")
            _verify_identity(
                db,
                app_id=app_id,
                user_version=user_version,
                error_cls=error_cls,
                error_code=error_code,
            )
            try:
                yield db
            except BaseException:
                if db.in_transaction:
                    db.rollback()
                raise
            if db.in_transaction:
                db.commit()
        finally:
            db.close()
