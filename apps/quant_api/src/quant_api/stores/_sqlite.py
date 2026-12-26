"""Shared SQLite connection, schema initialization, and JSON helpers for quant_api stores."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from quant_core.execution_kernel import canonical_jsonable
from quant_transport.budget import secure_database
from quant_transport.sqlite_util import (
    ensure_domain_schema,
    open_readonly_sqlite,
    open_rw_sqlite,
    reject_sealed_holdout_sqlite,
)


def dump_compact_json(value: Any) -> str:
    """Serialize a plain JSON-compatible object deterministically with NaN rejected."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def dump_canonical_json(value: Any) -> str:
    """Serialize an execution-kernel object via canonical_jsonable with NaN rejected."""
    return dump_compact_json(canonical_jsonable(value))


@contextmanager
def open_domain_rw(
    path: Path,
    *,
    app_id: int,
    user_version: int,
    initial: bool = False,
):
    with open_rw_sqlite(
        path,
        app_id=None if initial else app_id,
        user_version=None if initial else user_version,
        require_delete_journal=True,
        foreign_keys=True,
        begin="IMMEDIATE",
    ) as db:
        yield db


_batch = ContextVar("read_batch", default=None)


@contextmanager
def read_batch():
    """Share identical read handles only within one synchronous projection or pin sample."""
    with ExitStack() as stack:
        token = _batch.set((stack, {}))
        try:
            yield
        finally:
            _batch.reset(token)


@contextmanager
def open_domain_ro(
    path: Path,
    *,
    app_id: int,
    user_version: int,
    row_factory: Any = None,
    timeout: float | None = None,
    begin: bool = False,
    opener: Callable[..., Any] | None = None,
):
    kwargs: dict[str, Any] = {
        "app_id": app_id,
        "user_version": user_version,
        "require_delete_journal": True,
    }
    if row_factory is not None:
        kwargs["row_factory"] = row_factory
    if timeout is not None:
        kwargs["timeout"] = timeout
    if begin:
        kwargs["begin"] = True
    open_fn = open_readonly_sqlite if opener is None else opener
    batch = _batch.get()
    if batch is None:
        with open_fn(path, **kwargs) as db:
            yield db
        return
    stack, handles = batch
    key = (path, app_id, user_version, row_factory, timeout, begin, open_fn)
    if key not in handles:
        handles[key] = stack.enter_context(open_fn(path, **kwargs))
    yield handles[key]


def init_domain_db(
    path: Path,
    *,
    app_id: int,
    user_version: int,
    ddl: Sequence[str],
    post_ddl: Sequence[str] = (),
) -> None:
    """Create parent directory (0700), secure file permissions, and ensure DELETE-journal schema."""
    reject_sealed_holdout_sqlite(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    secure_database(path)
    with open_domain_rw(path, app_id=app_id, user_version=user_version, initial=True) as db:
        ensure_domain_schema(
            db,
            primary_app_id=app_id,
            primary_user_version=user_version,
            ddl=ddl,
        )
        for statement in post_ddl:
            db.execute(statement)


def ensure_sqlite_row_dict(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a sqlite3.Row into a plain dictionary."""
    return dict(row)
