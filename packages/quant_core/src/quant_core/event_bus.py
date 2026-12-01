"""Durable, bounded, local queue for immutable CandidateEventV1 payloads."""

from contextlib import closing, contextmanager
from dataclasses import dataclass, fields
import json
import os
from pathlib import Path
import sqlite3
import stat

from quant_transport.budget import secure_database
from quant_transport.scope import open_directory, secure_dir_stat

from .model import encode
from .monitoring_contracts import CandidateEventV1, utc_milliseconds, utc_timestamp, validate_candidate_event_v1

APP_ID = 0x51494531
DAY_MS = 86_400_000
MAX_PAYLOAD_BYTES = 2048
MAX_DB_BYTES = 64 * 1024 * 1024
DDL = """
CREATE TABLE candidate_events (
    event_id TEXT PRIMARY KEY,
    symbol TEXT NOT NULL,
    tick_utc TEXT NOT NULL,
    event_type TEXT NOT NULL,
    source_card_id TEXT NOT NULL,
    source_publication_sha256 TEXT NOT NULL,
    market_status TEXT NOT NULL,
    cooldown_key TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('PENDING','DISPATCHED','REJECTED','EXPIRED')),
    created_utc TEXT NOT NULL,
    expires_utc TEXT NOT NULL,
    payload TEXT NOT NULL
) WITHOUT ROWID
"""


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
    """FIFO pending reads and compare-and-set terminal acknowledgement.

    All dedup, cooldown and capacity checks share the insertion transaction.
    Terminal rows are held until the configured retention horizon for replay
    protection, then deleted so SQLite can reuse their pages.
    """

    def __init__(self, path: Path, policy: EventBusPolicy):
        if type(policy) is not EventBusPolicy or not policy.enabled:
            raise ValueError("EVENT_BUS_DISABLED")
        self.path = Path(path).absolute()
        self.policy = policy
        secure_database(self.path)
        with self._transaction(initialize=True):
            pass

    @contextmanager
    def _transaction(self, *, initialize=False):
        with open_directory(self.path.parent) as parent:
            secure_dir_stat(os.fstat(parent))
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

            with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=3)) as db, db:
                db.execute("PRAGMA trusted_schema=OFF")
                if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                    raise ValueError("EVENT_BUS_JOURNAL_MODE")
                db.execute("PRAGMA synchronous=FULL")
                db.execute("BEGIN IMMEDIATE")
                page_size = db.execute("PRAGMA page_size").fetchone()[0]
                max_pages = MAX_DB_BYTES // page_size
                if db.execute(f"PRAGMA max_page_count={max_pages}").fetchone()[0] != max_pages:
                    raise ValueError("EVENT_BUS_FILE_SIZE")
                app = db.execute("PRAGMA application_id").fetchone()[0]
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if (initialize and app == version == 0
                        and not db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()):
                    db.execute(DDL)
                    db.execute("CREATE INDEX event_cooldown ON candidate_events(cooldown_key,tick_utc)")
                    db.execute("CREATE INDEX event_pending ON candidate_events(status,expires_utc)")
                    db.execute("CREATE INDEX event_retention ON candidate_events(created_utc)")
                    db.execute(f"PRAGMA application_id={APP_ID}")
                    db.execute("PRAGMA user_version=1")
                elif (app, version) != (APP_ID, 1):
                    raise ValueError("EVENT_BUS_SCHEMA")
                yield db

    def _maintain(self, db, now_ms):
        now = utc_timestamp(now_ms)
        db.execute("UPDATE candidate_events SET status='EXPIRED' WHERE status='PENDING' AND expires_utc<=?", (now,))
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

    def pending(self, *, now_ms: int, limit: int = 32) -> tuple[CandidateEventV1, ...]:
        if type(limit) is not int or not 1 <= limit <= 1024:
            raise ValueError("INVALID_PENDING_LIMIT")
        with self._transaction() as db:
            self._maintain(db, now_ms)
            rows = db.execute(
                "SELECT payload FROM candidate_events WHERE status='PENDING' ORDER BY tick_utc,event_id LIMIT ?",
                (limit,),
            )
            return tuple(validate_candidate_event_v1(json.loads(row[0])) for row in rows)

    def acknowledge(self, event_id: str, status: str, *, now_ms: int) -> bool:
        if status not in ("DISPATCHED", "REJECTED"):
            raise ValueError("INVALID_TERMINAL_STATUS")
        with self._transaction() as db:
            self._maintain(db, now_ms)
            changed = db.execute(
                "UPDATE candidate_events SET status=? WHERE event_id=? AND status='PENDING'", (status, event_id),
            )
            return changed.rowcount == 1
