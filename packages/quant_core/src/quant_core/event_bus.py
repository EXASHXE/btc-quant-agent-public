"""Durable, bounded, local queue for immutable CandidateEventV1 payloads."""

import json
import os
import re
import secrets
import stat
from contextlib import contextmanager
from dataclasses import dataclass, fields
from pathlib import Path

from quant_transport.budget import secure_database
from quant_transport.scope import open_directory, secure_dir_stat
from quant_transport.sqlite_util import (
    RADAR_OPS_DOMAIN_APP_ID,
    RADAR_OPS_DOMAIN_DB,
    RADAR_OPS_DOMAIN_USER_VERSION,
    ensure_domain_schema,
    open_rw_sqlite,
)

from .model import encode
from .monitoring_contracts import (
    CandidateEventV1,
    utc_milliseconds,
    utc_timestamp,
    validate_candidate_event_v1,
)

APP_ID = 0x51494531
DAY_MS = 86_400_000
MAX_PAYLOAD_BYTES = 2048
MAX_ADVISORY_BYTES = 4096
SCHEMA_VERSION = 3
MAX_DAILY_CALLS = 48
MAX_COOLDOWN_SECONDS = 86_400
MAX_LEASE_MS = 60_000
MAX_DB_BYTES = 64 * 1024 * 1024
DDL = """
CREATE TABLE IF NOT EXISTS candidate_events (
    event_id TEXT PRIMARY KEY,
    symbol TEXT NOT NULL,
    tick_utc TEXT NOT NULL,
    event_type TEXT NOT NULL,
    source_card_id TEXT NOT NULL,
    source_publication_sha256 TEXT NOT NULL,
    market_status TEXT NOT NULL,
    cooldown_key TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('PENDING','DISPATCHED','REJECTED','EXPIRED','READY_FOR_DELIVERY')),
    created_utc TEXT NOT NULL,
    expires_utc TEXT NOT NULL,
    payload TEXT NOT NULL
) WITHOUT ROWID
"""

EVENT_INDEXES = (
    "CREATE INDEX IF NOT EXISTS event_cooldown ON candidate_events(cooldown_key,tick_utc)",
    "CREATE INDEX IF NOT EXISTS event_pending ON candidate_events(status,expires_utc)",
    "CREATE INDEX IF NOT EXISTS event_retention ON candidate_events(created_utc)",
)

GUARDIAN_DELIVERY_DDL = """CREATE TABLE IF NOT EXISTS guardian_deliveries (
    alert_id TEXT PRIMARY KEY,
    expires_ms INTEGER NOT NULL
) WITHOUT ROWID"""


CONSUMER_DDL = (
    """CREATE TABLE IF NOT EXISTS event_claims (
        event_id TEXT PRIMARY KEY REFERENCES candidate_events(event_id) ON DELETE CASCADE,
        token TEXT NOT NULL,
        leased_until_ms INTEGER NOT NULL,
        invoked INTEGER NOT NULL DEFAULT 0 CHECK (invoked IN (0,1)),
        reason TEXT,
        advisory TEXT
    ) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS event_invocations (
        event_id TEXT PRIMARY KEY,
        symbol TEXT NOT NULL,
        invoked_ms INTEGER NOT NULL
    ) WITHOUT ROWID""",
    "CREATE INDEX IF NOT EXISTS event_invocation_time ON event_invocations(invoked_ms)",
    "CREATE INDEX IF NOT EXISTS event_invocation_symbol ON event_invocations(symbol,invoked_ms)",
)
EVENT_BUS_ALL_DDL = (DDL, *EVENT_INDEXES, *CONSUMER_DDL, GUARDIAN_DELIVERY_DDL)


def advisory_outcome_fields(advisory: dict | None) -> dict[str, str]:
    """Report local verification independently of the external delivery ledger."""
    verification = advisory.get("verification_status") if type(advisory) is dict else None
    return {
        "advisory_status": verification if verification in ("VERIFIED", "REJECTED_FALLBACK") else "NOT_GENERATED",
        "delivery_status": "NOT_SENT",
    }


@dataclass(frozen=True, slots=True)
class EventClaim:
    event: CandidateEventV1
    token: str
    deadline_ms: int


