"""Terminal-owned short transactions, personal tokens, push receipts, commands, and AI storage.

Thin backward-compatible façade delegating to ``quant_api.stores.terminal*``.
"""

from __future__ import annotations

from quant_transport.sqlite_util import open_readonly_sqlite, open_rw_sqlite

from .stores.terminal import TerminalStore
from .stores.terminal_schema import (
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
    "MAX_EXPIRES_MS",
    "OUTBOX_STATUSES",
    "SCOPES",
    "STATES",
    "_UNSET",
    "TerminalStore",
    "open_readonly_sqlite",
    "open_rw_sqlite",
]
