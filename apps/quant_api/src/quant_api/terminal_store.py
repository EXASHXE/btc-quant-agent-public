"""Terminal-owned short transactions, token hashes and delivery evidence."""

import hashlib
import secrets
from contextlib import contextmanager
from pathlib import Path

from quant_transport.budget import secure_database
from quant_transport.sqlite_util import ensure_domain_schema, open_readonly_sqlite, open_rw_sqlite

APP_ID = 0x51544150
STATES = ("ATTEMPTED", "PROVIDER_ACK", "DEVICE_RECEIPT", "HUMAN_ACTION")
SCOPES = frozenset(("public_read", "private_read", "ai_advisory", "sim_command"))
DDL = (
    "CREATE TABLE IF NOT EXISTS devices (device_id TEXT PRIMARY KEY, revoked INTEGER NOT NULL DEFAULT 0 CHECK(revoked IN (0,1)))",
    """CREATE TABLE IF NOT EXISTS tokens (token_hash TEXT PRIMARY KEY, device_id TEXT NOT NULL REFERENCES devices(device_id),
       scopes TEXT NOT NULL, expires_ms INTEGER NOT NULL, revoked INTEGER NOT NULL DEFAULT 0 CHECK(revoked IN (0,1)))""",
    """CREATE TABLE IF NOT EXISTS notifications (dedupe_key TEXT NOT NULL, revision INTEGER NOT NULL, expiry_ms INTEGER NOT NULL,
       severity TEXT NOT NULL CHECK(severity IN ('CRITICAL','OPPORTUNITY','INFO')), PRIMARY KEY(dedupe_key,revision))""",
    """CREATE TABLE IF NOT EXISTS receipts (dedupe_key TEXT NOT NULL, revision INTEGER NOT NULL, state TEXT NOT NULL CHECK(state IN ('ATTEMPTED','PROVIDER_ACK','DEVICE_RECEIPT','HUMAN_ACTION')),
       observed_ms INTEGER NOT NULL, evidence_id TEXT, PRIMARY KEY(dedupe_key,revision,state),
       FOREIGN KEY(dedupe_key,revision) REFERENCES notifications(dedupe_key,revision))""",
)


class TerminalStore:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        secure_database(path)
        with self.write(initial=True) as db:
            ensure_domain_schema(db, primary_app_id=APP_ID, primary_user_version=1, ddl=DDL)

    @contextmanager
    def write(self, *, initial=False):
        with open_rw_sqlite(
            self.path,
            app_id=None if initial else APP_ID,
            user_version=None if initial else 1,
            require_delete_journal=True,
            foreign_keys=True,
            begin="IMMEDIATE",
        ) as db:
            yield db

    @contextmanager
    def read(self):
        with open_readonly_sqlite(
            self.path, app_id=APP_ID, user_version=1, require_delete_journal=True
        ) as db:
            yield db

    def issue(self, device_id, scopes, expires_ms, *, now_ms):
        scopes = frozenset(scopes)
        if not scopes or not scopes <= SCOPES or not now_ms < expires_ms <= now_ms + 86_400_000:
            raise ValueError("INVALID_TOKEN_GRANT")
        if not device_id or len(device_id) > 128:
            raise ValueError("INVALID_DEVICE")
        token = secrets.token_urlsafe(32)
        with self.write() as db:
            db.execute("INSERT OR IGNORE INTO devices(device_id) VALUES (?)", (device_id,))
            if db.execute("SELECT revoked FROM devices WHERE device_id=?", (device_id,)).fetchone()[
                0
            ]:
                raise ValueError("DEVICE_REVOKED")
            db.execute(
                "INSERT INTO tokens(token_hash,device_id,scopes,expires_ms) VALUES (?,?,?,?)",
                (self.hash_token(token), device_id, " ".join(sorted(scopes)), expires_ms),
            )
        return token

    @staticmethod
    def hash_token(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def lookup(self, token, now_ms):
        with self.read() as db:
            row = db.execute(
                """SELECT t.scopes,t.expires_ms,t.revoked,d.revoked FROM tokens t
                JOIN devices d USING(device_id) WHERE t.token_hash=?""",
                (self.hash_token(token),),
            ).fetchone()
        if row is None:
            return "UNAVAILABLE", frozenset()
        if row[2] or row[3]:
            return "REVOKED", frozenset()
        if row[1] <= now_ms:
            return "UNAVAILABLE", frozenset()
        scopes = frozenset(row[0].split())
        return (
            ("AVAILABLE", scopes) if scopes and scopes <= SCOPES else ("UNAVAILABLE", frozenset())
        )

    def revoke(self, token):
        with self.write() as db:
            db.execute("UPDATE tokens SET revoked=1 WHERE token_hash=?", (self.hash_token(token),))

    def revoke_device(self, device_id):
        with self.write() as db:
            db.execute("UPDATE devices SET revoked=1 WHERE device_id=?", (device_id,))

    def claim_notification(self, key, revision, expiry_ms, severity, now_ms):
        with self.write() as db:
            newest = db.execute(
                "SELECT max(revision) FROM notifications WHERE dedupe_key=?", (key,)
            ).fetchone()[0]
            if newest is not None and newest >= revision:
                return "DEDUPLICATED" if newest == revision else "SUPERSEDED"
            db.execute(
                "INSERT INTO notifications VALUES (?,?,?,?)", (key, revision, expiry_ms, severity)
            )
            if expiry_ms <= now_ms:
                # Persist the supersession tombstone without asserting an attempt.
                return "EXPIRED"
            db.execute(
                "INSERT INTO receipts VALUES (?,?,?,?,?)", (key, revision, STATES[0], now_ms, None)
            )
        return "ATTEMPTED"

    def record(self, key, revision, state, now_ms, evidence_id):
        index = STATES.index(state)
        if not index or not evidence_id or len(evidence_id) > 200:
            raise ValueError("INVALID_RECEIPT")
        with self.write() as db:
            prior = db.execute(
                "SELECT observed_ms FROM receipts WHERE dedupe_key=? AND revision=? AND state=?",
                (key, revision, STATES[index - 1]),
            ).fetchone()
            if prior is None or now_ms < prior[0]:
                raise ValueError("RECEIPT_ORDER")
            existing = db.execute(
                "SELECT evidence_id FROM receipts WHERE dedupe_key=? AND revision=? AND state=?",
                (key, revision, state),
            ).fetchone()
            if existing is not None:
                if existing[0] != evidence_id:
                    raise ValueError("RECEIPT_CONFLICT")
                return
            db.execute(
                "INSERT INTO receipts VALUES (?,?,?,?,?)",
                (key, revision, state, now_ms, evidence_id),
            )

    def receipts(self, key, revision):
        with self.read() as db:
            rows = db.execute(
                "SELECT state FROM receipts WHERE dedupe_key=? AND revision=?", (key, revision)
            ).fetchall()
        return tuple(s for s in STATES if (s,) in rows)
