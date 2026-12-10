"""Deterministic in-memory B2 replay journal and replay verification engine."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager

from .admission import CausalAdapter
from .engine_v1 import Engine
from .journal import SCHEMA, Journal
from .model import DEFAULT_POLICY, check, encode


class ReplayJournal(Journal):
    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        for statement in SCHEMA:
            self.db.execute(statement)
        self.policy_json = encode(DEFAULT_POLICY.data())
        self.db.execute("INSERT INTO identity VALUES (?)", (self.policy_json,))
        self.db.commit()

    @contextmanager
    def connect(self, *, write=False):
        with self.db:
            if write:
                self.db.execute("BEGIN IMMEDIATE")
            yield self.db


def replay(state, reader, card_id, symbol):
    history = reader.cards(symbol=symbol)
    target = reader.card(card_id) if card_id else (history[-1] if history else None)
    check(target is not None, "CARD_UNKNOWN")
    journal = ReplayJournal()
    engine = Engine(CausalAdapter(state / "market_evidence.sqlite"), journal)
    expected_time = target["evaluated_ms"]
    try:
        for expected in reader.cards(symbol=target["symbol"], as_of_ms=expected_time):
            receipt = expected["evaluation_receipt"] or {}
            reprice = expected["reprice"] or {}
            rebuilt = engine.evaluate(
                expected["symbol"],
                scan=receipt.get("source_scan_id"),
                as_of_ms=expected["evaluated_ms"],
                reprice_minutes=reprice.get("requested_delay_minutes"),
                episode_id=expected["episode_id"] if reprice else None,
            )
            ignore_recorded = ("journal_recorded_wall_ms",)
            check(
                {k: v for k, v in rebuilt.items() if k not in ignore_recorded}
                == {k: v for k, v in expected.items() if k not in ignore_recorded},
                "REPLAY_DIVERGENCE",
            )
    finally:
        journal.db.close()
    return {"card_id": target["card_id"], "symbol": target["symbol"], "status": "REPLAY_MATCH"}