@dataclass(frozen=True, slots=True)
class EventBusPolicy:
    enabled: bool = False
    cooldown_seconds: int = 1800
    ttl_seconds: int = 900
    max_pending: int = 256
    max_rows: int = 8192
    retention_seconds: int = 7 * 86_400

    def __post_init__(self):
        bounded = (
            (self.cooldown_seconds, 0, 7 * 86_400),
            (self.ttl_seconds, 1, 86_400),
            (self.max_pending, 1, 1024),
            (self.max_rows, 1, 8192),
            (self.retention_seconds, 1, 30 * 86_400),
        )
        if (type(self.enabled) is not bool
                or any(type(value) is not int or not lower <= value <= upper
                       for value, lower, upper in bounded)
                or self.max_pending > self.max_rows
                or self.retention_seconds < max(self.cooldown_seconds, self.ttl_seconds)):
            raise ValueError("INVALID_EVENT_BUS_POLICY")

    @classmethod
    def parse(cls, value):
        if type(value) is not dict or value.keys() - {field.name for field in fields(cls)}:
            raise ValueError("INVALID_EVENT_BUS_POLICY_FIELDS")
        return cls(**value)


class EventBus:
    """Durable producer queue and fenced, at-most-once advisory invocation.

    A lost unstarted lease can be reclaimed. Once quota has been charged,
    an interrupted invocation is never retried, even if its result is unknown.
    """

    def __init__(self, path: Path, policy: EventBusPolicy):
        if type(policy) is not EventBusPolicy or not policy.enabled:
            raise ValueError("EVENT_BUS_DISABLED")
        self.path = Path(path).absolute()
        self.policy = policy
        secure_database(self.path)
        with self._transaction(initialize=True):
            pass

    def _check_files(self, parent):
        for suffix in ("", "-journal", "-wal", "-shm"):
            try:
                info = os.stat(self.path.name + suffix, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                if not suffix:
                    raise
                continue
            if (suffix in ("-wal", "-shm") or not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid() or info.st_nlink != 1
                    or stat.S_IMODE(info.st_mode) != 0o600):
                raise ValueError("EVENT_BUS_FILE_PERMISSIONS")

    @contextmanager
    def _transaction(self, *, initialize=False):
        with open_directory(self.path.parent) as parent:
            secure_dir_stat(os.fstat(parent))
            self._check_files(parent)
            with open_rw_sqlite(
                self.path,
                mode="rw",
                timeout=3,
                synchronous="FULL",
                foreign_keys=True,
                temp_store_memory=True,
                require_delete_journal=True,
                begin="IMMEDIATE",
                error_cls=ValueError,
                error_code="EVENT_BUS_JOURNAL_MODE",
            ) as db:
                self._check_files(parent)
                page_size = db.execute("PRAGMA page_size").fetchone()[0]
                max_pages = MAX_DB_BYTES // page_size
                if db.execute(f"PRAGMA max_page_count={max_pages}").fetchone()[0] != max_pages:
                    raise ValueError("EVENT_BUS_FILE_SIZE")
                app = db.execute("PRAGMA application_id").fetchone()[0]
                version = db.execute("PRAGMA user_version").fetchone()[0]
                is_domain = self.path.name == RADAR_OPS_DOMAIN_DB or app == RADAR_OPS_DOMAIN_APP_ID
                if is_domain:
                    if initialize:
                        ensure_domain_schema(
                            db,
                            primary_app_id=RADAR_OPS_DOMAIN_APP_ID,
                            accepted_app_ids=(RADAR_OPS_DOMAIN_APP_ID,),
                            primary_user_version=RADAR_OPS_DOMAIN_USER_VERSION,
                            accepted_user_versions=(RADAR_OPS_DOMAIN_USER_VERSION,),
                            ddl=EVENT_BUS_ALL_DDL,
                            error_cls=ValueError,
                            error_code="EVENT_BUS_SCHEMA",
                        )
                    elif (app, version) != (RADAR_OPS_DOMAIN_APP_ID, RADAR_OPS_DOMAIN_USER_VERSION):
                        raise ValueError("EVENT_BUS_SCHEMA")
                else:
                    if (initialize and app == version == 0
                            and not db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()):
                        for statement in EVENT_BUS_ALL_DDL:
                            db.execute(statement)
                        db.execute(f"PRAGMA application_id={APP_ID}")
                        db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                        app, version = APP_ID, SCHEMA_VERSION
                    if initialize and (app, version) == (APP_ID, 1):
                        for statement in CONSUMER_DDL:
                            db.execute(statement)
                        version = 2
                    if initialize and (app, version) == (APP_ID, 2):
                        db.execute("CREATE TEMP TABLE prior_claims AS SELECT * FROM event_claims")
                        db.execute("DROP TABLE event_claims")
                        db.execute("ALTER TABLE candidate_events RENAME TO prior_events")
                        db.execute(DDL)
                        db.execute("INSERT INTO candidate_events SELECT * FROM prior_events")
                        db.execute("DROP TABLE prior_events")
                        for statement in (*EVENT_INDEXES, CONSUMER_DDL[0], GUARDIAN_DELIVERY_DDL):
                            db.execute(statement)
                        db.execute("INSERT INTO event_claims SELECT * FROM prior_claims")
                        db.execute("DROP TABLE prior_claims")
                        db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                        version = SCHEMA_VERSION
                    if (app, version) != (APP_ID, SCHEMA_VERSION):
                        raise ValueError("EVENT_BUS_SCHEMA")
                yield db
                self._check_files(parent)

    def _maintain(self, db, now_ms):
        now = utc_timestamp(now_ms)
        db.execute(
            """UPDATE event_claims SET reason=CASE invoked WHEN 1 THEN 'INVOCATION_UNCERTAIN' ELSE 'EVENT_EXPIRED' END
               WHERE reason IS NULL AND (
                 event_id IN (SELECT event_id FROM candidate_events WHERE status='PENDING' AND expires_utc<=?)
                 OR (invoked=1 AND leased_until_ms<=?))""", (now, now_ms),
        )
        db.execute(
            """UPDATE candidate_events SET status='EXPIRED' WHERE status='PENDING' AND
               (expires_utc<=? OR event_id IN (SELECT event_id FROM event_claims
                WHERE reason='INVOCATION_UNCERTAIN'))""", (now,),
        )
        db.execute("DELETE FROM event_claims WHERE invoked=0 AND reason IS NULL AND leased_until_ms<=?", (now_ms,))
        floor = now_ms - self.policy.retention_seconds * 1000
        if floor > 0:
            db.execute("DELETE FROM candidate_events WHERE status<>'PENDING' AND created_utc<=?",
                       (utc_timestamp(floor),))
        return now

    def publish(self, events, *, now_ms: int) -> dict[str, str]:
        """Atomically report ENQUEUED, DUPLICATE, COOLDOWN, STALE or a capacity limit."""
        results = {}
        with self._transaction() as db:
            now = self._maintain(db, now_ms)
            for event in events:
                if type(event) is not CandidateEventV1:
                    raise ValueError("CANDIDATE_EVENT_REQUIRED")
                results[event.event_id] = self._insert(db, event, now, now_ms)
        return results

    def _insert(self, db, event, now, now_ms):
        tick = utc_milliseconds(event.tick_utc)
        if utc_milliseconds(event.evaluated_utc) > now_ms:
            raise ValueError("FUTURE_CANDIDATE_EVENT")
        payload = encode(event.to_json_object())
        if len(payload.encode("utf-8")) > MAX_PAYLOAD_BYTES:
            raise ValueError("EVENT_PAYLOAD_TOO_LARGE")
        existing = db.execute("SELECT payload FROM candidate_events WHERE event_id=?", (event.event_id,)).fetchone()
        if existing:
            if existing[0] != payload:
                raise ValueError("EVENT_ID_BINDING_CONFLICT")
            return "DUPLICATE"
        expires = tick + self.policy.ttl_seconds * 1000
        if expires <= now_ms:
            return "STALE"
        prior = db.execute("SELECT max(tick_utc) FROM candidate_events WHERE cooldown_key=?",
                           (event.cooldown_key,)).fetchone()[0]
        if prior is not None and tick - utc_milliseconds(prior) < self.policy.cooldown_seconds * 1000:
            return "COOLDOWN"
        count, pending = db.execute(
            "SELECT count(*),coalesce(sum(status='PENDING'),0) FROM candidate_events"
        ).fetchone()
        if pending >= self.policy.max_pending:
            return "QUEUE_FULL"
        if count >= self.policy.max_rows:
            return "HISTORY_FULL"
        db.execute(
            "INSERT INTO candidate_events VALUES (?,?,?,?,?,?,?,?,'PENDING',?,?,?)",
            (event.event_id, event.symbol, event.tick_utc, event.event_type, event.source_card_id,
             event.source_publication_sha256, event.market_status, event.cooldown_key, now,
             utc_timestamp(expires), payload),
        )
        return "ENQUEUED"

    def cycle_metrics(self, *, now_ms, since_ms):
        with self._transaction() as db:
            self._maintain(db, now_ms)
            depth, oldest = db.execute(
                "SELECT count(*),min(created_utc) FROM candidate_events WHERE status='PENDING'",
            ).fetchone()
            calls = db.execute(
                "SELECT count(*) FROM event_invocations WHERE invoked_ms BETWEEN ? AND ?", (since_ms, now_ms),
            ).fetchone()[0]
            return depth, max(0, now_ms - utc_milliseconds(oldest)) // 1000 if oldest else 0, calls

    def pending(self, *, now_ms: int, limit: int = 32) -> tuple[CandidateEventV1, ...]:
        if type(limit) is not int or not 1 <= limit <= 1024:
            raise ValueError("INVALID_PENDING_LIMIT")
        with self._transaction() as db:
            self._maintain(db, now_ms)
            rows = db.execute(
                """SELECT payload FROM candidate_events WHERE status='PENDING' AND NOT EXISTS
                   (SELECT 1 FROM event_claims claim WHERE claim.event_id=candidate_events.event_id)
                   ORDER BY tick_utc,event_id LIMIT ?""",
                (limit,),
            )
            return tuple(validate_candidate_event_v1(json.loads(row[0])) for row in rows)

    def acknowledge(self, event_id: str, status: str, *, now_ms: int) -> bool:
        if status not in ("DISPATCHED", "REJECTED"):
            raise ValueError("INVALID_TERMINAL_STATUS")
        with self._transaction() as db:
            self._maintain(db, now_ms)
            changed = db.execute(
                """UPDATE candidate_events SET status=? WHERE event_id=? AND status='PENDING'
                   AND NOT EXISTS (SELECT 1 FROM event_claims WHERE event_id=?)""", (status, event_id, event_id),
            )
            return changed.rowcount == 1

    def claim(self, *, now_ms: int, lease_ms: int) -> EventClaim | None:
        if type(lease_ms) is not int or not 1 <= lease_ms <= MAX_LEASE_MS:
            raise ValueError("INVALID_EVENT_LEASE")
        with self._transaction() as db:
            now = self._maintain(db, now_ms)
            row = db.execute(
                """SELECT payload, expires_utc FROM candidate_events AS c WHERE status='PENDING'
                   AND created_utc<=? AND NOT EXISTS (SELECT 1 FROM event_claims WHERE event_id=c.event_id)
                   ORDER BY tick_utc,c.event_id LIMIT 1""", (now,),
            ).fetchone()
            if row is None:
                return None
            event = validate_candidate_event_v1(json.loads(row[0]))
            token = secrets.token_hex(16)
            deadline_ms = min(now_ms + lease_ms, utc_milliseconds(row[1]))
            db.execute("INSERT INTO event_claims(event_id,token,leased_until_ms) VALUES(?,?,?)",
                       (event.event_id, token, deadline_ms))
            return EventClaim(event, token, deadline_ms)

    @staticmethod
    def _owned_claim(db, claim):
        return db.execute(
            """SELECT l.invoked FROM event_claims AS l JOIN candidate_events AS c USING(event_id)
               WHERE l.event_id=? AND l.token=? AND l.leased_until_ms=? AND c.payload=? AND c.status='PENDING'""",
            (claim.event.event_id, claim.token, claim.deadline_ms, encode(claim.event.to_json_object())),
        ).fetchone()

    def reserve_invocation(self, claim: EventClaim, *, now_ms: int,
                           daily_cap: int, cooldown_seconds: int) -> str:
        """Fence the backend call and charge quota before any external effect."""
        if (type(daily_cap) is not int or not 1 <= daily_cap <= MAX_DAILY_CALLS
                or type(cooldown_seconds) is not int or not 0 <= cooldown_seconds <= MAX_COOLDOWN_SECONDS):
            raise ValueError("INVALID_INVOCATION_BUDGET")
        with self._transaction() as db:
            self._maintain(db, now_ms)
            owned = self._owned_claim(db, claim)
            if owned is None:
                return "LEASE_LOST"
            if owned[0]:
                return "ALREADY_RESERVED"
            latest = db.execute("SELECT max(invoked_ms) FROM event_invocations").fetchone()[0]
            if latest is not None and now_ms < latest:
                return "INVOCATION_CLOCK_REGRESSION"
            # Retain at least the active UTC day and every possible cooldown
            # across midnight, independently of candidate retention.
            day = now_ms // DAY_MS * DAY_MS
            db.execute("DELETE FROM event_invocations WHERE invoked_ms<?", (day - DAY_MS,))
            used = db.execute("SELECT count(*) FROM event_invocations WHERE invoked_ms>=?", (day,)).fetchone()[0]
            if used >= daily_cap:
                return "DAILY_CAP"
            prior = db.execute("SELECT max(invoked_ms) FROM event_invocations WHERE symbol=?",
                               (claim.event.symbol,)).fetchone()[0]
            if prior is not None and now_ms - prior < cooldown_seconds * 1000:
                return "SYMBOL_COOLDOWN"
            db.execute("INSERT INTO event_invocations VALUES(?,?,?)",
                       (claim.event.event_id, claim.event.symbol, now_ms))
            db.execute("UPDATE event_claims SET invoked=1 WHERE event_id=?", (claim.event.event_id,))
            return "RESERVED"

    def finish_claim(self, claim: EventClaim, status: str, reason: str, *,
                     now_ms: int, advisory: dict | None = None) -> bool:
        if status not in ("DISPATCHED", "REJECTED", "EXPIRED", "READY_FOR_DELIVERY"):
            raise ValueError("INVALID_TERMINAL_STATUS")
        if type(reason) is not str or re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", reason) is None:
            raise ValueError("INVALID_EVENT_OUTCOME_REASON")
        if advisory is not None and (type(advisory) is not dict or status == "EXPIRED"):
            raise ValueError("INVALID_ADVISORY_PAYLOAD")
        payload = encode(advisory) if advisory is not None else None
        if payload is not None and len(payload.encode("utf-8")) > MAX_ADVISORY_BYTES:
            raise ValueError("ADVISORY_PAYLOAD_TOO_LARGE")
        with self._transaction() as db:
            self._maintain(db, now_ms)
            owned = self._owned_claim(db, claim)
            if owned is None:
                return False
            if status == "DISPATCHED" and (not owned[0] or payload is None):
                raise ValueError("UNRESERVED_DISPATCH")
            db.execute("UPDATE event_claims SET reason=?,advisory=? WHERE event_id=?",
                       (reason, payload, claim.event.event_id))
            db.execute("UPDATE candidate_events SET status=? WHERE event_id=?", (status, claim.event.event_id))
            return True

    def reserve_guardian_delivery(self, alert_id: str, *, now_ms: int, expires_ms: int) -> bool:
        """Reserve one disclosure per alert across consumers and process restarts."""
        if (type(alert_id) is not str or re.fullmatch(r"[a-f0-9]{64}", alert_id) is None
                or not now_ms < expires_ms):
            return False
        with self._transaction() as db:
            db.execute("DELETE FROM guardian_deliveries WHERE expires_ms<=?", (now_ms,))
            return db.execute(
                "INSERT OR IGNORE INTO guardian_deliveries VALUES (?,?)", (alert_id, expires_ms),
            ).rowcount == 1

    def outcome(self, event_id: str, *, now_ms: int) -> dict | None:
        with self._transaction() as db:
            self._maintain(db, now_ms)
            row = db.execute(
                """SELECT c.status,l.reason,l.advisory FROM candidate_events AS c
                   LEFT JOIN event_claims AS l USING(event_id) WHERE c.event_id=?""", (event_id,),
            ).fetchone()
            if row is None:
                return None
            advisory = json.loads(row[2]) if row[2] is not None else None
            result = {"status": row[0], "reason": row[1], "advisory": advisory, **advisory_outcome_fields(advisory)}
            if row[0] == "READY_FOR_DELIVERY":
                result["delivery_status"] = "READY_FOR_DELIVERY"
            return result
