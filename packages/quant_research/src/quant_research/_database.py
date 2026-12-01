"""Research-only SQLite connections with file identification and transactions."""

import sqlite3
from contextlib import contextmanager

from ._common import ResearchError, local_path

SCHEMA_VERSION = 1


@contextmanager
def connection(
    path, application_id, *, schema=None, version=SCHEMA_VERSION, migrate=None, legacy=False
):
    path = local_path(path)
    mode = "rwc" if schema is not None else "ro"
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
            and not conn.execute(
                "SELECT 1 FROM sqlite_master LIMIT 1",
            ).fetchone()
        ):
            for statement in schema:
                conn.execute(statement)
            conn.execute(f"PRAGMA application_id={application_id}")
            conn.execute(f"PRAGMA user_version={version}")
        elif found == application_id and found_version == 1 and migrate is not None:
            migrate(conn)
            conn.execute(f"PRAGMA user_version={version}")
        elif found == application_id and found_version == 1 and legacy:
            pass
        elif (found, found_version) != (application_id, version):
            raise ResearchError("File is not a supported QUANT research SQLite database")
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()
