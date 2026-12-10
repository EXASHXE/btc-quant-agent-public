"""Bounded current-publication reader for the live Feishu callback budget.

The full CoreJournalReader remains the historical integrity audit. This UI-only
reader checks the selected immutable rows and their adjacent publication links;
it does not claim whole-journal prefix verification or strategy qualification.
"""
import json
import sqlite3
from contextlib import contextmanager

from quant_core.cli import read_s9_product_activation
from quant_core.model import check, digest
from quant_core.reader import CoreJournalReader
from quant_transport.routes import DAILY_USE_SYMBOLS
from quant_transport.sqlite_util import open_readonly_sqlite

from ._primitives import (
    BridgeError,
    card_evidence,
    positive_timestamp,
    validate_limit,
    validate_symbol,
)
from .facade import AgentFacade
from .publication_manifest import MANIFEST_DB_NAME


class ProductionPublicFacade(AgentFacade):
    """No historical cache, no private-account data, no synthetic promotion."""
    # Callback path must not rebuild the complete public evidence history.
    projection_only = True

    def __init__(self, state, *, history_path=None):
        super().__init__(state)
        self.public_history_path = history_path
        self.publication_manifest_path = self.state / MANIFEST_DB_NAME

    @contextmanager
    def _read(self):
        if read_s9_product_activation(self.state) is not None:
            raise BridgeError("FEISHU_PRODUCTION_S9_NOT_SUPPORTED")
        try:
            with open_readonly_sqlite(self.state / "decision.sqlite", timeout=0.25,
                                      row_factory=sqlite3.Row, begin=True) as db:
                yield db, CoreJournalReader.schema(db)
        except (sqlite3.Error, OSError, ValueError, KeyError) as exc:
            if isinstance(exc, BridgeError):
                raise
            raise BridgeError(getattr(exc, "code", "PRODUCTION_PUBLIC_READ_FAILED")) from exc

    @staticmethod
    def _verified(db, card_id, policy):
        card = CoreJournalReader._card(db, card_id, policy)
        if card_evidence(card) != "GENUINE":
            raise BridgeError("PRODUCTION_PUBLIC_GENUINE_REQUIRED")
        if card["episode_id"]:
            CoreJournalReader._episode(db, card["episode_id"], card["symbol"])
        ident = digest([card_id, "PUBLICATION"])
        row = db.execute("SELECT * FROM events WHERE event_id=?", (ident,)).fetchone()
        check(row is not None, "JOURNAL_PUBLICATION_BINDING")
        event = {k: row[k] for k in ("kind", "card_id", "episode_id", "evidence", "prior_sha")}
        event.update(id=row["event_id"], detail=json.loads(row["payload"]))
        prev = db.execute("SELECT sha FROM events WHERE seq=?", (row["seq"] - 1,)).fetchone()
        next_row = db.execute("SELECT prior_sha FROM events WHERE seq=?", (row["seq"] + 1,)).fetchone()
        check(event["kind"] == "PUBLICATION" and event["card_id"] == card_id
              and event["episode_id"] == card["episode_id"] and event["evidence"] == card["evidence"]
              and event["detail"]["evaluated_venue_ms"] == card["evaluated_ms"]
              and event["detail"]["status"] == card["market_status"]
              and event["detail"].get("card_payload_sha256") in (None, digest(card))
              and digest(event) == row["sha"]
              and (event["prior_sha"] == prev[0] if prev else row["seq"] == 1 and event["prior_sha"] is None)
              and (next_row is None or next_row[0] == row["sha"]), "JOURNAL_PUBLICATION_BINDING")
        return card

    def latest_cards(self, symbol=None):
        validate_symbol(symbol)
        with self._read() as (db, policy):
            ids = []
            for name in ((symbol,) if symbol else DAILY_USE_SYMBOLS):
                row = db.execute("SELECT id FROM cards WHERE symbol=? ORDER BY as_of DESC LIMIT 1", (name,)).fetchone()
                if row:
                    ids.append(row[0])
            return sorted((self._verified(db, ident, policy) for ident in ids), key=lambda card: card["symbol"])

    def card_detail(self, card_id):
        if not isinstance(card_id, str) or not card_id:
            raise BridgeError("INVALID_ARGUMENT")
        with self._read() as (db, policy):
            if not db.execute("SELECT 1 FROM cards WHERE id=?", (card_id,)).fetchone():
                raise BridgeError("NOT_FOUND")
            return self._verified(db, card_id, policy)

    def episode_history(self, episode_id, *, limit=50, before_ms=None, audit_history=False):
        if audit_history:
            # Explicit historical audit keeps the canonical full verifier.
            return super().episode_history(episode_id, limit=limit, before_ms=before_ms, audit_history=True)
        validate_limit(limit)
        if not isinstance(episode_id, str) or not episode_id or (before_ms is not None and not positive_timestamp(before_ms)):
            raise BridgeError("INVALID_ARGUMENT")
        with self._read() as (db, policy):
            rows = db.execute(
                "SELECT id FROM cards WHERE episode_id=? AND as_of<? ORDER BY as_of DESC,id DESC LIMIT ?",
                (episode_id, before_ms if before_ms is not None else 2**63 - 1, limit),
            ).fetchall()
            return [self._verified(db, row[0], policy) for row in reversed(rows)]
