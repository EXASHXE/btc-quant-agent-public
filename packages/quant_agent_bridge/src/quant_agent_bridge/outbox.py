"""Durable append-only delivery outcomes with one send attempt per delivery key."""

import os
import re
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from quant_core.model import digest
from quant_transport.budget import secure_database
from quant_transport.sqlite_util import (
    DELIVERY_DOMAIN_APP_ID,
    DELIVERY_DOMAIN_DB,
    DELIVERY_DOMAIN_USER_VERSION,
    ensure_domain_schema,
    open_readonly_sqlite,
    open_rw_sqlite,
    sqlite_table_exists,
)

from ._primitives import (
    CONTRACT_ID,
    BridgeError,
)

APP_ID = DELIVERY_DOMAIN_APP_ID
CARD_UPDATES_APP_ID = 0x51425550
SUMMARY_DELIVERY_APP_ID = 0x5142534D
OUTBOX_NAME = DELIVERY_DOMAIN_DB
READY_NAME = "bridge_outbox_ready.sqlite"
CARD_UPDATES_NAME = "bridge_card_updates.sqlite"
SUMMARY_DELIVERY_NAME = "bridge_summary_deliveries.sqlite"
CARD_UPDATE_TERMINAL_STATUSES = frozenset({"INVALID", "EXPIRED", "SUPERSEDED"})
CARD_UPDATE_LIFECYCLE_STATUSES = frozenset(
    {"WATCH", "EXECUTABLE", "NO_SETUP", "INVALID", "EXPIRED", "SUPERSEDED"}
)
_SHA256 = re.compile(r"[0-9a-f]{64}")
_ENTITY_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
SCHEMA = """
CREATE TABLE IF NOT EXISTS delivery_events (
    seq INTEGER PRIMARY KEY,
    card_id TEXT NOT NULL,
    receive_id TEXT NOT NULL,
    card_digest TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('ATTEMPTED','PROVIDER_ACK','FAILED','UNKNOWN_DELIVERY')),
    time_ms INTEGER NOT NULL,
    message_id TEXT,
    UNIQUE(card_id, receive_id, card_digest, state),
    CHECK ((state = 'PROVIDER_ACK') = (message_id IS NOT NULL))
)
"""
READY_SCHEMA = """CREATE TABLE IF NOT EXISTS delivery_ready (
    card_id TEXT NOT NULL,
    receive_id TEXT NOT NULL,
    card_digest TEXT NOT NULL,
    PRIMARY KEY(card_id, receive_id, card_digest)
) WITHOUT ROWID"""
OUTBOX_TRIGGERS = (
    (
        "CREATE TRIGGER IF NOT EXISTS no_update BEFORE UPDATE ON delivery_events "
        "BEGIN SELECT RAISE(ABORT,'OUTBOX_APPEND_ONLY'); END"
    ),
    (
        "CREATE TRIGGER IF NOT EXISTS no_delete BEFORE DELETE ON delivery_events "
        "BEGIN SELECT RAISE(ABORT,'OUTBOX_APPEND_ONLY'); END"
    ),
)
OUTBOX_CORE_DDL = (SCHEMA, READY_SCHEMA, *OUTBOX_TRIGGERS)
MESSAGE_ID = re.compile(r"[A-Za-z0-9_.:-]{1,200}")
KEY_WHERE = "card_id=? AND receive_id=? AND card_digest=?"


def ensure_delivery_domain_core(
    db: sqlite3.Connection,
    *,
    extra_ddl: tuple[str, ...] = (),
    error_cls: type[Exception] = BridgeError,
    error_code: str = "OUTBOX_WRONG_SCHEMA",
) -> None:
    """Verify/bootstrap the unified delivery domain DB (bridge_outbox.sqlite) fail-closed."""
    ensure_domain_schema(
        db,
        primary_app_id=APP_ID,
        accepted_app_ids=(APP_ID,),
        primary_user_version=DELIVERY_DOMAIN_USER_VERSION,
        accepted_user_versions=(DELIVERY_DOMAIN_USER_VERSION,),
        ddl=(*OUTBOX_CORE_DDL, *extra_ddl),
        error_cls=error_cls,
        error_code=error_code,
    )


class DeliveryKey(NamedTuple):
    card_id: str
    receive_id: str
    card_digest: str

    def provider_uuid(self):
        return "qv080-" + digest([CONTRACT_ID, "FEISHU", *self])[:36]


