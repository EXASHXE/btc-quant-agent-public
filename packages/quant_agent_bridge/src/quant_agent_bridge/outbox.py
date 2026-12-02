"""Durable append-only delivery outcomes with one send attempt per delivery key."""

from contextlib import contextmanager
import os
from pathlib import Path
from typing import NamedTuple
import re
import sqlite3
import time

from quant_core.model import digest
from quant_transport.budget import secure_database

from .facade import BridgeError, CONTRACT_ID

APP_ID = 0x51424F58
OUTBOX_NAME = "bridge_outbox.sqlite"
READY_NAME = "bridge_outbox_ready.sqlite"
SCHEMA = """
CREATE TABLE delivery_events (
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
READY_SCHEMA = """CREATE TABLE IF NOT EXISTS ready.delivery_ready (
    card_id TEXT NOT NULL,
    receive_id TEXT NOT NULL,
    card_digest TEXT NOT NULL,
    PRIMARY KEY(card_id, receive_id, card_digest)
) WITHOUT ROWID"""
MESSAGE_ID = re.compile(r"[A-Za-z0-9_.:-]{1,200}")
KEY_WHERE = "card_id=? AND receive_id=? AND card_digest=?"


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
            identity = db.execute("PRAGMA application_id").fetchone()[0]
            if identity == 0:
                if db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                    raise BridgeError("OUTBOX_WRONG_SCHEMA")
                db.execute(SCHEMA)
                for op in ("UPDATE", "DELETE"):
                    db.execute(f"CREATE TRIGGER no_{op.lower()} BEFORE {op} ON delivery_events "
                               "BEGIN SELECT RAISE(ABORT,'OUTBOX_APPEND_ONLY'); END")
                db.execute(f"PRAGMA application_id={APP_ID}")
                db.execute("PRAGMA user_version=1")
            elif identity != APP_ID or db.execute("PRAGMA user_version").fetchone()[0] != 1:
                raise BridgeError("OUTBOX_WRONG_SCHEMA")

    @contextmanager
    def _connection(self, *, write=False):
        mode = "rw" if write else "ro"
        db = sqlite3.connect(self.path.as_uri() + f"?mode={mode}", uri=True, timeout=3)
        try:
            db.execute("PRAGMA trusted_schema=OFF")
            if write:
                db.execute("PRAGMA synchronous=FULL")
                db.execute("BEGIN IMMEDIATE")
            with db:
                yield db
        finally:
            db.close()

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

    def _attach_ready(self, db, *, create=False, read_only=False):
        if not create and not os.path.lexists(self.ready_path):
            return False
        secure_database(self.ready_path)
        mode = "ro" if read_only else "rw"
        db.execute("ATTACH DATABASE ? AS ready", (self.ready_path.as_uri() + f"?mode={mode}",))
        if read_only:
            return db.execute(
                "SELECT 1 FROM ready.sqlite_schema WHERE type='table' AND name='delivery_ready'",
            ).fetchone() is not None
        db.execute(READY_SCHEMA)
        return True

    def mark_ready(self, key):
        with self._connection(write=True) as db:
            prior = self._result(key, self._last(db, key))
            if prior is None:
                self._attach_ready(db, create=True)
                db.execute("INSERT OR IGNORE INTO ready.delivery_ready VALUES (?,?,?)", key)
            return prior

    def delivery_state(self, key):
        with self._connection() as db:
            db.execute("BEGIN")
            last = self._last(db, key)
            if last is not None:
                return {"PROVIDER_ACK": "SENT", "FAILED": "NOT_SENT", "ATTEMPTED": "AMBIGUOUS",
                        "UNKNOWN_DELIVERY": "AMBIGUOUS"}[last[0]]
            if self._attach_ready(db, read_only=True) and db.execute(
                f"SELECT 1 FROM ready.delivery_ready WHERE {KEY_WHERE}", key,
            ).fetchone():
                return "READY"
            return "NOT_SENT"

    def claim(self, key):
        with self._connection(write=True) as db:
            prior = self._result(key, self._last(db, key))
            if prior is None:
                self._append(db, key, "ATTEMPTED")
                if self._attach_ready(db):
                    db.execute(f"DELETE FROM ready.delivery_ready WHERE {KEY_WHERE}", key)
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
