"""Private SQLite files for the local review workflow."""

import os
import sqlite3
import stat
from contextlib import contextmanager
from pathlib import Path

from quant_transport.budget import secure_database
from quant_transport.routes import SourceBlocked, require
from quant_transport.scope import open_directory, secure_dir_stat
from quant_transport.sqlite_util import open_readonly_sqlite, open_rw_sqlite


@contextmanager
def review_db(
    path: Path,
    app_id: int,
    *,
    schema=(),
    accepted_app_ids=None,
    user_version: int | None = None,
    db: sqlite3.Connection | None = None,
):
    """An empty schema opens an existing store read-only.

    When ``db`` is supplied, executes inside the caller's active transaction on the
    same consolidated domain database without opening a nested connection.
    """
    if db is not None:
        for statement in schema:
            db.execute(statement)
        yield db
        return

    path = Path(path).absolute()
    write = bool(schema)
    allowed_ids = {int(app_id)}
    if accepted_app_ids is not None:
        allowed_ids.update(int(item) for item in accepted_app_ids)

    def check_files(parent):
        for suffix in ("", "-journal", "-wal", "-shm"):
            try:
                info = os.stat(path.name + suffix, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                if not suffix:
                    raise
                continue
            require(suffix in ("", "-journal") and stat.S_ISREG(info.st_mode)
                    and info.st_uid == os.getuid() and info.st_nlink == 1
                    and stat.S_IMODE(info.st_mode) == 0o600, "REVIEW_STORE_PERMISSIONS")

    with open_directory(path.parent, outside_git=True) as parent:
        secure_dir_stat(os.fstat(parent))
        if write:
            secure_database(path)
        check_files(parent)
        if write:
            ctx = open_rw_sqlite(
                path,
                mode="rw",
                timeout=3,
                row_factory=sqlite3.Row,
                synchronous="FULL",
                foreign_keys=True,
                temp_store_memory=True,
                require_delete_journal=True,
                begin="IMMEDIATE",
                error_cls=SourceBlocked,
                error_code="REVIEW_STORE_JOURNAL",
            )
        else:
            ctx = open_readonly_sqlite(
                path,
                timeout=3,
                row_factory=sqlite3.Row,
                foreign_keys=True,
                temp_store_memory=True,
                require_delete_journal=True,
                begin=True,
                error_cls=SourceBlocked,
                error_code="REVIEW_STORE_JOURNAL",
            )
        with ctx as conn:
            identity = conn.execute("PRAGMA application_id").fetchone()[0]
            if write and identity == 0 and not conn.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                for statement in schema:
                    conn.execute(statement)
                conn.execute(f"PRAGMA application_id={int(app_id)}")
                if user_version is not None:
                    conn.execute(f"PRAGMA user_version={int(user_version)}")
            else:
                require(identity in allowed_ids, "REVIEW_STORE_IDENTITY")
                if write and accepted_app_ids is not None:
                    for statement in schema:
                        conn.execute(statement)
            yield conn
            check_files(parent)