class Outbox:
    def __init__(self, state):
        self.path = Path(state).absolute() / OUTBOX_NAME
        self.ready_path = self.path.with_name(READY_NAME)
        secure_database(self.path)
        with self._connection(write=True) as db:
            ensure_delivery_domain_core(db)
            self._migrate_legacy_ready(db)

    @contextmanager
    def _connection(self, *, write=False):
        if write:
            with open_rw_sqlite(self.path, begin=True) as db:
                yield db
        else:
            with open_readonly_sqlite(self.path) as db:
                yield db

    @staticmethod
    def _last(db, key):
        return db.execute(f"SELECT state,message_id FROM delivery_events WHERE {KEY_WHERE} "
                          "ORDER BY seq DESC LIMIT 1", key).fetchone()

    @staticmethod
    def _result(key, row):
        if row is None:
            return None
        state, message_id = row
        if state == "PROVIDER_ACK":
            return {"status": "ALREADY_SENT", "card_id": key.card_id, "message_id": message_id}
        if state in ("ATTEMPTED", "UNKNOWN_DELIVERY"):
            return {"status": "UNKNOWN_DELIVERY", "card_id": key.card_id,
                    "delivery_status": "NOT_SENT", "confirmation_status": "AMBIGUOUS"}
        return {"status": state, "card_id": key.card_id}

    @staticmethod
    def _append(db, key, state, message_id=None):
        db.execute("INSERT INTO delivery_events(card_id,receive_id,card_digest,state,time_ms,message_id) "
                   "VALUES (?,?,?,?,?,?)", (*key, state, time.time_ns() // 1_000_000, message_id))

    def prior_result(self, key):
        with self._connection() as db:
            return self._result(key, self._last(db, key))

    def _migrate_legacy_ready(self, db):
        """Copy rows from any pre-consolidation bridge_outbox_ready.sqlite into main.delivery_ready."""
        if not os.path.lexists(self.ready_path):
            return
        try:
            with open_readonly_sqlite(self.ready_path, timeout=0.25) as legacy:
                exists = legacy.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='delivery_ready'",
                ).fetchone()
                if exists is None:
                    return
                rows = legacy.execute(
                    "SELECT card_id, receive_id, card_digest FROM delivery_ready",
                ).fetchall()
        except (OSError, sqlite3.Error):
            return
        if rows:
            db.executemany(
                "INSERT OR IGNORE INTO delivery_ready(card_id, receive_id, card_digest) VALUES (?,?,?)",
                rows,
            )

    def mark_ready(self, key):
        with self._connection(write=True) as db:
            prior = self._result(key, self._last(db, key))
            if prior is None:
                db.execute("INSERT OR IGNORE INTO delivery_ready VALUES (?,?,?)", key)
            return prior

    def delivery_state(self, key):
        with self._connection() as db:
            db.execute("BEGIN")
            last = self._last(db, key)
            if last is not None:
                return {"PROVIDER_ACK": "SENT", "FAILED": "NOT_SENT", "ATTEMPTED": "AMBIGUOUS",
                        "UNKNOWN_DELIVERY": "AMBIGUOUS"}[last[0]]
            if db.execute(
                f"SELECT 1 FROM delivery_ready WHERE {KEY_WHERE}", key,
            ).fetchone():
                return "READY"
            return "NOT_SENT"

    def claim(self, key):
        with self._connection(write=True) as db:
            prior = self._result(key, self._last(db, key))
            if prior is None:
                self._append(db, key, "ATTEMPTED")
                db.execute(f"DELETE FROM delivery_ready WHERE {KEY_WHERE}", key)
            return prior

    def finish(self, key, state, message_id=None):
        if (state not in ("PROVIDER_ACK", "FAILED", "UNKNOWN_DELIVERY")
                or (state == "PROVIDER_ACK" and (type(message_id) is not str or not MESSAGE_ID.fullmatch(message_id)))
                or (state != "PROVIDER_ACK" and message_id is not None)):
            raise BridgeError("OUTBOX_ACK_INVALID")
        with self._connection(write=True) as db:
            prior = self._last(db, key)
            if prior is not None and prior[0] == "PROVIDER_ACK":
                return self._result(key, prior)
            if prior != ("ATTEMPTED", None):
                raise BridgeError("OUTBOX_ATTEMPT_NOT_OPEN")
            self._append(db, key, state, message_id)
        if state == "PROVIDER_ACK":
            return {"status": "SENT", "card_id": key.card_id, "message_id": message_id}
        return self._result(key, (state, message_id))

    def acknowledge_reconciled(self, key, message_id):
        """Record an independently verified provider acknowledgement for this exact delivery key."""
        if type(message_id) is not str or MESSAGE_ID.fullmatch(message_id) is None:
            raise BridgeError("OUTBOX_ACK_INVALID")
        with self._connection(write=True) as db:
            prior = self._last(db, key)
            if prior == ("PROVIDER_ACK", message_id):
                return self._result(key, prior)
            if prior not in (("ATTEMPTED", None), ("UNKNOWN_DELIVERY", None)):
                raise BridgeError("OUTBOX_DELIVERY_NOT_AMBIGUOUS")
            self._append(db, key, "PROVIDER_ACK", message_id)
            return {"status": "SENT", "card_id": key.card_id, "message_id": message_id}

    def card_updates(self) -> "CardUpdateOutbox":
        """Return the isolated append-only card-update outbox in the same state directory."""
        return CardUpdateOutbox(self.path.parent)

    def summary_deliveries(self) -> "SummaryDeliveryOutbox":
        """Return the isolated append-only 4H market-summary ledger in the same state directory."""
        return SummaryDeliveryOutbox(self.path.parent)


CARD_UPDATES_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS card_message_anchors (
        original_message_id TEXT PRIMARY KEY,
        receive_id TEXT NOT NULL,
        episode_id TEXT NOT NULL,
        created_ms INTEGER NOT NULL
    ) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS card_update_events (
        seq INTEGER PRIMARY KEY,
        original_message_id TEXT NOT NULL REFERENCES card_message_anchors(original_message_id),
        receive_id TEXT NOT NULL,
        episode_id TEXT NOT NULL,
        candidate_id TEXT NOT NULL,
        source_publication_sha256 TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK(revision >= 1),
        lifecycle_status TEXT NOT NULL CHECK(lifecycle_status IN ('WATCH','EXECUTABLE','NO_SETUP','INVALID','EXPIRED','SUPERSEDED')),
        is_terminal INTEGER NOT NULL CHECK(is_terminal IN (0, 1)),
        payload_digest TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('ATTEMPTED','PROVIDER_ACK','FAILED','UNKNOWN_UPDATE')),
        time_ms INTEGER NOT NULL,
        UNIQUE(original_message_id, revision, state)
    )""",
    "CREATE INDEX IF NOT EXISTS card_update_msg_rev ON card_update_events(original_message_id, revision, seq)",
)
CARD_UPDATES_TRIGGERS = tuple(
    f"CREATE TRIGGER IF NOT EXISTS no_{op.lower()}_{table} BEFORE {op} ON {table} "
    "BEGIN SELECT RAISE(ABORT,'OUTBOX_APPEND_ONLY'); END"
    for table in ("card_message_anchors", "card_update_events")
    for op in ("UPDATE", "DELETE")
)


@dataclass(frozen=True, slots=True)
class CardUpdateKey:
    """Identity binding one card revision update to an original Feishu message."""

    original_message_id: str
    receive_id: str
    episode_id: str
    candidate_id: str
    source_publication_sha256: str
    revision: int
    lifecycle_status: str
    payload_digest: str

    def __post_init__(self):
        if (
            type(self.original_message_id) is not str
            or MESSAGE_ID.fullmatch(self.original_message_id) is None
            or type(self.receive_id) is not str
            or MESSAGE_ID.fullmatch(self.receive_id) is None
            or type(self.episode_id) is not str
            or _ENTITY_ID.fullmatch(self.episode_id) is None
            or type(self.candidate_id) is not str
            or _ENTITY_ID.fullmatch(self.candidate_id) is None
            or type(self.source_publication_sha256) is not str
            or _SHA256.fullmatch(self.source_publication_sha256) is None
            or type(self.revision) is not int
            or self.revision < 1
            or type(self.lifecycle_status) is not str
            or self.lifecycle_status not in CARD_UPDATE_LIFECYCLE_STATUSES
            or type(self.payload_digest) is not str
            or _SHA256.fullmatch(self.payload_digest) is None
        ):
            raise BridgeError("CARD_UPDATE_IDENTITY_INVALID")

    @property
    def is_terminal(self) -> bool:
        return self.lifecycle_status in CARD_UPDATE_TERMINAL_STATUSES

    def update_uuid(self) -> str:
        return "qv13u-" + digest(
            [
                CONTRACT_ID,
                "FEISHU_CARD_UPDATE_V1",
                self.original_message_id,
                self.receive_id,
                self.episode_id,
                self.candidate_id,
                self.source_publication_sha256,
                self.revision,
                self.lifecycle_status,
                self.payload_digest,
            ]
        )[:36]


class CardUpdateOutbox:
    """Isolated append-only revision ledger for original-message card updates.

    Enforces:
    - immutable (original_message_id -> receive_id, episode_id) anchor binding,
    - strictly monotonic revision numbers per original message,
    - fail-closed rejection of stale revisions, revision payload conflicts, and
      terminal resurrection (INVALID / EXPIRED / SUPERSEDED -> active),
    - explicit PROVIDER_ACK / FAILED / UNKNOWN_UPDATE (ambiguous) preservation
      with zero uncontrolled automatic resends.
    """

    def __init__(self, state, *, read_only: bool = False):
        state_dir = Path(state).absolute()
        self.path = state_dir / OUTBOX_NAME
        self._legacy_path = state_dir / CARD_UPDATES_NAME
        self.read_only = bool(read_only)
        if self.read_only:
            return
        secure_database(self.path)
        with self._connection(write=True) as db:
            ensure_delivery_domain_core(db, extra_ddl=CARD_UPDATES_SCHEMA + CARD_UPDATES_TRIGGERS)

    @contextmanager
    def _connection(self, *, write=False):
        if write:
            if self.read_only:
                raise BridgeError("OUTBOX_READ_ONLY")
            with open_rw_sqlite(self.path, row_factory=sqlite3.Row, foreign_keys=True, begin=True) as db:
                yield db
        else:
            # Prefer unified bridge_outbox.sqlite; allow transitional read-only fallback to legacy file.
            if self.path.is_file():
                with open_readonly_sqlite(
                    self.path,
                    timeout=0.25,
                    row_factory=sqlite3.Row,
                    foreign_keys=True,
                    app_id=APP_ID,
                    user_version=DELIVERY_DOMAIN_USER_VERSION,
                    error_cls=BridgeError,
                    error_code="OUTBOX_WRONG_SCHEMA",
                ) as db:
                    if sqlite_table_exists(db, "card_message_anchors") or not self._legacy_path.is_file():
                        yield db
                        return
            with open_readonly_sqlite(
                self._legacy_path,
                timeout=0.25,
                row_factory=sqlite3.Row,
                foreign_keys=True,
                app_id=CARD_UPDATES_APP_ID,
                user_version=1,
                error_cls=BridgeError,
                error_code="OUTBOX_WRONG_SCHEMA",
            ) as db:
                yield db

    def _has_any_file(self) -> bool:
        return self.path.is_file() or self._legacy_path.is_file()

    @staticmethod
    def _exact_rows(db, key: CardUpdateKey):
        return db.execute(
            "SELECT * FROM card_update_events WHERE original_message_id=? AND revision=? ORDER BY seq DESC",
            (key.original_message_id, key.revision),
        ).fetchall()

    @staticmethod
    def _matches_key(row, key: CardUpdateKey) -> bool:
        return (
            row["receive_id"] == key.receive_id
            and row["episode_id"] == key.episode_id
            and row["candidate_id"] == key.candidate_id
            and row["source_publication_sha256"] == key.source_publication_sha256
            and row["lifecycle_status"] == key.lifecycle_status
            and row["payload_digest"] == key.payload_digest
        )

    @staticmethod
    def _format_result(key: CardUpdateKey, state: str, *, fresh_ack: bool = False) -> dict:
        base = {
            "original_message_id": key.original_message_id,
            "episode_id": key.episode_id,
            "candidate_id": key.candidate_id,
            "source_publication_sha256": key.source_publication_sha256,
            "revision": key.revision,
            "lifecycle_status": key.lifecycle_status,
        }
        if state == "PROVIDER_ACK":
            return base | {
                "status": "UPDATED" if fresh_ack else "ALREADY_UPDATED",
                "update_status": "UPDATED",
                "confirmation_status": "PROVIDER_ACK",
            }
        if state in ("ATTEMPTED", "UNKNOWN_UPDATE"):
            return base | {
                "status": "UNKNOWN_UPDATE",
                "update_status": "NOT_CONFIRMED",
                "confirmation_status": "AMBIGUOUS",
            }
        return base | {
            "status": "FAILED",
            "update_status": "FAILED",
            "confirmation_status": "REJECTED",
        }

    def prior_result(self, key: CardUpdateKey) -> dict | None:
        if type(key) is not CardUpdateKey:
            raise BridgeError("CARD_UPDATE_IDENTITY_INVALID")
        if self.read_only and not self._has_any_file():
            return None
        with self._connection() as db:
            if not sqlite_table_exists(db, "card_update_events"):
                return None
            rows = self._exact_rows(db, key)
            if not rows:
                return None
            latest = rows[0]
            if not self._matches_key(latest, key):
                raise BridgeError("CARD_UPDATE_REVISION_CONFLICT")
            return self._format_result(key, latest["state"])

    def update_state(self, key: CardUpdateKey) -> str:
        if type(key) is not CardUpdateKey:
            raise BridgeError("CARD_UPDATE_IDENTITY_INVALID")
        if self.read_only and not self._has_any_file():
            return "NOT_UPDATED"
        with self._connection() as db:
            if not sqlite_table_exists(db, "card_update_events"):
                return "NOT_UPDATED"
            rows = self._exact_rows(db, key)
            if not rows:
                return "NOT_UPDATED"
            latest = rows[0]
            if not self._matches_key(latest, key):
                raise BridgeError("CARD_UPDATE_REVISION_CONFLICT")
            return {
                "PROVIDER_ACK": "UPDATED",
                "FAILED": "FAILED",
                "ATTEMPTED": "AMBIGUOUS",
                "UNKNOWN_UPDATE": "AMBIGUOUS",
            }[latest["state"]]

    @classmethod
    def existing(cls, state, *, read_only: bool = True):
        """Open an outbox read-only by default when callback state already exists."""
        base = Path(state)
        if (base / OUTBOX_NAME).exists() or (base / CARD_UPDATES_NAME).exists():
            return cls(state, read_only=read_only)
        return None

    def callback_status(self, message_id):
        """A definite failed update leaves the last acknowledged revision current."""
        status = self.current_status(message_id)
        if status is not None and status["state"] == "FAILED":
            return self.current_status(message_id, acknowledged_only=True)
        return status

    def current_status(self, original_message_id: str, *, acknowledged_only=False) -> dict | None:
        if type(original_message_id) is not str or MESSAGE_ID.fullmatch(original_message_id) is None:
            raise BridgeError("CARD_UPDATE_IDENTITY_INVALID")
        if self.read_only and not self._has_any_file():
            return None
        with self._connection() as db:
            if not sqlite_table_exists(db, "card_message_anchors"):
                return None
            anchor = db.execute(
                "SELECT * FROM card_message_anchors WHERE original_message_id=?",
                (original_message_id,),
            ).fetchone()
            if anchor is None:
                return None
            latest = db.execute(
                """SELECT * FROM card_update_events WHERE original_message_id=?
                   AND (?=0 OR state='PROVIDER_ACK') ORDER BY revision DESC, seq DESC LIMIT 1""",
                (original_message_id, acknowledged_only),
            ).fetchone()
            return {
                "original_message_id": anchor["original_message_id"],
                "receive_id": anchor["receive_id"],
                "episode_id": anchor["episode_id"],
                "created_ms": anchor["created_ms"],
                "current_revision": latest["revision"] if latest else 0,
                "candidate_id": latest["candidate_id"] if latest else None,
                "source_publication_sha256": latest["source_publication_sha256"] if latest else None,
                "lifecycle_status": latest["lifecycle_status"] if latest else None,
                "is_terminal": bool(latest["is_terminal"]) if latest else False,
                "state": latest["state"] if latest else None,
            }

    def anchor_created_ms(self, original_message_id: str) -> int | None:
        """Read-only accessor for an anchored Feishu message's creation timestamp (ms)."""
        if type(original_message_id) is not str or MESSAGE_ID.fullmatch(original_message_id) is None:
            raise BridgeError("CARD_UPDATE_IDENTITY_INVALID")
        if self.read_only and not self._has_any_file():
            return None
        with self._connection() as db:
            if not sqlite_table_exists(db, "card_message_anchors"):
                return None
            row = db.execute(
                "SELECT created_ms FROM card_message_anchors WHERE original_message_id=?",
                (original_message_id,),
            ).fetchone()
            if row is None:
                return None
            val = row["created_ms"]
            return val if type(val) is int and val > 0 else None

    @staticmethod
    def read_anchor_created_ms(state, original_message_id: str) -> int | None:
        """Strictly read-only lookup of anchor creation timestamp without creating or modifying DBs."""
        if type(original_message_id) is not str or MESSAGE_ID.fullmatch(original_message_id) is None:
            return None
        base = Path(state).absolute()
        for db_path, expected_app in (
            (base / OUTBOX_NAME, APP_ID),
            (base / CARD_UPDATES_NAME, CARD_UPDATES_APP_ID),
        ):
            if not db_path.is_file():
                continue
            try:
                with open_readonly_sqlite(db_path, row_factory=sqlite3.Row,
                                          app_id=expected_app, user_version=1) as db:
                    if not sqlite_table_exists(db, "card_message_anchors"):
                        continue
                    row = db.execute(
                        "SELECT created_ms FROM card_message_anchors WHERE original_message_id=?",
                        (original_message_id,),
                    ).fetchone()
                    if row is not None:
                        val = row["created_ms"]
                        return val if type(val) is int and val > 0 else None
            except (OSError, ValueError, sqlite3.Error):
                continue
        return None

    def episode_latest_status(self, *, receive_id: str, episode_id: str) -> dict | None:
        """Return latest anchored message status for (receive_id, episode_id), or None."""
        if (
            type(receive_id) is not str
            or MESSAGE_ID.fullmatch(receive_id) is None
            or type(episode_id) is not str
            or _ENTITY_ID.fullmatch(episode_id) is None
        ):
            raise BridgeError("CARD_UPDATE_IDENTITY_INVALID")
        if self.read_only and not self._has_any_file():
            return None
        with self._connection() as db:
            if not sqlite_table_exists(db, "card_update_events"):
                return None
            row = db.execute(
                "SELECT * FROM card_update_events WHERE receive_id=? AND episode_id=? "
                "ORDER BY revision DESC, seq DESC LIMIT 1",
                (receive_id, episode_id),
            ).fetchone()
            if row is None:
                return None
            return {
                "original_message_id": row["original_message_id"],
                "receive_id": row["receive_id"],
                "episode_id": row["episode_id"],
                "current_revision": row["revision"],
                "candidate_id": row["candidate_id"],
                "source_publication_sha256": row["source_publication_sha256"],
                "lifecycle_status": row["lifecycle_status"],
                "is_terminal": bool(row["is_terminal"]),
                "state": row["state"],
            }

    def record_initial_delivery(self, key: CardUpdateKey, *, state: str = "PROVIDER_ACK") -> dict:
        """Idempotently record the original Feishu message anchor and initial revision=1 state."""
        if type(key) is not CardUpdateKey or key.revision != 1:
            raise BridgeError("CARD_UPDATE_IDENTITY_INVALID")
        if state not in ("PROVIDER_ACK", "FAILED", "UNKNOWN_UPDATE"):
            raise BridgeError("OUTBOX_ACK_INVALID")
        now_ms = time.time_ns() // 1_000_000
        with self._connection(write=True) as db:
            anchor = db.execute(
                "SELECT receive_id, episode_id FROM card_message_anchors WHERE original_message_id=?",
                (key.original_message_id,),
            ).fetchone()
            if anchor is not None and (anchor["receive_id"], anchor["episode_id"]) != (key.receive_id, key.episode_id):
                raise BridgeError("CARD_UPDATE_IDENTITY_MISMATCH")
            same_rev = self._exact_rows(db, key)
            if same_rev:
                latest_same = same_rev[0]
                if not self._matches_key(latest_same, key):
                    raise BridgeError("CARD_UPDATE_REVISION_CONFLICT")
                return self._format_result(key, latest_same["state"])
            if anchor is None:
                db.execute(
                    "INSERT INTO card_message_anchors(original_message_id, receive_id, episode_id, created_ms) "
                    "VALUES (?,?,?,?)",
                    (key.original_message_id, key.receive_id, key.episode_id, now_ms),
                )
            db.execute(
                "INSERT INTO card_update_events("
                "original_message_id, receive_id, episode_id, candidate_id, source_publication_sha256, "
                "revision, lifecycle_status, is_terminal, payload_digest, state, time_ms"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    key.original_message_id,
                    key.receive_id,
                    key.episode_id,
                    key.candidate_id,
                    key.source_publication_sha256,
                    key.revision,
                    key.lifecycle_status,
                    int(key.is_terminal),
                    key.payload_digest,
                    state,
                    now_ms,
                ),
            )
        return self._format_result(key, state, fresh_ack=(state == "PROVIDER_ACK"))

    def claim(self, key: CardUpdateKey, *, expected_previous=None) -> dict | None:
        if type(key) is not CardUpdateKey:
            raise BridgeError("CARD_UPDATE_IDENTITY_INVALID")
        now_ms = time.time_ns() // 1_000_000
        with self._connection(write=True) as db:
            anchor = db.execute(
                "SELECT receive_id, episode_id FROM card_message_anchors WHERE original_message_id=?",
                (key.original_message_id,),
            ).fetchone()
            if anchor is not None and (anchor["receive_id"], anchor["episode_id"]) != (key.receive_id, key.episode_id):
                raise BridgeError("CARD_UPDATE_IDENTITY_MISMATCH")

            # Exact revision idempotency / conflict check
            same_rev = self._exact_rows(db, key)
            if same_rev:
                latest_same = same_rev[0]
                if not self._matches_key(latest_same, key):
                    raise BridgeError("CARD_UPDATE_REVISION_CONFLICT")
                return self._format_result(key, latest_same["state"])

            if expected_previous is not None:
                prior = db.execute(
                    """SELECT * FROM card_update_events WHERE receive_id=? AND episode_id=?
                       ORDER BY revision DESC, seq DESC LIMIT 1""", (key.receive_id, key.episode_id),
                ).fetchone()
                if (prior is None or prior["original_message_id"] != key.original_message_id
                        or prior["candidate_id"] != key.candidate_id or prior["state"] != "PROVIDER_ACK"
                        or prior["source_publication_sha256"] != key.source_publication_sha256
                        or prior["is_terminal"] or prior["revision"] != expected_previous
                        or key.revision != expected_previous + 1):
                    raise BridgeError("CARD_UPDATE_STALE_REVISION")

            # Terminal resurrection & monotonic revision check across prior revisions
            terminal_row = db.execute(
                "SELECT revision, state FROM card_update_events "
                "WHERE original_message_id=? AND is_terminal=1 ORDER BY revision DESC, seq DESC LIMIT 1",
                (key.original_message_id,),
            ).fetchone()
            if terminal_row is not None:
                if not key.is_terminal:
                    raise BridgeError("CARD_UPDATE_TERMINAL_RESURRECTION")
                if terminal_row["state"] == "PROVIDER_ACK":
                    raise BridgeError("CARD_UPDATE_ALREADY_TERMINAL")

            latest = db.execute(
                "SELECT revision, state FROM card_update_events "
                "WHERE original_message_id=? ORDER BY revision DESC, seq DESC LIMIT 1",
                (key.original_message_id,),
            ).fetchone()
            if latest is not None:
                if key.revision <= latest["revision"]:
                    raise BridgeError("CARD_UPDATE_STALE_REVISION")
                if latest["state"] in ("ATTEMPTED", "UNKNOWN_UPDATE"):
                    raise BridgeError("CARD_UPDATE_PRIOR_AMBIGUOUS")

            if anchor is None:
                db.execute(
                    "INSERT INTO card_message_anchors(original_message_id, receive_id, episode_id, created_ms) "
                    "VALUES (?,?,?,?)",
                    (key.original_message_id, key.receive_id, key.episode_id, now_ms),
                )
            db.execute(
                "INSERT INTO card_update_events("
                "original_message_id, receive_id, episode_id, candidate_id, source_publication_sha256, "
                "revision, lifecycle_status, is_terminal, payload_digest, state, time_ms"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    key.original_message_id,
                    key.receive_id,
                    key.episode_id,
                    key.candidate_id,
                    key.source_publication_sha256,
                    key.revision,
                    key.lifecycle_status,
                    int(key.is_terminal),
                    key.payload_digest,
                    "ATTEMPTED",
                    now_ms,
                ),
            )
            return None

    def finish(self, key: CardUpdateKey, state: str) -> dict:
        if type(key) is not CardUpdateKey:
            raise BridgeError("CARD_UPDATE_IDENTITY_INVALID")
        if state not in ("PROVIDER_ACK", "FAILED", "UNKNOWN_UPDATE"):
            raise BridgeError("OUTBOX_ACK_INVALID")
        now_ms = time.time_ns() // 1_000_000
        with self._connection(write=True) as db:
            rows = self._exact_rows(db, key)
            if not rows:
                raise BridgeError("OUTBOX_ATTEMPT_NOT_OPEN")
            latest = rows[0]
            if not self._matches_key(latest, key):
                raise BridgeError("CARD_UPDATE_REVISION_CONFLICT")
            if latest["state"] == "PROVIDER_ACK":
                return self._format_result(key, "PROVIDER_ACK")
            if latest["state"] != "ATTEMPTED":
                raise BridgeError("OUTBOX_ATTEMPT_NOT_OPEN")
            db.execute(
                "INSERT INTO card_update_events("
                "original_message_id, receive_id, episode_id, candidate_id, source_publication_sha256, "
                "revision, lifecycle_status, is_terminal, payload_digest, state, time_ms"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    key.original_message_id,
                    key.receive_id,
                    key.episode_id,
                    key.candidate_id,
                    key.source_publication_sha256,
                    key.revision,
                    key.lifecycle_status,
                    int(key.is_terminal),
                    key.payload_digest,
                    state,
                    now_ms,
                ),
            )
        return self._format_result(key, state, fresh_ack=(state == "PROVIDER_ACK"))

    def acknowledge_reconciled(self, key: CardUpdateKey) -> dict:
        """Record an independently verified provider ACK for an ambiguous card update."""
        if type(key) is not CardUpdateKey:
            raise BridgeError("CARD_UPDATE_IDENTITY_INVALID")
        now_ms = time.time_ns() // 1_000_000
        with self._connection(write=True) as db:
            rows = self._exact_rows(db, key)
            if not rows:
                raise BridgeError("OUTBOX_DELIVERY_NOT_AMBIGUOUS")
            latest = rows[0]
            if not self._matches_key(latest, key):
                raise BridgeError("CARD_UPDATE_REVISION_CONFLICT")
            if latest["state"] == "PROVIDER_ACK":
                return self._format_result(key, "PROVIDER_ACK")
            if latest["state"] not in ("ATTEMPTED", "UNKNOWN_UPDATE"):
                raise BridgeError("OUTBOX_DELIVERY_NOT_AMBIGUOUS")
            db.execute(
                "INSERT INTO card_update_events("
                "original_message_id, receive_id, episode_id, candidate_id, source_publication_sha256, "
                "revision, lifecycle_status, is_terminal, payload_digest, state, time_ms"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    key.original_message_id,
                    key.receive_id,
                    key.episode_id,
                    key.candidate_id,
                    key.source_publication_sha256,
                    key.revision,
                    key.lifecycle_status,
                    int(key.is_terminal),
                    key.payload_digest,
                    "PROVIDER_ACK",
                    now_ms,
                ),
            )
        return self._format_result(key, "PROVIDER_ACK", fresh_ack=True)


