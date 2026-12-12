"""Bounded read-only source connections with identity and journal checks."""

import sqlite3
from contextlib import contextmanager

from quant_transport.sqlite_util import open_readonly_sqlite

from ..config import DOMAINS

READ_ERRORS = (
    sqlite3.Error,
    OSError,
    ValueError,
    KeyError,
    TypeError,
    ArithmeticError,
    RecursionError,
)


@contextmanager
def source(config, name):
    _, app_id, version = DOMAINS[name]
    with open_readonly_sqlite(
        config.domain(name),
        app_id=app_id,
        user_version=version,
        require_delete_journal=True,
        row_factory=sqlite3.Row,
        timeout=1,
        begin=True,
    ) as db:
        yield db
