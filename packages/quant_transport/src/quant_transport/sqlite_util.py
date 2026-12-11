"""Shared fail-closed SQLite connection helpers for QUANT stores (stdlib-only)."""

from __future__ import annotations

import sqlite3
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
    uri = Path(path).absolute().as_uri() + "?mode=ro"
    db = sqlite3.connect(uri, uri=True, timeout=timeout)
    if row_factory is not None:
        db.row_factory = row_factory
    try:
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
    uri = Path(path).absolute().as_uri() + f"?mode={mode}"
    db = sqlite3.connect(uri, uri=True, timeout=timeout, isolation_level=isolation_level)
    if row_factory is not None:
        db.row_factory = row_factory
    try:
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