def card_update_anchor_created_ms_lookup(state):
    """Build a strictly read-only lookup for Feishu message anchor creation timestamps (ms)."""
    state_dir = Path(state).absolute()

    def lookup(original_message_id: str) -> int | None:
        return CardUpdateOutbox.read_anchor_created_ms(state_dir, original_message_id)

    return lookup


SUMMARY_DELIVERY_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS summary_slots (
        receive_id TEXT NOT NULL,
        tick_ms INTEGER NOT NULL CHECK(tick_ms > 0 AND tick_ms % 14400000 = 0),
        config_sha256 TEXT NOT NULL,
        source_publication_sha256 TEXT NOT NULL,
        summary_id TEXT NOT NULL,
        universe_digest TEXT NOT NULL,
        payload_digest TEXT NOT NULL,
        created_ms INTEGER NOT NULL,
        PRIMARY KEY(receive_id, tick_ms, config_sha256)
    ) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS summary_delivery_events (
        seq INTEGER PRIMARY KEY,
        receive_id TEXT NOT NULL,
        tick_ms INTEGER NOT NULL,
        config_sha256 TEXT NOT NULL,
        source_publication_sha256 TEXT NOT NULL,
        summary_id TEXT NOT NULL,
        payload_digest TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('ATTEMPTED','PROVIDER_ACK','FAILED','UNKNOWN_DELIVERY')),
        time_ms INTEGER NOT NULL,
        message_id TEXT,
        UNIQUE(receive_id, tick_ms, config_sha256, state),
        CHECK ((state = 'PROVIDER_ACK') = (message_id IS NOT NULL)),
        FOREIGN KEY(receive_id, tick_ms, config_sha256)
            REFERENCES summary_slots(receive_id, tick_ms, config_sha256)
    )""",
    "CREATE INDEX IF NOT EXISTS summary_delivery_slot ON summary_delivery_events(receive_id, tick_ms, config_sha256, seq)",
)
SUMMARY_DELIVERY_TRIGGERS = tuple(
    f"CREATE TRIGGER IF NOT EXISTS no_{op.lower()}_{table} BEFORE {op} ON {table} "
    "BEGIN SELECT RAISE(ABORT,'OUTBOX_APPEND_ONLY'); END"
    for table in ("summary_slots", "summary_delivery_events")
    for op in ("UPDATE", "DELETE")
)


@dataclass(frozen=True, slots=True)
class SummaryDeliveryKey:
    """At-most-one identity for one 4H all-symbol summary bound to destination, tick, config, and publication."""

    receive_id: str
    tick_ms: int
    config_sha256: str
    source_publication_sha256: str
    summary_id: str
    universe_digest: str
    payload_digest: str

    def __post_init__(self):
        if (
            type(self.receive_id) is not str
            or MESSAGE_ID.fullmatch(self.receive_id) is None
            or type(self.tick_ms) is not int
            or self.tick_ms <= 0
            or self.tick_ms % 14_400_000 != 0
            or any(
                type(val) is not str or _SHA256.fullmatch(val) is None
                for val in (
                    self.config_sha256,
                    self.source_publication_sha256,
                    self.summary_id,
                    self.universe_digest,
                    self.payload_digest,
                )
            )
        ):
            raise BridgeError("SUMMARY_DELIVERY_IDENTITY_INVALID")

    def provider_uuid(self) -> str:
        return "qv13s-" + digest(
            [
                CONTRACT_ID,
                "FEISHU_MARKET_SUMMARY_V4",
                self.receive_id,
                self.tick_ms,
                self.config_sha256,
                self.source_publication_sha256,
                self.summary_id,
                self.payload_digest,
            ]
        )[:36]


class SummaryDeliveryOutbox:
    """Append-only ledger enforcing at-most-one 4H summary delivery per (destination, tick, config)."""

    def __init__(self, state, *, read_only: bool = False):
        state_dir = Path(state).absolute()
        self.path = state_dir / OUTBOX_NAME
        self._legacy_path = state_dir / SUMMARY_DELIVERY_NAME
        self.read_only = bool(read_only)
        if self.read_only:
            return
        secure_database(self.path)
        with self._connection(write=True) as db:
            ensure_delivery_domain_core(db, extra_ddl=SUMMARY_DELIVERY_SCHEMA + SUMMARY_DELIVERY_TRIGGERS)

    @staticmethod
    def has_storage(state) -> bool:
        base = Path(state)
        return (base / OUTBOX_NAME).exists() or (base / SUMMARY_DELIVERY_NAME).exists()

    def _has_any_file(self) -> bool:
        return self.path.is_file() or self._legacy_path.is_file()

    @contextmanager
    def _connection(self, *, write=False):
        if write:
            if self.read_only:
                raise BridgeError("OUTBOX_READ_ONLY")
            with open_rw_sqlite(self.path, row_factory=sqlite3.Row, foreign_keys=True, begin=True) as db:
                yield db
        else:
            if self.path.is_file():
                with open_readonly_sqlite(
                    self.path,
                    timeout=0.25,
                    row_factory=sqlite3.Row,
                    foreign_keys=True,
                    app_id=APP_ID,
                    user_version=DELIVERY_DOMAIN_USER_VERSION,
                    error_cls=BridgeError,
                    error_code="OUTBOX_WRONG_SCHEMA",
                ) as db:
                    if sqlite_table_exists(db, "summary_slots") or not self._legacy_path.is_file():
                        yield db
                        return
            with open_readonly_sqlite(
                self._legacy_path,
                timeout=0.25,
                row_factory=sqlite3.Row,
                foreign_keys=True,
                app_id=SUMMARY_DELIVERY_APP_ID,
                user_version=1,
                error_cls=BridgeError,
                error_code="OUTBOX_WRONG_SCHEMA",
            ) as db:
                yield db

    def has_acknowledged_message(self, *, receive_id, message_id):
        if self.read_only and not self._has_any_file():
            return False
        with self._connection() as db:
            if not sqlite_table_exists(db, "summary_delivery_events"):
                return False
            return db.execute(
                """SELECT 1 FROM summary_delivery_events
                   WHERE receive_id=? AND message_id=? AND state='PROVIDER_ACK' LIMIT 1""",
                (receive_id, message_id),
            ).fetchone() is not None

    @staticmethod
    def read_inspection_anchor(state, *, receive_id, tick_ms, config_sha256):
        """Read the one joined send receipt for a pinned inspection slot."""
        base = Path(state).absolute()
        for path, expected_app in (
            (base / OUTBOX_NAME, APP_ID),
            (base / SUMMARY_DELIVERY_NAME, SUMMARY_DELIVERY_APP_ID),
        ):
            if not path.is_file():
                continue
            with open_readonly_sqlite(
                path, timeout=0.25, row_factory=sqlite3.Row, app_id=expected_app,
                user_version=1, error_cls=BridgeError, error_code="OUTBOX_WRONG_SCHEMA",
            ) as db:
                if not sqlite_table_exists(db, "summary_slots"):
                    continue
                row = db.execute(
                    """SELECT s.*,e.message_id FROM summary_slots s
                       JOIN summary_delivery_events e USING(receive_id,tick_ms,config_sha256)
                       WHERE s.receive_id=? AND s.tick_ms=? AND s.config_sha256=? AND e.state='PROVIDER_ACK'""",
                    (receive_id, tick_ms, config_sha256),
                ).fetchone()
                if row:
                    return dict(row)
        return None

    @staticmethod
    def read_anchor_created_ms(state, original_message_id):
        """Read the original summary creation time only for a provider-ACKed message."""
        if type(original_message_id) is not str or MESSAGE_ID.fullmatch(original_message_id) is None:
            return None
        base = Path(state).absolute()
        for path, expected_app in (
            (base / OUTBOX_NAME, APP_ID),
            (base / SUMMARY_DELIVERY_NAME, SUMMARY_DELIVERY_APP_ID),
        ):
            if not path.is_file():
                continue
            try:
                with open_readonly_sqlite(path, timeout=0.25, app_id=expected_app, user_version=1) as db:
                    if not sqlite_table_exists(db, "summary_slots"):
                        continue
                    rows = db.execute("""SELECT s.created_ms FROM summary_slots s
                        JOIN summary_delivery_events e USING(receive_id,tick_ms,config_sha256)
                        WHERE e.message_id=? AND e.state='PROVIDER_ACK' LIMIT 2""", (original_message_id,)).fetchall()
                    if len(rows) == 1 and type(rows[0][0]) is int and rows[0][0] > 0:
                        return rows[0][0]
            except (OSError, ValueError, sqlite3.Error):
                continue
        return None

    @staticmethod
    def _slot_row(db, key: SummaryDeliveryKey):
        return db.execute(
            "SELECT * FROM summary_slots WHERE receive_id=? AND tick_ms=? AND config_sha256=?",
            (key.receive_id, key.tick_ms, key.config_sha256),
        ).fetchone()

    @staticmethod
    def _matches_slot(slot, key: SummaryDeliveryKey) -> bool:
        return (
            slot["source_publication_sha256"] == key.source_publication_sha256
            and slot["summary_id"] == key.summary_id
            and slot["universe_digest"] == key.universe_digest
            and slot["payload_digest"] == key.payload_digest
        )

    @staticmethod
    def _last_event(db, key: SummaryDeliveryKey):
        return db.execute(
            "SELECT state, message_id FROM summary_delivery_events "
            "WHERE receive_id=? AND tick_ms=? AND config_sha256=? ORDER BY seq DESC LIMIT 1",
            (key.receive_id, key.tick_ms, key.config_sha256),
        ).fetchone()

    @staticmethod
    def _format_result(key: SummaryDeliveryKey, state: str, message_id: str | None = None, *, fresh_ack: bool = False) -> dict:
        base = {
            "summary_id": key.summary_id,
            "tick_ms": key.tick_ms,
            "source_publication_sha256": key.source_publication_sha256,
        }
        if state == "PROVIDER_ACK":
            return base | {
                "status": "SENT" if fresh_ack else "ALREADY_SENT",
                "delivery_status": "SENT",
                "message_id": message_id,
            }
        if state in ("ATTEMPTED", "UNKNOWN_DELIVERY"):
            return base | {
                "status": "UNKNOWN_DELIVERY",
                "delivery_status": "AMBIGUOUS",
                "confirmation_status": "AMBIGUOUS",
            }
        return base | {"status": "FAILED", "delivery_status": "NOT_SENT"}

    def prior_result(self, key: SummaryDeliveryKey) -> dict | None:
        if type(key) is not SummaryDeliveryKey:
            raise BridgeError("SUMMARY_DELIVERY_IDENTITY_INVALID")
        if self.read_only and not self._has_any_file():
            return None
        with self._connection() as db:
            if not sqlite_table_exists(db, "summary_slots"):
                return None
            slot = self._slot_row(db, key)
            if slot is None:
                return None
            if not self._matches_slot(slot, key):
                raise BridgeError("SUMMARY_DELIVERY_SLOT_CONFLICT")
            last = self._last_event(db, key)
            if last is None:
                return None
            return self._format_result(key, last["state"], last["message_id"])

    def delivery_state(self, key: SummaryDeliveryKey) -> str:
        if type(key) is not SummaryDeliveryKey:
            raise BridgeError("SUMMARY_DELIVERY_IDENTITY_INVALID")
        if self.read_only and not self._has_any_file():
            return "NOT_SENT"
        with self._connection() as db:
            if not sqlite_table_exists(db, "summary_slots"):
                return "NOT_SENT"
            slot = self._slot_row(db, key)
            if slot is None:
                return "NOT_SENT"
            if not self._matches_slot(slot, key):
                raise BridgeError("SUMMARY_DELIVERY_SLOT_CONFLICT")
            last = self._last_event(db, key)
            if last is None:
                return "NOT_SENT"
            return {
                "PROVIDER_ACK": "SENT",
                "FAILED": "NOT_SENT",
                "ATTEMPTED": "AMBIGUOUS",
                "UNKNOWN_DELIVERY": "AMBIGUOUS",
            }[last["state"]]

    def claim(self, key: SummaryDeliveryKey) -> dict | None:
        if type(key) is not SummaryDeliveryKey:
            raise BridgeError("SUMMARY_DELIVERY_IDENTITY_INVALID")
        now_ms = time.time_ns() // 1_000_000
        with self._connection(write=True) as db:
            slot = self._slot_row(db, key)
            if slot is not None:
                if not self._matches_slot(slot, key):
                    raise BridgeError("SUMMARY_DELIVERY_SLOT_CONFLICT")
                last = self._last_event(db, key)
                if last is not None:
                    return self._format_result(key, last["state"], last["message_id"])
            else:
                db.execute(
                    "INSERT INTO summary_slots("
                    "receive_id, tick_ms, config_sha256, source_publication_sha256, "
                    "summary_id, universe_digest, payload_digest, created_ms"
                    ") VALUES (?,?,?,?,?,?,?,?)",
                    (
                        key.receive_id,
                        key.tick_ms,
                        key.config_sha256,
                        key.source_publication_sha256,
                        key.summary_id,
                        key.universe_digest,
                        key.payload_digest,
                        now_ms,
                    ),
                )
            db.execute(
                "INSERT INTO summary_delivery_events("
                "receive_id, tick_ms, config_sha256, source_publication_sha256, "
                "summary_id, payload_digest, state, time_ms, message_id"
                ") VALUES (?,?,?,?,?,?,?,?,NULL)",
                (
                    key.receive_id,
                    key.tick_ms,
                    key.config_sha256,
                    key.source_publication_sha256,
                    key.summary_id,
                    key.payload_digest,
                    "ATTEMPTED",
                    now_ms,
                ),
            )
            return None

    def finish(self, key: SummaryDeliveryKey, state: str, message_id: str | None = None) -> dict:
        if type(key) is not SummaryDeliveryKey:
            raise BridgeError("SUMMARY_DELIVERY_IDENTITY_INVALID")
        if (
            state not in ("PROVIDER_ACK", "FAILED", "UNKNOWN_DELIVERY")
            or (state == "PROVIDER_ACK" and (type(message_id) is not str or MESSAGE_ID.fullmatch(message_id) is None))
            or (state != "PROVIDER_ACK" and message_id is not None)
        ):
            raise BridgeError("OUTBOX_ACK_INVALID")
        now_ms = time.time_ns() // 1_000_000
        with self._connection(write=True) as db:
            slot = self._slot_row(db, key)
            if slot is None:
                raise BridgeError("OUTBOX_ATTEMPT_NOT_OPEN")
            if not self._matches_slot(slot, key):
                raise BridgeError("SUMMARY_DELIVERY_SLOT_CONFLICT")
            last = self._last_event(db, key)
            if last is not None and last["state"] == "PROVIDER_ACK":
                return self._format_result(key, "PROVIDER_ACK", last["message_id"])
            if last is None or last["state"] != "ATTEMPTED":
                raise BridgeError("OUTBOX_ATTEMPT_NOT_OPEN")
            db.execute(
                "INSERT INTO summary_delivery_events("
                "receive_id, tick_ms, config_sha256, source_publication_sha256, "
                "summary_id, payload_digest, state, time_ms, message_id"
                ") VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    key.receive_id,
                    key.tick_ms,
                    key.config_sha256,
                    key.source_publication_sha256,
                    key.summary_id,
                    key.payload_digest,
                    state,
                    now_ms,
                    message_id,
                ),
            )
        return self._format_result(key, state, message_id, fresh_ack=(state == "PROVIDER_ACK"))

    def acknowledge_reconciled(self, key: SummaryDeliveryKey, message_id: str) -> dict:
        """Record an independently verified provider ACK for an ambiguous summary delivery."""
        if type(key) is not SummaryDeliveryKey:
            raise BridgeError("SUMMARY_DELIVERY_IDENTITY_INVALID")
        if type(message_id) is not str or MESSAGE_ID.fullmatch(message_id) is None:
            raise BridgeError("OUTBOX_ACK_INVALID")
        now_ms = time.time_ns() // 1_000_000
        with self._connection(write=True) as db:
            slot = self._slot_row(db, key)
            if slot is None:
                raise BridgeError("OUTBOX_DELIVERY_NOT_AMBIGUOUS")
            if not self._matches_slot(slot, key):
                raise BridgeError("SUMMARY_DELIVERY_SLOT_CONFLICT")
            last = self._last_event(db, key)
            if last is not None and (last["state"], last["message_id"]) == ("PROVIDER_ACK", message_id):
                return self._format_result(key, "PROVIDER_ACK", message_id)
            if last is None or last["state"] not in ("ATTEMPTED", "UNKNOWN_DELIVERY"):
                raise BridgeError("OUTBOX_DELIVERY_NOT_AMBIGUOUS")
            db.execute(
                "INSERT INTO summary_delivery_events("
                "receive_id, tick_ms, config_sha256, source_publication_sha256, "
                "summary_id, payload_digest, state, time_ms, message_id"
                ") VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    key.receive_id,
                    key.tick_ms,
                    key.config_sha256,
                    key.source_publication_sha256,
                    key.summary_id,
                    key.payload_digest,
                    "PROVIDER_ACK",
                    now_ms,
                    message_id,
                ),
            )
        return self._format_result(key, "PROVIDER_ACK", message_id, fresh_ack=True)
