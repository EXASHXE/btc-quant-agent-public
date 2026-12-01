"""Private SQLite files for the local review workflow."""

from contextlib import closing, contextmanager
import os
from pathlib import Path
import sqlite3
import stat

from quant_transport.budget import secure_database
from quant_transport.routes import require
from quant_transport.scope import open_directory, secure_dir_stat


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
        uri = path.as_uri() + ("?mode=rw" if write else "?mode=ro")
        with closing(sqlite3.connect(uri, uri=True, timeout=3)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA temp_store=MEMORY")
            if not write:
                db.execute("PRAGMA query_only=ON")
            require(db.execute("PRAGMA journal_mode").fetchone()[0] == "delete", "REVIEW_STORE_JOURNAL")
            if write:
                db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            identity = db.execute("PRAGMA application_id").fetchone()[0]
            if write and identity == 0 and not db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                for statement in schema:
                    db.execute(statement)
                db.execute(f"PRAGMA application_id={app_id}")
            else:
                require(identity == app_id, "REVIEW_STORE_IDENTITY")
            yield db
            check_files(parent)
