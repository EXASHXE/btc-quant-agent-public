"""SQLite persistence and read-only projection for execution/trade_execution.sqlite.

Thin backward-compatible façade delegating to ``quant_api.stores.execution_*``.
Ownership contract (INFRA20_CONTRACTS Section 3):
  - ``PRAGMA journal_mode=DELETE`` strictly preserved.
  - ``ExecutionStore`` (write) is owned exclusively by ``quant-execution-worker``.
  - ``ExecutionReader`` (query-only) is used by ``quant_api`` and AI tools.
"""

from __future__ import annotations

from quant_transport.sqlite_util import open_readonly_sqlite, open_rw_sqlite

from .stores._sqlite import dump_canonical_json as _dump
from .stores.execution_reader import ExecutionReader
from .stores.execution_schema import (
    EXECUTION_APP_ID,
    EXECUTION_DDL,
    EXECUTION_USER_VERSION,
)
from .stores.execution_writer import ExecutionStore

__all__ = [
    "EXECUTION_APP_ID",
    "EXECUTION_DDL",
    "EXECUTION_USER_VERSION",
    "ExecutionReader",
    "ExecutionStore",
    "_dump",
    "open_readonly_sqlite",
    "open_rw_sqlite",
]
