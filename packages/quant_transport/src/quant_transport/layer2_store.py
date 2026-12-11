"""Private, bounded SQLite state for the offline account reader.

The wire guard stores terminal statuses and clocks. The snapshot table is
written by the account normalizer and never receives HTTP bodies or headers.
"""

import os
import stat
from contextlib import contextmanager
from pathlib import Path

from .budget import PERMANENT, BudgetLedger, secure_database
from .routes import SourceBlocked, require
from .scope import absolute_path, open_directory, secure_dir_stat
from .sqlite_util import open_readonly_sqlite, open_rw_sqlite

APP_ID = 0x51494533
MAX_BYTES = 4 * 1024 * 1024
DDL = (
    """CREATE TABLE wire_guard (
        id INTEGER PRIMARY KEY CHECK(id=1), halt INTEGER,
        boot TEXT, mono_until_ms INTEGER, wall_until_ms INTEGER, wall_at_ms INTEGER
    )""",
    "INSERT INTO wire_guard(id) VALUES (1)",
    """CREATE TABLE account_snapshot (
        id INTEGER PRIMARY KEY CHECK(id=1), approval_sha256 TEXT NOT NULL,
        captured_ms INTEGER NOT NULL, captured_mono_ms INTEGER NOT NULL,
        boot TEXT NOT NULL, payload TEXT NOT NULL, sha256 TEXT NOT NULL
    )""",
)
CAPTURE_STATUS_DDL = """CREATE TABLE capture_status (
    id INTEGER PRIMARY KEY CHECK(id IN (1, 2)), attempt INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('PENDING', 'AVAILABLE', 'FAILED', 'NO_SNAPSHOT')),
    reason TEXT, route TEXT, step INTEGER
)"""
ACCOUNT_CAPTURE = 1
AUXILIARY_CAPTURE = 2


class Layer2Store:
    def __init__(self, path: Path):
        self.path = absolute_path(str(Path(path).absolute()))

    def _check_files(self, parent):
        for suffix in ("", "-journal", "-shm", "-wal"):
            try:
                info = os.stat(self.path.name + suffix, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                if not suffix:
                    raise
                continue
            require(
                suffix in ("", "-journal") and stat.S_ISREG(info.st_mode)
                and info.st_uid == os.getuid() and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) == 0o600,
                "LAYER2_CACHE_PERMISSIONS",
            )

    @contextmanager
    def connection(self, *, write=False):
        with open_directory(self.path.parent, outside_git=True) as parent:
            secure_dir_stat(os.fstat(parent))
            if write:
                secure_database(self.path)
            self._check_files(parent)
            if write:
                ctx = open_rw_sqlite(
                    self.path,
                    mode="rw",
                    timeout=3,
                    synchronous="FULL",
                    temp_store_memory=True,
                    require_delete_journal=True,
                    begin="IMMEDIATE",
                    error_cls=SourceBlocked,
                    error_code="LAYER2_CACHE_JOURNAL",
                )
            else:
                ctx = open_readonly_sqlite(
                    self.path,
                    timeout=3,
                    temp_store_memory=True,
                    require_delete_journal=True,
                    begin=True,
                    error_cls=SourceBlocked,
                    error_code="LAYER2_CACHE_JOURNAL",
                )
            with ctx as db:
                self._check_files(parent)
                page_size = db.execute("PRAGMA page_size").fetchone()[0]
                pages = MAX_BYTES // page_size
                if write:
                    require(db.execute(f"PRAGMA max_page_count={pages}").fetchone() == (pages,),
                            "LAYER2_CACHE_SIZE")
                require(db.execute("PRAGMA page_count").fetchone()[0] <= pages, "LAYER2_CACHE_SIZE")
                app = db.execute("PRAGMA application_id").fetchone()[0]
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if write and app == version == 0:
                    require(db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone() is None,
                            "LAYER2_CACHE_SCHEMA")
                    for statement in DDL:
                        db.execute(statement)
                    db.execute(f"PRAGMA application_id={APP_ID}")
                    app, version = APP_ID, 1
                require(app == APP_ID and version in (1, 2), "LAYER2_CACHE_SCHEMA")
                if write and version == 1:
                    db.execute(CAPTURE_STATUS_DDL)
                    db.execute("PRAGMA user_version=2")
                    # A v1 snapshot has no failed-attempt history. Preserve its
                    # existing approval, integrity and TTL checks during migration.
                    db.execute(
                        "INSERT INTO capture_status SELECT 1,0,'AVAILABLE',NULL,NULL,NULL"
                        " FROM account_snapshot WHERE id=1"
                    )
                yield db
                self._check_files(parent)

    @staticmethod
    def start_capture(db, scope):
        db.execute(
            """INSERT INTO capture_status VALUES (?,1,'PENDING',NULL,NULL,NULL)
               ON CONFLICT(id) DO UPDATE SET attempt=attempt+1, status='PENDING',
                   reason=NULL, route=NULL, step=NULL""",
            (scope,),
        )
        return db.execute("SELECT attempt FROM capture_status WHERE id=?", (scope,)).fetchone()[0]

    @staticmethod
    def finish_capture(db, scope, status, *, reason=None, route=None, step=None, pending_only=False):
        db.execute(
            """UPDATE capture_status SET status=?,reason=?,route=?,step=?
               WHERE id=? AND (NOT ? OR status='PENDING')""",
            (status, reason, route, step, scope, pending_only),
        )

    @staticmethod
    def require_snapshot_available(db):
        if db.execute("PRAGMA user_version").fetchone() == (2,):
            result = db.execute("SELECT status FROM capture_status WHERE id=?", (ACCOUNT_CAPTURE,)).fetchone()
            require(result == ("AVAILABLE",), "LAYER2_SNAPSHOT_UNAVAILABLE")

    @staticmethod
    def require_ready(db, stamp, boot):
        row = db.execute(
            "SELECT halt,boot,mono_until_ms,wall_until_ms,wall_at_ms FROM wire_guard WHERE id=1"
        ).fetchone()
        require(row is not None, "LAYER2_CACHE_SCHEMA")
        halt, observed_boot, mono_until, wall_until, observed = row
        require(halt is None, "STICKY_VENUE_STOP")
        if observed is None:
            require(observed_boot is None and mono_until is None and wall_until is None, "LAYER2_CACHE_SCHEMA")
        else:
            require(type(observed_boot) is str and type(mono_until) is int and mono_until > 0
                    and type(wall_until) is int and type(observed) is int and 0 < observed < wall_until,
                    "LAYER2_CACHE_SCHEMA")
            blocked = (stamp.mono_ms < mono_until if boot == observed_boot else
                       stamp.wall_ms < wall_until or stamp.wall_ms < observed)
            require(not blocked, "VENUE_COOLDOWN")

    @staticmethod
    def require_success(db, status, retry_after, stamp, boot):
        if status in PERMANENT:
            db.execute("UPDATE wire_guard SET halt=? WHERE id=1", (status,))
            raise SourceBlocked("STICKY_VENUE_STOP")
        if status == 429:
            duration = BudgetLedger._cooldown_ms(retry_after, stamp.wall_ms)
            db.execute(
                "UPDATE wire_guard SET boot=?,mono_until_ms=?,wall_until_ms=?,wall_at_ms=? WHERE id=1",
                (boot, stamp.mono_ms + duration, stamp.wall_ms + duration, stamp.wall_ms),
            )
            raise SourceBlocked("VENUE_COOLDOWN")
        require(status == 200, "HTTP_ERROR")
