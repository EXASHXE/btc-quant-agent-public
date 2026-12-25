"""SQLite store package for trade_execution.sqlite and terminal_app.sqlite."""

from __future__ import annotations

from ._sqlite import dump_canonical_json, dump_compact_json, init_domain_db
from .execution_reader import ExecutionReader
from .execution_schema import (
    EXECUTION_APP_ID,
    EXECUTION_DDL,
    EXECUTION_USER_VERSION,
    row_to_command_execution,
    row_to_worker_state,
)
from .execution_writer import ExecutionStore
from .terminal import TerminalStore
from .terminal_schema import (
    _UNSET,
    APP_ID,
    BURNIN_LIVE_SLOTS_TABLE,
    BURNIN_NOTIFICATION_OUTBOX_TABLE,
    BURNIN_TELEMETRY_TABLE,
    DDL,
    MAX_EXPIRES_MS,
    OUTBOX_STATUSES,
    SCOPES,
    STATES,
)

__all__ = [
    "APP_ID",
    "BURNIN_LIVE_SLOTS_TABLE",
    "BURNIN_NOTIFICATION_OUTBOX_TABLE",
    "BURNIN_TELEMETRY_TABLE",
    "DDL",
    "EXECUTION_APP_ID",
    "EXECUTION_DDL",
    "EXECUTION_USER_VERSION",
    "MAX_EXPIRES_MS",
    "OUTBOX_STATUSES",
    "SCOPES",
    "STATES",
    "_UNSET",
    "ExecutionReader",
    "ExecutionStore",
    "TerminalStore",
    "dump_canonical_json",
    "dump_compact_json",
    "init_domain_db",
    "row_to_command_execution",
    "row_to_worker_state",
]
