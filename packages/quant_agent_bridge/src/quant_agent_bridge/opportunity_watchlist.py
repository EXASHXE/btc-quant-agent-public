"""Durable human opportunity decisions and their source evidence."""

import json
from dataclasses import asdict, dataclass
from pathlib import Path

from quant_core.model import digest
from quant_core.monitoring_contracts import utc_timestamp
from quant_core.opportunity_triage import validate_opportunity_assessment_v1
from quant_core.review_storage import review_db
from quant_transport.routes import is_symbol
from quant_transport.sqlite_util import (
    WORKSPACE_DOMAIN_APP_ID,
    WORKSPACE_DOMAIN_DB,
    WORKSPACE_DOMAIN_USER_VERSION,
    sqlite_table_exists,
)

from ._primitives import BridgeError
from .advisory_v3 import validate_advisory_result
from .review_privacy import private_text, stable_id

WATCHLIST_DB = "opportunity_watchlist.sqlite"
STATES = frozenset({"WATCH", "SKIP", "INTENDED_ACTION"})
ATTENTION_STATES = frozenset({"UNTRACKED", "FOLLOWED", "SKIPPED", "INTENDED_ACTION"})
RAW_TO_ATTENTION = {
    None: "UNTRACKED",
    "WATCH": "FOLLOWED",
    "SKIP": "SKIPPED",
    "INTENDED_ACTION": "INTENDED_ACTION",
}
INTENTION_NOTICE = "Human intention recorded. Exchange fill and realized PnL are unverified."
_APP_ID = 0x51574154
_ACCEPTED_APP_IDS = (_APP_ID, WORKSPACE_DOMAIN_APP_ID)
_UNDO_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS watchlist_attention_undo_v1 (
        episode_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, prior_state TEXT NOT NULL,
        actor_principal TEXT NOT NULL, idempotency_key TEXT NOT NULL, note TEXT NOT NULL,
        cleared_utc TEXT NOT NULL
    ) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS watchlist_undo_history_v1 (
        sequence INTEGER PRIMARY KEY, episode_id TEXT NOT NULL, entry TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS watchlist_undo_history_episode ON watchlist_undo_history_v1(episode_id, sequence)",
)
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS watchlist (
        episode_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, source_card_id TEXT NOT NULL,
        assessment_id TEXT, state TEXT NOT NULL CHECK(state IN ('WATCH','SKIP','INTENDED_ACTION')),
        actor_principal TEXT NOT NULL, idempotency_key TEXT NOT NULL, note TEXT NOT NULL,
        created_utc TEXT NOT NULL, updated_utc TEXT NOT NULL
    ) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS watchlist_history (
        sequence INTEGER PRIMARY KEY, episode_id TEXT NOT NULL REFERENCES watchlist(episode_id),
        entry TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS watchlist_history_episode ON watchlist_history(episode_id, sequence)",
    """CREATE TABLE IF NOT EXISTS watchlist_requests (
        actor_principal TEXT NOT NULL, idempotency_key TEXT NOT NULL,
        fingerprint TEXT NOT NULL, response TEXT NOT NULL, PRIMARY KEY(actor_principal, idempotency_key)
    ) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS opportunity_details (
        source_card_id TEXT PRIMARY KEY, assessment TEXT, advisory TEXT,
        advisory_public INTEGER NOT NULL CHECK(advisory_public IN (0,1))
    ) WITHOUT ROWID""",
)


@dataclass(frozen=True, slots=True)
class WatchlistEntry:
    episode_id: str
    symbol: str
    source_card_id: str
    assessment_id: str | None
    state: str
    actor_principal: str
    idempotency_key: str
    note: str
    created_utc: str
    updated_utc: str


