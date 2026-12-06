"""Durable human opportunity decisions and their source evidence."""

from dataclasses import asdict, dataclass
import json
from pathlib import Path

from quant_core.model import digest
from quant_core.monitoring_contracts import utc_timestamp
from quant_core.opportunity_triage import validate_opportunity_assessment_v1
from quant_core.review_storage import review_db
from quant_transport.routes import is_symbol

from .event_advisory import validate_event_advisory_v2
from .facade import BridgeError
from .review_privacy import private_text, stable_id

WATCHLIST_DB = "opportunity_watchlist.sqlite"
STATES = frozenset({"WATCH", "SKIP", "INTENDED_ACTION"})
INTENTION_NOTICE = "Human intention recorded. Exchange fill and realized PnL are unverified."
_APP_ID = 0x51574154
_SCHEMA = (
    """CREATE TABLE watchlist (
        episode_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, source_card_id TEXT NOT NULL,
        assessment_id TEXT, state TEXT NOT NULL CHECK(state IN ('WATCH','SKIP','INTENDED_ACTION')),
        actor_principal TEXT NOT NULL, idempotency_key TEXT NOT NULL, note TEXT NOT NULL,
        created_utc TEXT NOT NULL, updated_utc TEXT NOT NULL
    ) WITHOUT ROWID""",
    """CREATE TABLE watchlist_history (
        sequence INTEGER PRIMARY KEY, episode_id TEXT NOT NULL REFERENCES watchlist(episode_id),
        entry TEXT NOT NULL
    )""",
    "CREATE INDEX watchlist_history_episode ON watchlist_history(episode_id, sequence)",
    """CREATE TABLE watchlist_requests (
        actor_principal TEXT NOT NULL, idempotency_key TEXT NOT NULL,
        fingerprint TEXT NOT NULL, response TEXT NOT NULL, PRIMARY KEY(actor_principal, idempotency_key)
    ) WITHOUT ROWID""",
    """CREATE TABLE opportunity_details (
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

    def _present(self):
        return self.path.exists() or self.path.is_symlink()

    def transition(self, *, episode_id, symbol, source_card_id, assessment_id=None,
                   state, actor_principal, idempotency_key, note="", now_ms):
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
        with review_db(self.path, _APP_ID, schema=_SCHEMA) as db:
            old_request = db.execute(
                "SELECT fingerprint, response FROM watchlist_requests WHERE actor_principal=? AND idempotency_key=?",
                (actor_principal, idempotency_key),
            ).fetchone()
            if old_request is not None:
                if old_request["fingerprint"] != fingerprint:
                    raise BridgeError("WATCHLIST_IDEMPOTENCY_CONFLICT")
                return WatchlistEntry(**json.loads(old_request["response"]))

            prior = db.execute("SELECT * FROM watchlist WHERE episode_id=?", (episode_id,)).fetchone()
            if prior is not None and prior["symbol"] != symbol:
                raise BridgeError("WATCHLIST_EPISODE_SYMBOL_CONFLICT")
            if prior is not None and prior["state"] == state:
                entry = WatchlistEntry(**dict(prior))
            else:
                if prior is not None and stamp < prior["updated_utc"]:
                    raise BridgeError("WATCHLIST_TRANSITION_STALE")
                entry = WatchlistEntry(
                    episode_id, symbol, source_card_id, assessment_id, state, actor_principal, idempotency_key,
                    note, prior["created_utc"] if prior is not None else stamp, stamp,
                )
                fields = asdict(entry)
                db.execute(
                    f"""INSERT INTO watchlist VALUES ({', '.join('?' for _ in fields)})
                        ON CONFLICT(episode_id) DO UPDATE SET
                        {', '.join(f'{key}=excluded.{key}' for key in fields if key != 'episode_id')}""",
                    tuple(fields.values()),
                )
                db.execute("INSERT INTO watchlist_history(episode_id, entry) VALUES (?,?)",
                           (episode_id, json.dumps(fields)))
            db.execute("INSERT INTO watchlist_requests VALUES (?,?,?,?)",
                       (actor_principal, idempotency_key, fingerprint, json.dumps(asdict(entry))))
            return entry

    def history(self, episode_id, *, limit=None):
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 50):
            raise BridgeError("WATCHLIST_QUERY_INVALID")
        if not self._present():
            return ()
        with review_db(self.path, _APP_ID) as db:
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
        with review_db(self.path, _APP_ID) as db:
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
            validate_event_advisory_v2(json.loads(payloads[1]))
        with review_db(self.path, _APP_ID, schema=_SCHEMA) as db:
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
        with review_db(self.path, _APP_ID) as db:
            row = db.execute("SELECT assessment, advisory, advisory_public FROM opportunity_details WHERE source_card_id=?",
                             (card["card_id"],)).fetchone()
        if row is None:
            return None, None, False
        assessment = validate_opportunity_assessment_v1(json.loads(row["assessment"])) if row["assessment"] else None
        advisory = validate_event_advisory_v2(json.loads(row["advisory"])) if row["advisory"] else None
        for artifact in (assessment, advisory):
            if artifact is not None and (artifact.source_card_id != card["card_id"] or artifact.symbol != card["symbol"]):
                raise BridgeError("OPPORTUNITY_DETAILS_BINDING")
        return assessment, advisory, bool(row["advisory_public"])
