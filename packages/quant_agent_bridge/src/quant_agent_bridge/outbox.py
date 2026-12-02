"""Durable append-only delivery outcomes with one send attempt per delivery key."""

from contextlib import contextmanager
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

    def claim(self, key):
        with self._connection(write=True) as db:
            prior = self._result(key, self._last(db, key))
            if prior is None:
                self._append(db, key, "ATTEMPTED")
            return prior

    def finish(self, key, state, message_id=None):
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
        if type(message_id) is not str or re.fullmatch(r"[A-Za-z0-9_.:-]{1,200}", message_id) is None:
            raise BridgeError("OUTBOX_ACK_INVALID")
        with self._connection(write=True) as db:
            prior = self._last(db, key)
            if prior == ("PROVIDER_ACK", message_id):
                return self._result(key, prior)
            if prior not in (("ATTEMPTED", None), ("UNKNOWN_DELIVERY", None)):
                raise BridgeError("OUTBOX_DELIVERY_NOT_AMBIGUOUS")
            self._append(db, key, "PROVIDER_ACK", message_id)
            return {"status": "SENT", "card_id": key.card_id, "message_id": message_id}
