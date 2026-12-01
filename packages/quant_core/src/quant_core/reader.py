"""Canonical read-only verification for B2-compatible SQLite journals."""

import copy
import json
import sqlite3
from pathlib import Path

from .journal import APP_ID, SCHEMA, append_is_trusted, file_generation
from .model import DecisionError, check, digest

TABLES = {"identity", "episodes", "cards", "events"}
LOCKS = {f"lock_{table}_{op}" for table in TABLES for op in ("UPDATE", "DELETE")}


class CoreJournalReader:
    def __init__(self, path):
        self.path = Path(path).absolute()
        self._key = None
        self._generation = None
        self._events = {}
        self._cards = {}
        self._episodes = {}
        self._publication = {}
        self.last_verified_events = 0

    @staticmethod
    def schema(connection):
        check(connection.execute("PRAGMA application_id").fetchone()[0] == APP_ID
              and connection.execute("PRAGMA user_version").fetchone()[0] == 1, "JOURNAL_WRONG_SCHEMA")
        rows = {row["name"]: row for row in connection.execute(
            "SELECT type,name,sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'")}
        check(set(rows) == TABLES | LOCKS | {"episode_cards"}, "JOURNAL_WRONG_SCHEMA")
        for statement in SCHEMA:
            name = statement.split()[2]
            check(rows[name]["sql"] == statement, "JOURNAL_WRONG_SCHEMA", name)
        for table in TABLES:
            for op in ("UPDATE", "DELETE"):
                name = f"lock_{table}_{op}"
                expected = (f"CREATE TRIGGER {name} BEFORE {op} ON {table} "
                            "BEGIN SELECT RAISE(ABORT,'B2_APPEND_ONLY'); END")
                check(rows[name]["sql"] == expected, "JOURNAL_WRONG_SCHEMA", name)
        policy = connection.execute("SELECT policy FROM identity").fetchall()
        check(len(policy) == 1 and type(json.loads(policy[0][0])) is dict, "JOURNAL_POLICY_CONFLICT")
        return policy[0][0]

    def refresh(self):
        try:
            return self._refresh()
        except DecisionError:
            raise
        except (sqlite3.Error, ValueError, KeyError, OSError, TypeError) as exc:
            raise DecisionError("JOURNAL_INTEGRITY_FAILURE", type(exc).__name__) from exc

    def _refresh(self):
        generation = file_generation(self.path)
        db = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN")
            tail = db.execute("SELECT seq,sha FROM events ORDER BY seq DESC LIMIT 1").fetchone()
            seq, sha = tuple(tail) if tail else (0, None)
            identity = generation[0][:2]
            key = (identity, seq, sha)
            if self._key:
                check(key[0] == self._key[0] and seq >= self._key[1], "JOURNAL_REPLACED_OR_TRUNCATED")
                if self._key == key and self._generation == generation:
                    check(file_generation(self.path) == generation, "JOURNAL_CHANGED_DURING_READ")
                    self.last_verified_events = 0
                    return
            policy = self.schema(db)
            incremental = bool(self._key and seq > self._key[1]
                               and append_is_trusted(self.path, self._generation, generation))
            previous_seq = self._key[1] if incremental else 0
            previous_sha = self._key[2] if incremental else None
            events, cards, episodes, publication = self._verify(
                db, previous_seq, previous_sha, incremental, policy,
            )
            check(file_generation(self.path) == generation, "JOURNAL_CHANGED_DURING_READ")
            if not incremental:
                # A valid but rewritten old prefix is still a regression.
                for old, reloaded in ((self._events, events), (self._cards, cards), (self._episodes, episodes)):
                    check(all(reloaded.get(ident) == data for ident, data in old.items()), "JOURNAL_PREFIX_CHANGED")
                self._events, self._cards, self._episodes, self._publication = events, cards, episodes, publication
            else:
                self._events.update(events)
                self._cards.update(cards)
                self._episodes.update(episodes)
                self._publication.update(publication)
            self._generation, self._key = generation, key
            self.last_verified_events = len(events)
        finally:
            db.close()

    def _verify(self, db, previous_seq, previous_sha, incremental, policy):
        events, cards, episodes, publication = {}, {}, {}, {}
        if incremental:
            anchor = db.execute("SELECT sha FROM events WHERE seq=?", (previous_seq,)).fetchone()
            check(anchor and anchor[0] == previous_sha, "JOURNAL_PREFIX_CHANGED")
        for row in db.execute("SELECT * FROM events WHERE seq>? ORDER BY seq", (previous_seq,)):
            event = {key: row[key] for key in ("kind", "card_id", "episode_id", "evidence", "prior_sha")}
            event.update(id=row["event_id"], detail=json.loads(row["payload"]))
            seq, sha = row["seq"], row["sha"]
            check(seq == previous_seq + 1 and event["prior_sha"] == previous_sha and digest(event) == sha,
                  "JOURNAL_EVENT_DIGEST")
            events[seq] = {**event, "sequence": seq, "sha256": sha}
            previous_seq, previous_sha = seq, sha
            ident, ep = event["card_id"], event["episode_id"]
            if ident not in cards and not (incremental and ident in self._cards):
                cards[ident] = self._card(db, ident, policy)
            card = cards.get(ident) or self._cards.get(ident)
            check(card and card["episode_id"] == ep, "JOURNAL_EVENT_CARD_BINDING")
            if ep and ep not in episodes and not (incremental and ep in self._episodes):
                episodes[ep] = self._episode(db, ep, card["symbol"])
            if event["kind"] == "PUBLICATION":
                check(ident not in publication and (not incremental or ident not in self._publication)
                      and event["detail"]["evaluated_venue_ms"] == card["evaluated_ms"]
                      and event["detail"]["status"] == card["market_status"], "JOURNAL_PUBLICATION_BINDING")
                bound = event["detail"].get("card_payload_sha256")
                check(bound is None or bound == digest(card), "JOURNAL_PUBLICATION_CARD_DIGEST")
                publication[ident] = seq
        check(cards.keys() <= publication.keys(), "JOURNAL_ORPHAN_CARD")
        if not incremental:
            check(db.execute("SELECT count(*) FROM cards").fetchone()[0] == len(cards)
                  and db.execute("SELECT count(*) FROM episodes").fetchone()[0] == len(episodes),
                  "JOURNAL_ORPHAN_RECORD")
        return events, cards, episodes, publication

    @staticmethod
    def _card(db, ident, policy):
        row = db.execute("SELECT * FROM cards WHERE id=?", (ident,)).fetchone()
        check(row is not None, "JOURNAL_CARD_MISSING")
        card = json.loads(row["payload"])
        receipt = card["evaluation_receipt"] or {}
        check(digest(card) == row["payload_sha"] and card["card_id"] == ident
              and card["symbol"] == row["symbol"] and card["evaluated_ms"] == row["as_of"]
              and card["episode_id"] == row["episode_id"] and card["episode_state"] == row["structural_state"]
              and receipt.get("source_lineage") == row["lineage"] and digest(card["policy"]) == digest(json.loads(policy)),
              "JOURNAL_CARD_DIGEST")
        return card

    @staticmethod
    def _episode(db, ident, symbol):
        row = db.execute("SELECT * FROM episodes WHERE id=?", (ident,)).fetchone()
        check(row is not None, "JOURNAL_EPISODE_MISSING")
        value = json.loads(row["immutable"])
        check(digest(value) == row["payload_sha"] and value["episode_id"] == ident and value["symbol"] == symbol
              and row["symbol"] == symbol and row["group_id"] == value["group_id"], "JOURNAL_EPISODE_DIGEST")
        return value

    def cards(self, *, symbol=None, as_of_ms=None):
        self.refresh()
        values = [card for card in self._cards.values()
                  if (symbol is None or card["symbol"] == symbol)
                  and (as_of_ms is None or card["evaluated_ms"] <= as_of_ms)]
        return copy.deepcopy(sorted(values, key=lambda card: (card["evaluated_ms"], card["card_id"])))

    def card(self, card_id):
        self.refresh()
        return copy.deepcopy(self._cards.get(card_id))

    def events(self):
        self.refresh()
        return copy.deepcopy(list(self._events.values()))
