"""Bounded read-only source connections with identity and journal checks."""

import sqlite3
from contextlib import contextmanager

from quant_transport.sqlite_util import open_readonly_sqlite

from ..config import DOMAINS
from ..stores._sqlite import open_domain_ro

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
    with open_domain_ro(
        config.domain(name),
        app_id=app_id,
        user_version=version,
        opener=open_readonly_sqlite,
        row_factory=sqlite3.Row,
        timeout=1,
        begin=True,
    ) as db:
        yield db
