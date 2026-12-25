"""Terminal-owned short-transaction SQLite store."""

from __future__ import annotations

import sys
from contextlib import contextmanager
from pathlib import Path

from quant_transport.sqlite_util import open_readonly_sqlite

from ._sqlite import init_domain_db, open_domain_ro, open_domain_rw
from .terminal_auth_push import _TerminalAuthPushMixin
from .terminal_commands_burnin import _TerminalCommandsBurninMixin
from .terminal_schema import APP_ID, DDL


def _resolve_readonly_opener():
    facade = sys.modules.get("quant_api.terminal_store")
    opener = getattr(facade, "open_readonly_sqlite", None) if facade is not None else None
    return opener if callable(opener) else open_readonly_sqlite


class TerminalStore(_TerminalAuthPushMixin, _TerminalCommandsBurninMixin):
    def __init__(self, path: Path) -> None:
        self.path = path
        # Ensure additive table exists on pre-existing INFRA-1 terminal_app.sqlite files.
        init_domain_db(path, app_id=APP_ID, user_version=1, ddl=DDL, post_ddl=(DDL[-1],))

    @contextmanager
    def write(self, *, initial: bool = False):
        with open_domain_rw(self.path, app_id=APP_ID, user_version=1, initial=initial) as db:
            yield db

    @contextmanager
    def read(self):
        with open_domain_ro(
            self.path,
            app_id=APP_ID,
            user_version=1,
            opener=_resolve_readonly_opener(),
        ) as db:
            yield db
