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
def review_db(path: Path, app_id: int, *, schema=()):
    """An empty schema opens an existing store read-only."""
    path = Path(path).absolute()
    write = bool(schema)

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
        with ctx as db:
            identity = db.execute("PRAGMA application_id").fetchone()[0]
            if write and identity == 0 and not db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                for statement in schema:
                    db.execute(statement)
                db.execute(f"PRAGMA application_id={app_id}")
            else:
                require(identity == app_id, "REVIEW_STORE_IDENTITY")
            yield db
            check_files(parent)