class OpportunityWatchlist:
    def __init__(self, path: Path):
        self.path = Path(path).absolute()

    def _is_domain(self) -> bool:
        return self.path.name == WORKSPACE_DOMAIN_DB

    def _write_db(self, *, schema=_SCHEMA, db=None):
        return review_db(
            self.path,
            WORKSPACE_DOMAIN_APP_ID if self._is_domain() else _APP_ID,
            schema=schema,
            accepted_app_ids=_ACCEPTED_APP_IDS,
            user_version=WORKSPACE_DOMAIN_USER_VERSION if self._is_domain() else None,
            db=db,
        )

    def _read_db(self):
        return review_db(self.path, _APP_ID, accepted_app_ids=_ACCEPTED_APP_IDS)

    def _present(self):
        return self.path.exists() or self.path.is_symlink()

    def transition(self, *, episode_id, symbol, source_card_id, assessment_id=None,
                   state, actor_principal, idempotency_key, note="", now_ms, db=None):
        stable_id(episode_id)
        stable_id(source_card_id, hashed=True)
        if assessment_id is not None:
            stable_id(assessment_id, hashed=True)
        stable_id(idempotency_key)
        # Feishu identities are pseudonyms scoped to human actors. Automation receipts use a separate namespace.
        if type(actor_principal) is not str or not actor_principal.startswith("human:"):
            raise BridgeError("REVIEW_HUMAN_PRINCIPAL_REQUIRED")
        stable_id(actor_principal.removeprefix("human:"), hashed=True)
        private_text(note)
        if not is_symbol(symbol) or type(state) is not str or state not in STATES:
            raise BridgeError("WATCHLIST_TRANSITION_INVALID")
        stamp = utc_timestamp(now_ms)
        fingerprint = digest([episode_id, symbol, state, note])
        with self._write_db(schema=_SCHEMA, db=db) as conn:
            old_request = conn.execute(
                "SELECT fingerprint, response FROM watchlist_requests WHERE actor_principal=? AND idempotency_key=?",
                (actor_principal, idempotency_key),
            ).fetchone()
            if old_request is not None:
                if old_request["fingerprint"] != fingerprint:
                    raise BridgeError("WATCHLIST_IDEMPOTENCY_CONFLICT")
                return WatchlistEntry(**json.loads(old_request["response"]))

            prior = conn.execute("SELECT * FROM watchlist WHERE episode_id=?", (episode_id,)).fetchone()
            if prior is not None and prior["symbol"] != symbol:
                raise BridgeError("WATCHLIST_EPISODE_SYMBOL_CONFLICT")
            prior_undo = (
                conn.execute("SELECT cleared_utc FROM watchlist_attention_undo_v1 WHERE episode_id=?", (episode_id,)).fetchone()
                if self._has_undo_tables(conn) else None
            )
            undone = prior is not None and prior_undo is not None and prior_undo["cleared_utc"] >= prior["updated_utc"]
            if prior is not None and prior["state"] == state and not undone:
                entry = WatchlistEntry(**dict(prior))
            else:
                latest_ts = max(
                    prior["updated_utc"] if prior is not None else "",
                    prior_undo["cleared_utc"] if prior_undo is not None else "",
                )
                if latest_ts and stamp < latest_ts:
                    raise BridgeError("WATCHLIST_TRANSITION_STALE")
                entry = WatchlistEntry(
                    episode_id, symbol, source_card_id, assessment_id, state, actor_principal, idempotency_key,
                    note, prior["created_utc"] if prior is not None else stamp, stamp,
                )
                fields = asdict(entry)
                conn.execute(
                    f"""INSERT INTO watchlist VALUES ({', '.join('?' for _ in fields)})
                        ON CONFLICT(episode_id) DO UPDATE SET
                        {', '.join(f'{key}=excluded.{key}' for key in fields if key != 'episode_id')}""",
                    tuple(fields.values()),
                )
                conn.execute("INSERT INTO watchlist_history(episode_id, entry) VALUES (?,?)",
                             (episode_id, json.dumps(fields)))
            conn.execute("INSERT INTO watchlist_requests VALUES (?,?,?,?)",
                         (actor_principal, idempotency_key, fingerprint, json.dumps(asdict(entry))))
            return entry

    def history(self, episode_id, *, limit=None):
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 50):
            raise BridgeError("WATCHLIST_QUERY_INVALID")
        if not self._present():
            return ()
        with self._read_db() as db:
            if not sqlite_table_exists(db, "watchlist_history"):
                return ()
            rows = db.execute(
                "SELECT entry FROM watchlist_history WHERE episode_id=? ORDER BY sequence DESC LIMIT ?",
                (episode_id, limit if limit is not None else -1),
            ).fetchall()
            return tuple(WatchlistEntry(**json.loads(row["entry"])) for row in reversed(rows))

    def entries(self, *, symbol=None, limit=10):
        if type(limit) is not int or not 1 <= limit <= 50 or (symbol is not None and not is_symbol(symbol)):
            raise BridgeError("WATCHLIST_QUERY_INVALID")
        if not self._present():
            return ()
        with self._read_db() as db:
            if not sqlite_table_exists(db, "watchlist"):
                return ()
            rows = db.execute(
                """SELECT * FROM watchlist WHERE (? IS NULL OR symbol=?)
                   ORDER BY updated_utc DESC, episode_id LIMIT ?""", (symbol, symbol, limit),
            )
            return tuple(WatchlistEntry(**dict(row)) for row in rows)

    def retain_details(self, card, *, assessment=None, advisory=None, advisory_public=False):
        """Retain bound B1 evidence separately from human transition rows."""
        identifier = stable_id(card["card_id"], hashed=True)
        for artifact in (assessment, advisory):
            if artifact is not None and (artifact.source_card_id != identifier or artifact.symbol != card["symbol"]):
                raise BridgeError("OPPORTUNITY_DETAILS_BINDING")
        if assessment is None and advisory is None:
            return
        payloads = tuple(json.dumps(artifact.to_json_object()) if artifact is not None else None
                         for artifact in (assessment, advisory))
        if assessment is not None:
            validate_opportunity_assessment_v1(json.loads(payloads[0]))
        if advisory is not None:
            validate_advisory_result(json.loads(payloads[1]))
        with self._write_db(schema=_SCHEMA) as db:
            db.execute(
                """INSERT INTO opportunity_details VALUES (?,?,?,?) ON CONFLICT(source_card_id) DO UPDATE SET
                   assessment=COALESCE(excluded.assessment, opportunity_details.assessment),
                   advisory=COALESCE(excluded.advisory, opportunity_details.advisory),
                   advisory_public=CASE WHEN excluded.advisory IS NOT NULL THEN excluded.advisory_public
                       ELSE opportunity_details.advisory_public END""",
                (identifier, *payloads, int(advisory_public is True)),
            )

    def details(self, card):
        if not self._present():
            return None, None, False
        with self._read_db() as db:
            if not sqlite_table_exists(db, "opportunity_details"):
                return None, None, False
            row = db.execute("SELECT assessment, advisory, advisory_public FROM opportunity_details WHERE source_card_id=?",
                             (card["card_id"],)).fetchone()
        if row is None:
            return None, None, False
        assessment = validate_opportunity_assessment_v1(json.loads(row["assessment"])) if row["assessment"] else None
        advisory = validate_advisory_result(json.loads(row["advisory"])) if row["advisory"] else None
        for artifact in (assessment, advisory):
            if artifact is not None and (artifact.source_card_id != card["card_id"] or artifact.symbol != card["symbol"]):
                raise BridgeError("OPPORTUNITY_DETAILS_BINDING")
        return assessment, advisory, bool(row["advisory_public"])

    @staticmethod
    def _ensure_undo_tables(db):
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='watchlist_attention_undo_v1'").fetchone():
            for statement in _UNDO_SCHEMA:
                db.execute(statement)

    @staticmethod
    def _has_undo_tables(db) -> bool:
        return db.execute("SELECT 1 FROM sqlite_schema WHERE name='watchlist_attention_undo_v1'").fetchone() is not None

    def undo_attention(self, *, episode_id, symbol, actor_principal, idempotency_key, note="", now_ms):
        """Idempotently clear owner attention back to UNTRACKED without deleting audit history."""
        stable_id(episode_id)
        stable_id(idempotency_key)
        if type(actor_principal) is not str or not actor_principal.startswith("human:"):
            raise BridgeError("REVIEW_HUMAN_PRINCIPAL_REQUIRED")
        stable_id(actor_principal.removeprefix("human:"), hashed=True)
        private_text(note)
        if not is_symbol(symbol):
            raise BridgeError("WATCHLIST_TRANSITION_INVALID")
        stamp = utc_timestamp(now_ms)
        fingerprint = digest(["WATCHLIST_UNDO_V1", episode_id, symbol, note])
        with self._write_db(schema=_SCHEMA + _UNDO_SCHEMA) as db:
            self._ensure_undo_tables(db)
            old_request = db.execute(
                "SELECT fingerprint, response FROM watchlist_requests WHERE actor_principal=? AND idempotency_key=?",
                (actor_principal, idempotency_key),
            ).fetchone()
            if old_request is not None:
                if old_request["fingerprint"] != fingerprint:
                    raise BridgeError("WATCHLIST_IDEMPOTENCY_CONFLICT")
                return json.loads(old_request["response"])
            prior = db.execute("SELECT * FROM watchlist WHERE episode_id=?", (episode_id,)).fetchone()
            if prior is not None and prior["symbol"] != symbol:
                raise BridgeError("WATCHLIST_EPISODE_SYMBOL_CONFLICT")
            prior_undo = db.execute(
                "SELECT * FROM watchlist_attention_undo_v1 WHERE episode_id=?", (episode_id,),
            ).fetchone()
            latest_ts = max(
                prior["updated_utc"] if prior is not None else "",
                prior_undo["cleared_utc"] if prior_undo is not None else "",
            )
            if latest_ts and stamp < latest_ts:
                raise BridgeError("WATCHLIST_TRANSITION_STALE")
            if prior is None or (prior_undo is not None and prior_undo["cleared_utc"] >= prior["updated_utc"]):
                record = {
                    "episode_id": episode_id, "symbol": symbol, "attention_state": "UNTRACKED",
                    "prior_state": prior_undo["prior_state"] if prior_undo else "UNTRACKED",
                    "actor_principal": actor_principal, "idempotency_key": idempotency_key,
                    "note": note, "cleared_utc": prior_undo["cleared_utc"] if prior_undo else stamp,
                }
            else:
                record = {
                    "episode_id": episode_id, "symbol": symbol, "attention_state": "UNTRACKED",
                    "prior_state": prior["state"], "actor_principal": actor_principal,
                    "idempotency_key": idempotency_key, "note": note, "cleared_utc": stamp,
                }
                db.execute(
                    """INSERT INTO watchlist_attention_undo_v1 VALUES (?,?,?,?,?,?,?)
                       ON CONFLICT(episode_id) DO UPDATE SET
                       symbol=excluded.symbol, prior_state=excluded.prior_state,
                       actor_principal=excluded.actor_principal, idempotency_key=excluded.idempotency_key,
                       note=excluded.note, cleared_utc=excluded.cleared_utc""",
                    (episode_id, symbol, prior["state"], actor_principal, idempotency_key, note, stamp),
                )
                db.execute(
                    "INSERT INTO watchlist_undo_history_v1(episode_id, entry) VALUES (?,?)",
                    (episode_id, json.dumps(record)),
                )
            db.execute(
                "INSERT INTO watchlist_requests VALUES (?,?,?,?)",
                (actor_principal, idempotency_key, fingerprint, json.dumps(record)),
            )
            return record

    def effective_attention(self, episode_id: str) -> tuple[str, str | None]:
        """Return (canonical_attention_state, updated_utc_or_None) honoring additive undo records."""
        if not self._present():
            return "UNTRACKED", None
        with self._read_db() as db:
            if not sqlite_table_exists(db, "watchlist"):
                return "UNTRACKED", None
            row = db.execute("SELECT state, updated_utc FROM watchlist WHERE episode_id=?", (episode_id,)).fetchone()
            undo = (
                db.execute("SELECT cleared_utc FROM watchlist_attention_undo_v1 WHERE episode_id=?", (episode_id,)).fetchone()
                if self._has_undo_tables(db) else None
            )
        if row is None:
            return "UNTRACKED", undo["cleared_utc"] if undo is not None else None
        if undo is not None and undo["cleared_utc"] >= row["updated_utc"]:
            return "UNTRACKED", undo["cleared_utc"]
        return RAW_TO_ATTENTION[row["state"]], row["updated_utc"]

    def attention_events(self, episode_id: str, *, limit: int = 10) -> tuple[dict, ...]:
        """Return chronological owner attention history including Follow/Skip/Intended/Undo."""
        if type(limit) is not int or not 1 <= limit <= 50:
            raise BridgeError("WATCHLIST_QUERY_INVALID")
        if not self._present():
            return ()
        events = []
        with self._read_db() as db:
            if not sqlite_table_exists(db, "watchlist_history"):
                return ()
            for row in db.execute(
                "SELECT entry FROM watchlist_history WHERE episode_id=? ORDER BY sequence ASC",
                (episode_id,),
            ).fetchall():
                item = json.loads(row["entry"])
                events.append({
                    "timestamp_utc": item["updated_utc"],
                    "episode_id": item["episode_id"],
                    "symbol": item["symbol"],
                    "raw_state": item["state"],
                    "attention_state": RAW_TO_ATTENTION[item["state"]],
                    "action": item["state"],
                    "source": "WATCHLIST_ATTENTION",
                    "note": item.get("note", ""),
                    "source_card_id": item.get("source_card_id"),
                })
            if self._has_undo_tables(db):
                for row in db.execute(
                    "SELECT entry FROM watchlist_undo_history_v1 WHERE episode_id=? ORDER BY sequence ASC",
                    (episode_id,),
                ).fetchall():
                    item = json.loads(row["entry"])
                    events.append({
                        "timestamp_utc": item["cleared_utc"],
                        "episode_id": item["episode_id"],
                        "symbol": item["symbol"],
                        "raw_state": "UNDO",
                        "attention_state": "UNTRACKED",
                        "action": "UNDO",
                        "source": "WATCHLIST_ATTENTION",
                        "note": item.get("note", ""),
                        "source_card_id": None,
                    })
        events.sort(key=lambda item: (item["timestamp_utc"], item["action"]))
        return tuple(events[-limit:])
