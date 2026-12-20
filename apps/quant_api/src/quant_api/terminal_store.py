"""Terminal-owned short transactions, personal tokens, push receipts, commands, and AI storage."""

import hashlib
import json
import secrets
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from quant_transport.budget import secure_database
from quant_transport.sqlite_util import ensure_domain_schema, open_readonly_sqlite, open_rw_sqlite

APP_ID = 0x51544150
STATES = ("ATTEMPTED", "PROVIDER_ACK", "DEVICE_RECEIPT", "HUMAN_ACTION")
SCOPES = frozenset(("public_read", "private_read", "ai_advisory", "sim_command"))
MAX_EXPIRES_MS = (1 << 62) - 1  # Persistent non-expiring personal token sentinel
_UNSET = object()
BURNIN_TELEMETRY_TABLE = "pilot1_burnin_telemetry"
BURNIN_LIVE_SLOTS_TABLE = "pilot1_live_slots"
BURNIN_NOTIFICATION_OUTBOX_TABLE = "pilot1_notification_outbox"
OUTBOX_STATUSES = frozenset(("PENDING", "DELIVERED", "ATTEMPTED", "EXPIRED", "DEDUPLICATED"))
DDL = (
    "CREATE TABLE IF NOT EXISTS devices (device_id TEXT PRIMARY KEY, revoked INTEGER NOT NULL DEFAULT 0 CHECK(revoked IN (0,1)))",
    """CREATE TABLE IF NOT EXISTS tokens (token_hash TEXT PRIMARY KEY, device_id TEXT NOT NULL REFERENCES devices(device_id),
       scopes TEXT NOT NULL, expires_ms INTEGER NOT NULL, revoked INTEGER NOT NULL DEFAULT 0 CHECK(revoked IN (0,1)))""",
    """CREATE TABLE IF NOT EXISTS notifications (dedupe_key TEXT NOT NULL, revision INTEGER NOT NULL, expiry_ms INTEGER NOT NULL,
       severity TEXT NOT NULL CHECK(severity IN ('CRITICAL','OPPORTUNITY','INFO')), PRIMARY KEY(dedupe_key,revision))""",
    """CREATE TABLE IF NOT EXISTS receipts (dedupe_key TEXT NOT NULL, revision INTEGER NOT NULL, state TEXT NOT NULL CHECK(state IN ('ATTEMPTED','PROVIDER_ACK','DEVICE_RECEIPT','HUMAN_ACTION')),
       observed_ms INTEGER NOT NULL, evidence_id TEXT, PRIMARY KEY(dedupe_key,revision,state),
       FOREIGN KEY(dedupe_key,revision) REFERENCES notifications(dedupe_key,revision))""",
    """CREATE TABLE IF NOT EXISTS notification_retries (
       dedupe_key TEXT NOT NULL,
       revision INTEGER NOT NULL,
       attempts INTEGER NOT NULL DEFAULT 1 CHECK(attempts >= 1),
       last_attempt_ms INTEGER NOT NULL,
       PRIMARY KEY(dedupe_key,revision),
       FOREIGN KEY(dedupe_key,revision) REFERENCES notifications(dedupe_key,revision))""",
    """CREATE TABLE IF NOT EXISTS ai_episode_context (
       episode_id TEXT NOT NULL,
       revision INTEGER NOT NULL CHECK(revision >= 1),
       symbol TEXT,
       context_json TEXT NOT NULL,
       updated_ms INTEGER NOT NULL,
       expires_ms INTEGER NOT NULL,
       PRIMARY KEY(episode_id,revision))""",
    """CREATE TABLE IF NOT EXISTS ai_personal_memory (
       memory_id TEXT PRIMARY KEY,
       category TEXT NOT NULL,
       symbol TEXT,
       tags_json TEXT NOT NULL,
       lesson TEXT NOT NULL,
       error_pattern TEXT NOT NULL,
       linked_episode_id TEXT,
       linked_journal_id TEXT,
       origin TEXT NOT NULL CHECK(origin IN ('OWNER_APPROVED','REVIEW_CORRECTED')),
       approved_by_owner INTEGER NOT NULL CHECK(approved_by_owner = 1),
       created_ms INTEGER NOT NULL,
       updated_ms INTEGER NOT NULL,
       expires_ms INTEGER,
       revoked INTEGER NOT NULL DEFAULT 0 CHECK(revoked IN (0,1)),
       search_text TEXT NOT NULL,
       search_tags TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS ai_runs (
       run_id TEXT PRIMARY KEY,
       created_ms INTEGER NOT NULL,
       prompt_sha256 TEXT NOT NULL,
       provider TEXT NOT NULL,
       model TEXT NOT NULL,
       status TEXT NOT NULL,
       tool_rounds INTEGER NOT NULL CHECK(tool_rounds >= 0),
       tool_calls INTEGER NOT NULL CHECK(tool_calls >= 0),
       token_usage_source TEXT NOT NULL CHECK(token_usage_source IN ('provider','estimated','unknown')),
       prompt_tokens INTEGER,
       completion_tokens INTEGER,
       total_tokens INTEGER,
       estimated_cost_usdt TEXT,
       fallback_used INTEGER NOT NULL CHECK(fallback_used IN (0,1)),
       linked_episode_id TEXT,
       symbol TEXT,
       advisory_summary_json TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS execution_commands (
       idempotency_key TEXT PRIMARY KEY,
       command_id TEXT NOT NULL UNIQUE,
       command_type TEXT NOT NULL,
       schema_version TEXT NOT NULL,
       payload_sha256 TEXT NOT NULL,
       payload_json TEXT NOT NULL,
       submitted_by TEXT NOT NULL,
       submitted_ms INTEGER NOT NULL,
       status TEXT NOT NULL DEFAULT 'PENDING'
         CHECK(status IN ('PENDING','PROCESSED','REJECTED')),
       result_json TEXT)""",
    f"""CREATE TABLE IF NOT EXISTS {BURNIN_TELEMETRY_TABLE} (
       runner_id TEXT PRIMARY KEY,
       updated_ms INTEGER NOT NULL,
       last_slot_ms INTEGER,
       latest_venue_slot_ms INTEGER,
       cursor_lag_slots INTEGER,
       venue_clock_offset_ms INTEGER,
       venue_bracket_width_ms INTEGER,
       consecutive_errors INTEGER NOT NULL DEFAULT 0 CHECK(consecutive_errors >= 0),
       degraded_reason TEXT,
       last_slot_mode TEXT CHECK(last_slot_mode IS NULL OR last_slot_mode IN ('LIVE','BACKFILL')),
       live_slot_count INTEGER NOT NULL DEFAULT 0 CHECK(live_slot_count >= 0),
       backfill_slot_count INTEGER NOT NULL DEFAULT 0 CHECK(backfill_slot_count >= 0),
       last_live_slot_ms INTEGER,
       last_backfill_slot_ms INTEGER,
       last_live_completed_ms INTEGER,
       last_live_latency_ms INTEGER,
       catchup_mode TEXT,
       max_catchup_slots INTEGER)""",
    f"""CREATE TABLE IF NOT EXISTS {BURNIN_LIVE_SLOTS_TABLE} (
       slot_ms INTEGER PRIMARY KEY,
       expiry_ms INTEGER NOT NULL,
       status TEXT NOT NULL DEFAULT 'INFLIGHT' CHECK(status IN ('INFLIGHT','RECONCILED')),
       created_ms INTEGER NOT NULL,
       updated_ms INTEGER NOT NULL)""",
    f"""CREATE TABLE IF NOT EXISTS {BURNIN_NOTIFICATION_OUTBOX_TABLE} (
       dedupe_key TEXT NOT NULL,
       revision INTEGER NOT NULL CHECK(revision >= 1),
       slot_ms INTEGER NOT NULL,
       expiry_ms INTEGER NOT NULL,
       episode_id TEXT NOT NULL,
       symbol TEXT NOT NULL,
       direction TEXT NOT NULL CHECK(direction IN ('LONG','SHORT')),
       status TEXT NOT NULL DEFAULT 'PENDING'
         CHECK(status IN ('PENDING','DELIVERED','ATTEMPTED','EXPIRED','DEDUPLICATED')),
       created_ms INTEGER NOT NULL,
       updated_ms INTEGER NOT NULL,
       last_result TEXT,
       PRIMARY KEY(dedupe_key,revision))""",
)


class TerminalStore:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        secure_database(path)
        with self.write(initial=True) as db:
            ensure_domain_schema(db, primary_app_id=APP_ID, primary_user_version=1, ddl=DDL)
            # Ensure additive table exists on pre-existing INFRA-1 terminal_app.sqlite files.
            db.execute(DDL[-1])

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

    def issue(
        self,
        device_id: str = "owner",
        scopes=None,
        expires_ms: int | None = None,
        *,
        now_ms: int = 0,
        token_value: str | None = None,
    ):
        """Issue a simple persistent (or optionally expiring) personal token."""
        resolved_scopes = SCOPES if scopes is None else frozenset(scopes)
        if not resolved_scopes:
            resolved_scopes = SCOPES
        if not device_id or len(device_id) > 128:
            raise ValueError("INVALID_DEVICE")
        effective_expiry = MAX_EXPIRES_MS if expires_ms is None else expires_ms
        if type(effective_expiry) is not int or effective_expiry <= now_ms:
            raise ValueError("INVALID_TOKEN_GRANT")
        token = token_value if token_value is not None else secrets.token_urlsafe(32)
        if not isinstance(token, str) or not token.strip() or any(c.isspace() for c in token):
            raise ValueError("INVALID_TOKEN")
        with self.write() as db:
            db.execute("INSERT OR IGNORE INTO devices(device_id) VALUES (?)", (device_id,))
            if db.execute("SELECT revoked FROM devices WHERE device_id=?", (device_id,)).fetchone()[
                0
            ]:
                raise ValueError("DEVICE_REVOKED")
            db.execute(
                "INSERT INTO tokens(token_hash,device_id,scopes,expires_ms) VALUES (?,?,?,?)",
                (
                    self.hash_token(token),
                    device_id,
                    " ".join(sorted(resolved_scopes)),
                    effective_expiry,
                ),
            )
        return token

    @staticmethod
    def hash_token(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def lookup_principal(self, token, now_ms):
        with self.read() as db:
            row = db.execute(
                """SELECT t.scopes,t.expires_ms,t.revoked,d.revoked,t.device_id FROM tokens t
                JOIN devices d USING(device_id) WHERE t.token_hash=?""",
                (self.hash_token(token),),
            ).fetchone()
        if row is None:
            return "UNAVAILABLE", frozenset(), None
        if row[2] or row[3]:
            return "REVOKED", frozenset(), None
        if row[1] <= now_ms:
            return "UNAVAILABLE", frozenset(), None
        scopes = frozenset(row[0].split()) if row[0] else SCOPES
        return "AVAILABLE", scopes or SCOPES, row[4]

    def lookup(self, token, now_ms):
        state, scopes, _ = self.lookup_principal(token, now_ms)
        return state, scopes

    def revoke(self, token):
        with self.write() as db:
            db.execute("UPDATE tokens SET revoked=1 WHERE token_hash=?", (self.hash_token(token),))

    def revoke_device(self, device_id):
        with self.write() as db:
            db.execute("UPDATE devices SET revoked=1 WHERE device_id=?", (device_id,))

    def claim_notification(
        self,
        key,
        revision,
        expiry_ms,
        severity,
        now_ms,
        *,
        max_critical_attempts: int = 3,
    ):
        if type(max_critical_attempts) is not int or not 1 <= max_critical_attempts <= 10:
            raise ValueError("INVALID_RETRY_BOUND")
        with self.write() as db:
            newest = db.execute(
                "SELECT max(revision) FROM notifications WHERE dedupe_key=?", (key,)
            ).fetchone()[0]
            if newest is not None and newest > revision:
                return "SUPERSEDED"
            if newest == revision:
                existing = db.execute(
                    "SELECT expiry_ms, severity FROM notifications WHERE dedupe_key=? AND revision=?",
                    (key, revision),
                ).fetchone()
                if existing is not None and existing[1] == "CRITICAL" and severity == "CRITICAL":
                    acked = db.execute(
                        """SELECT 1 FROM receipts
                           WHERE dedupe_key=? AND revision=? AND state='PROVIDER_ACK'""",
                        (key, revision),
                    ).fetchone()
                    if acked is None:
                        if existing[0] <= now_ms:
                            return "EXPIRED"
                        attempted = db.execute(
                            """SELECT 1 FROM receipts
                               WHERE dedupe_key=? AND revision=? AND state='ATTEMPTED'""",
                            (key, revision),
                        ).fetchone()
                        if attempted is None:
                            return "EXPIRED"
                        retry_row = db.execute(
                            """SELECT attempts FROM notification_retries
                               WHERE dedupe_key=? AND revision=?""",
                            (key, revision),
                        ).fetchone()
                        attempts = int(retry_row[0]) if retry_row is not None else 1
                        if attempts >= max_critical_attempts:
                            return "RETRY_EXHAUSTED"
                        db.execute(
                            """INSERT INTO notification_retries(dedupe_key,revision,attempts,last_attempt_ms)
                               VALUES (?,?,?,?)
                               ON CONFLICT(dedupe_key,revision) DO UPDATE SET
                                 attempts=excluded.attempts,
                                 last_attempt_ms=excluded.last_attempt_ms""",
                            (key, revision, attempts + 1, now_ms),
                        )
                        return "ATTEMPTED"
                return "DEDUPLICATED"
            db.execute(
                "INSERT INTO notifications VALUES (?,?,?,?)", (key, revision, expiry_ms, severity)
            )
            if expiry_ms <= now_ms:
                return "EXPIRED"
            db.execute(
                "INSERT INTO receipts VALUES (?,?,?,?,?)", (key, revision, STATES[0], now_ms, None)
            )
            db.execute(
                "INSERT INTO notification_retries(dedupe_key,revision,attempts,last_attempt_ms) VALUES (?,?,?,?)",
                (key, revision, 1, now_ms),
            )
        return "ATTEMPTED"

    def record(self, key, revision, state, now_ms, evidence_id):
        """Record a push delivery/action receipt while preserving distinct 4-state provenance.

        - ``PROVIDER_ACK`` requires ``ATTEMPTED``.
        - ``DEVICE_RECEIPT`` requires ``PROVIDER_ACK`` (never fabricated).
        - ``HUMAN_ACTION`` is allowed after any of ``ATTEMPTED | PROVIDER_ACK | DEVICE_RECEIPT``
          so the owner can acknowledge directly in the terminal UI without forging ``DEVICE_RECEIPT``.
        """
        index = STATES.index(state)
        if not index or not evidence_id or len(evidence_id) > 200:
            raise ValueError("INVALID_RECEIPT")
        with self.write() as db:
            if state == "HUMAN_ACTION":
                prior_rows = db.execute(
                    """SELECT state, observed_ms FROM receipts
                       WHERE dedupe_key=? AND revision=?
                         AND state IN ('ATTEMPTED','PROVIDER_ACK','DEVICE_RECEIPT')""",
                    (key, revision),
                ).fetchall()
                if not prior_rows:
                    raise ValueError("RECEIPT_ORDER")
                latest_prior_ms = max(int(r[1]) for r in prior_rows)
                if now_ms < latest_prior_ms:
                    raise ValueError("RECEIPT_ORDER")
            else:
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

    def notification_attempts(self, key, revision) -> int:
        with self.read() as db:
            row = db.execute(
                "SELECT attempts FROM notification_retries WHERE dedupe_key=? AND revision=?",
                (key, revision),
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def list_notifications(
        self, *, unacknowledged_critical_only: bool = False, limit: int = 100
    ) -> list[dict]:
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("INVALID_NOTIFICATION_LIMIT")
        with self.read() as db:
            rows = db.execute(
                """SELECT n.dedupe_key, n.revision, n.expiry_ms, n.severity,
                          coalesce(r.attempts, 0) AS attempts
                   FROM notifications n
                   LEFT JOIN notification_retries r
                     ON r.dedupe_key = n.dedupe_key AND r.revision = n.revision
                   ORDER BY n.expiry_ms DESC, n.revision DESC
                   LIMIT ?""",
                (limit,),
            ).fetchall()
            receipt_rows = db.execute(
                "SELECT dedupe_key, revision, state, observed_ms FROM receipts"
            ).fetchall()

        receipt_map: dict[tuple[str, int], dict[str, int]] = {}
        for dkey, rev, state, obs_ms in receipt_rows:
            receipt_map.setdefault((dkey, rev), {})[state] = obs_ms

        items: list[dict] = []
        for dkey, rev, expiry_ms, severity, attempts in rows:
            obs_by_state = receipt_map.get((dkey, rev), {})
            ordered_states = [s for s in STATES if s in obs_by_state]
            acked = "HUMAN_ACTION" in obs_by_state
            unack_crit = severity == "CRITICAL" and not acked
            if unacknowledged_critical_only and not unack_crit:
                continue
            items.append(
                {
                    "dedupe_key": dkey,
                    "revision": rev,
                    "expiry_ms": expiry_ms,
                    "severity": severity,
                    "attempts": attempts,
                    "states": ordered_states,
                    "receipt_timestamps_ms": {s: obs_by_state[s] for s in ordered_states},
                    "latest_state": ordered_states[-1] if ordered_states else "EXPIRED",
                    "last_observed_ms": max(obs_by_state.values(), default=None),
                    "acknowledged": acked,
                    "unacknowledged_critical": unack_crit,
                }
            )
        return items

    # ------------------------------------------------------------------
    # Bounded Durable Command Boundary (quant-api sole writer)
    # ------------------------------------------------------------------
    def enqueue_command(
        self,
        *,
        idempotency_key: str,
        command_type: str,
        schema_version: str,
        payload_sha256: str,
        payload: dict[str, Any],
        submitted_by: str,
        submitted_ms: int,
    ) -> tuple[bool, dict[str, Any]]:
        """Persist an idempotent command in terminal_app.sqlite.

        Returns ``(created_new, record)``. Raises ``ValueError('IDEMPOTENCY_CONFLICT')``
        if the same ``idempotency_key`` was already submitted with a different payload digest.
        """
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
        with self.write() as db:
            existing = db.execute(
                """SELECT command_id, command_type, schema_version, payload_sha256,
                          payload_json, submitted_by, submitted_ms, status, result_json
                   FROM execution_commands WHERE idempotency_key=?""",
                (idempotency_key,),
            ).fetchone()
            if existing is not None:
                if existing[3] != payload_sha256:
                    raise ValueError("IDEMPOTENCY_CONFLICT")
                return False, {
                    "idempotency_key": idempotency_key,
                    "command_id": existing[0],
                    "command_type": existing[1],
                    "schema_version": existing[2],
                    "payload_sha256": existing[3],
                    "payload": json.loads(existing[4]),
                    "submitted_by": existing[5],
                    "submitted_ms": existing[6],
                    "status": existing[7],
                    "result": json.loads(existing[8]) if existing[8] else None,
                }
            command_id = f"cmd-{secrets.token_hex(8)}"
            db.execute(
                """INSERT INTO execution_commands (
                     idempotency_key, command_id, command_type, schema_version,
                     payload_sha256, payload_json, submitted_by, submitted_ms, status, result_json
                   ) VALUES (?,?,?,?,?,?,?,?,'PENDING',NULL)""",
                (
                    idempotency_key,
                    command_id,
                    command_type,
                    schema_version,
                    payload_sha256,
                    encoded,
                    submitted_by,
                    submitted_ms,
                ),
            )
        return True, {
            "idempotency_key": idempotency_key,
            "command_id": command_id,
            "command_type": command_type,
            "schema_version": schema_version,
            "payload_sha256": payload_sha256,
            "payload": payload,
            "submitted_by": submitted_by,
            "submitted_ms": submitted_ms,
            "status": "PENDING",
            "result": None,
        }

    def update_command_status(
        self,
        idempotency_key: str,
        *,
        status: str,
        result: dict[str, Any],
    ) -> None:
        encoded = json.dumps(result, sort_keys=True, separators=(",", ":"), allow_nan=False)
        with self.write() as db:
            db.execute(
                "UPDATE execution_commands SET status=?, result_json=? WHERE idempotency_key=?",
                (status, encoded, idempotency_key),
            )

    def list_commands(self, *, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self.read() as db:
            rows = db.execute(
                """SELECT idempotency_key, command_id, command_type, schema_version,
                          payload_sha256, payload_json, submitted_by, submitted_ms, status, result_json
                   FROM execution_commands
                   WHERE (? IS NULL OR status=?)
                   ORDER BY submitted_ms DESC, command_id DESC LIMIT ?""",
                (status, status, limit),
            ).fetchall()
        return [
            {
                "idempotency_key": r[0],
                "command_id": r[1],
                "command_type": r[2],
                "schema_version": r[3],
                "payload_sha256": r[4],
                "payload": json.loads(r[5]),
                "submitted_by": r[6],
                "submitted_ms": r[7],
                "status": r[8],
                "result": json.loads(r[9]) if r[9] else None,
            }
            for r in rows
        ]

    def list_commands_fifo_page(
        self,
        *,
        status: str | None = "PENDING",
        after_submitted_ms: int | None = None,
        after_rowid: int | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return one deterministic oldest-first FIFO page ordered by ``(submitted_ms, rowid)``."""
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("INVALID_COMMAND_LIMIT")
        if (after_submitted_ms is None) != (after_rowid is None):
            raise ValueError("INVALID_COMMAND_CURSOR")
        with self.read() as db:
            if after_submitted_ms is None:
                rows = db.execute(
                    """SELECT rowid, idempotency_key, command_id, command_type, schema_version,
                              payload_sha256, payload_json, submitted_by, submitted_ms, status, result_json
                       FROM execution_commands
                       WHERE (? IS NULL OR status=?)
                       ORDER BY submitted_ms ASC, rowid ASC
                       LIMIT ?""",
                    (status, status, limit),
                ).fetchall()
            else:
                rows = db.execute(
                    """SELECT rowid, idempotency_key, command_id, command_type, schema_version,
                              payload_sha256, payload_json, submitted_by, submitted_ms, status, result_json
                       FROM execution_commands
                       WHERE (? IS NULL OR status=?)
                         AND (submitted_ms > ? OR (submitted_ms = ? AND rowid > ?))
                       ORDER BY submitted_ms ASC, rowid ASC
                       LIMIT ?""",
                    (status, status, after_submitted_ms, after_submitted_ms, after_rowid, limit),
                ).fetchall()
        return [
            {
                "rowid": int(r[0]),
                "idempotency_key": r[1],
                "command_id": r[2],
                "command_type": r[3],
                "schema_version": r[4],
                "payload_sha256": r[5],
                "payload": json.loads(r[6]),
                "submitted_by": r[7],
                "submitted_ms": int(r[8]),
                "status": r[9],
                "result": json.loads(r[10]) if r[10] else None,
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # PILOT-1 Burn-In Telemetry & Durable Notification Outbox
    # ------------------------------------------------------------------
    def upsert_burnin_telemetry(
        self,
        *,
        updated_ms: int,
        runner_id: str = "pilot1_stage_a",
        last_slot_ms: int | None | object = _UNSET,
        latest_venue_slot_ms: int | None | object = _UNSET,
        cursor_lag_slots: int | None | object = _UNSET,
        venue_clock_offset_ms: int | None | object = _UNSET,
        venue_bracket_width_ms: int | None | object = _UNSET,
        consecutive_errors: int | object = _UNSET,
        degraded_reason: str | None | object = _UNSET,
        last_slot_mode: str | None | object = _UNSET,
        increment_live: bool = False,
        increment_backfill: bool = False,
        last_live_slot_ms: int | None | object = _UNSET,
        last_backfill_slot_ms: int | None | object = _UNSET,
        last_live_completed_ms: int | None | object = _UNSET,
        last_live_latency_ms: int | None | object = _UNSET,
        catchup_mode: str | None | object = _UNSET,
        max_catchup_slots: int | None | object = _UNSET,
    ) -> dict[str, Any]:
        """Atomically persist burn-in runner telemetry in terminal_app.sqlite."""
        with self.write() as db:
            prev = db.execute(
                f"""SELECT last_slot_ms, latest_venue_slot_ms, cursor_lag_slots,
                           venue_clock_offset_ms, venue_bracket_width_ms,
                           consecutive_errors, degraded_reason, last_slot_mode,
                           live_slot_count, backfill_slot_count,
                           last_live_slot_ms, last_backfill_slot_ms,
                           last_live_completed_ms, last_live_latency_ms,
                           catchup_mode, max_catchup_slots
                    FROM {BURNIN_TELEMETRY_TABLE}
                    WHERE runner_id=?""",
                (runner_id,),
            ).fetchone()

            def _resolve(val: Any, idx: int, default: Any = None) -> Any:
                if val is not _UNSET:
                    return val
                return prev[idx] if prev is not None else default

            record = {
                "runner_id": runner_id,
                "updated_ms": int(updated_ms),
                "last_slot_ms": _resolve(last_slot_ms, 0),
                "latest_venue_slot_ms": _resolve(latest_venue_slot_ms, 1),
                "cursor_lag_slots": _resolve(cursor_lag_slots, 2),
                "venue_clock_offset_ms": _resolve(venue_clock_offset_ms, 3),
                "venue_bracket_width_ms": _resolve(venue_bracket_width_ms, 4),
                "consecutive_errors": int(_resolve(consecutive_errors, 5, 0)),
                "degraded_reason": _resolve(degraded_reason, 6),
                "last_slot_mode": _resolve(last_slot_mode, 7),
                "live_slot_count": (int(prev[8]) if prev is not None else 0)
                + (1 if increment_live else 0),
                "backfill_slot_count": (int(prev[9]) if prev is not None else 0)
                + (1 if increment_backfill else 0),
                "last_live_slot_ms": _resolve(last_live_slot_ms, 10),
                "last_backfill_slot_ms": _resolve(last_backfill_slot_ms, 11),
                "last_live_completed_ms": _resolve(last_live_completed_ms, 12),
                "last_live_latency_ms": _resolve(last_live_latency_ms, 13),
                "catchup_mode": _resolve(catchup_mode, 14),
                "max_catchup_slots": _resolve(max_catchup_slots, 15),
            }
            db.execute(
                f"""INSERT INTO {BURNIN_TELEMETRY_TABLE} (
                      runner_id, updated_ms, last_slot_ms, latest_venue_slot_ms,
                      cursor_lag_slots, venue_clock_offset_ms, venue_bracket_width_ms,
                      consecutive_errors, degraded_reason, last_slot_mode,
                      live_slot_count, backfill_slot_count,
                      last_live_slot_ms, last_backfill_slot_ms,
                      last_live_completed_ms, last_live_latency_ms,
                      catchup_mode, max_catchup_slots
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(runner_id) DO UPDATE SET
                      updated_ms=excluded.updated_ms,
                      last_slot_ms=excluded.last_slot_ms,
                      latest_venue_slot_ms=excluded.latest_venue_slot_ms,
                      cursor_lag_slots=excluded.cursor_lag_slots,
                      venue_clock_offset_ms=excluded.venue_clock_offset_ms,
                      venue_bracket_width_ms=excluded.venue_bracket_width_ms,
                      consecutive_errors=excluded.consecutive_errors,
                      degraded_reason=excluded.degraded_reason,
                      last_slot_mode=excluded.last_slot_mode,
                      live_slot_count=excluded.live_slot_count,
                      backfill_slot_count=excluded.backfill_slot_count,
                      last_live_slot_ms=excluded.last_live_slot_ms,
                      last_backfill_slot_ms=excluded.last_backfill_slot_ms,
                      last_live_completed_ms=excluded.last_live_completed_ms,
                      last_live_latency_ms=excluded.last_live_latency_ms,
                      catchup_mode=excluded.catchup_mode,
                      max_catchup_slots=excluded.max_catchup_slots""",
                (
                    record["runner_id"],
                    record["updated_ms"],
                    record["last_slot_ms"],
                    record["latest_venue_slot_ms"],
                    record["cursor_lag_slots"],
                    record["venue_clock_offset_ms"],
                    record["venue_bracket_width_ms"],
                    record["consecutive_errors"],
                    record["degraded_reason"],
                    record["last_slot_mode"],
                    record["live_slot_count"],
                    record["backfill_slot_count"],
                    record["last_live_slot_ms"],
                    record["last_backfill_slot_ms"],
                    record["last_live_completed_ms"],
                    record["last_live_latency_ms"],
                    record["catchup_mode"],
                    record["max_catchup_slots"],
                ),
            )
        return record

    def read_burnin_telemetry(self, runner_id: str = "pilot1_stage_a") -> dict[str, Any] | None:
        with self.read() as db:
            row = db.execute(
                f"""SELECT runner_id, updated_ms, last_slot_ms, latest_venue_slot_ms,
                           cursor_lag_slots, venue_clock_offset_ms, venue_bracket_width_ms,
                           consecutive_errors, degraded_reason, last_slot_mode,
                           live_slot_count, backfill_slot_count,
                           last_live_slot_ms, last_backfill_slot_ms,
                           last_live_completed_ms, last_live_latency_ms,
                           catchup_mode, max_catchup_slots
                    FROM {BURNIN_TELEMETRY_TABLE}
                    WHERE runner_id=?""",
                (runner_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "runner_id": row[0],
            "updated_ms": int(row[1]),
            "last_slot_ms": row[2],
            "latest_venue_slot_ms": row[3],
            "cursor_lag_slots": row[4],
            "venue_clock_offset_ms": row[5],
            "venue_bracket_width_ms": row[6],
            "consecutive_errors": int(row[7]),
            "degraded_reason": row[8],
            "last_slot_mode": row[9],
            "live_slot_count": int(row[10]),
            "backfill_slot_count": int(row[11]),
            "last_live_slot_ms": row[12],
            "last_backfill_slot_ms": row[13],
            "last_live_completed_ms": row[14],
            "last_live_latency_ms": row[15],
            "catchup_mode": row[16],
            "max_catchup_slots": row[17],
        }

    def record_live_slot_inflight(self, slot_ms: int, expiry_ms: int, now_ms: int) -> None:
        with self.write() as db:
            db.execute(
                f"""INSERT OR IGNORE INTO {BURNIN_LIVE_SLOTS_TABLE}
                    (slot_ms, expiry_ms, status, created_ms, updated_ms)
                    VALUES (?,?,'INFLIGHT',?,?)""",
                (int(slot_ms), int(expiry_ms), int(now_ms), int(now_ms)),
            )

    def mark_live_slot_reconciled(self, slot_ms: int, now_ms: int) -> None:
        with self.write() as db:
            db.execute(
                f"""UPDATE {BURNIN_LIVE_SLOTS_TABLE}
                    SET status='RECONCILED', updated_ms=?
                    WHERE slot_ms=?""",
                (int(now_ms), int(slot_ms)),
            )

    def list_inflight_live_slots(self) -> list[dict[str, int]]:
        with self.read() as db:
            rows = db.execute(
                f"""SELECT slot_ms, expiry_ms, created_ms, updated_ms
                    FROM {BURNIN_LIVE_SLOTS_TABLE}
                    WHERE status='INFLIGHT'
                    ORDER BY slot_ms ASC"""
            ).fetchall()
        return [
            {
                "slot_ms": int(r[0]),
                "expiry_ms": int(r[1]),
                "created_ms": int(r[2]),
                "updated_ms": int(r[3]),
            }
            for r in rows
        ]

    def stage_notification_outbox(
        self,
        *,
        dedupe_key: str,
        revision: int,
        slot_ms: int,
        expiry_ms: int,
        episode_id: str,
        symbol: str,
        direction: str,
        now_ms: int,
    ) -> bool:
        with self.write() as db:
            cur = db.execute(
                f"""INSERT OR IGNORE INTO {BURNIN_NOTIFICATION_OUTBOX_TABLE} (
                      dedupe_key, revision, slot_ms, expiry_ms, episode_id,
                      symbol, direction, status, created_ms, updated_ms, last_result
                    ) VALUES (?,?,?,?,?,?,?,'PENDING',?,?,NULL)""",
                (
                    dedupe_key,
                    int(revision),
                    int(slot_ms),
                    int(expiry_ms),
                    episode_id,
                    symbol,
                    direction,
                    int(now_ms),
                    int(now_ms),
                ),
            )
            return cur.rowcount > 0

    def update_notification_outbox_status(
        self,
        dedupe_key: str,
        revision: int,
        *,
        status: str,
        last_result: str,
        now_ms: int,
    ) -> None:
        if status not in OUTBOX_STATUSES:
            raise ValueError("INVALID_OUTBOX_STATUS")
        with self.write() as db:
            db.execute(
                f"""UPDATE {BURNIN_NOTIFICATION_OUTBOX_TABLE}
                    SET status=?, last_result=?, updated_ms=?
                    WHERE dedupe_key=? AND revision=?""",
                (status, last_result, int(now_ms), dedupe_key, int(revision)),
            )

    def list_notification_outbox(
        self, *, status: str | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        with self.read() as db:
            rows = db.execute(
                f"""SELECT dedupe_key, revision, slot_ms, expiry_ms, episode_id,
                           symbol, direction, status, created_ms, updated_ms, last_result
                    FROM {BURNIN_NOTIFICATION_OUTBOX_TABLE}
                    WHERE (? IS NULL OR status=?)
                    ORDER BY slot_ms ASC, dedupe_key ASC, revision ASC
                    LIMIT ?""",
                (status, status, limit),
            ).fetchall()
        return [
            {
                "dedupe_key": r[0],
                "revision": int(r[1]),
                "slot_ms": int(r[2]),
                "expiry_ms": int(r[3]),
                "episode_id": r[4],
                "symbol": r[5],
                "direction": r[6],
                "status": r[7],
                "created_ms": int(r[8]),
                "updated_ms": int(r[9]),
                "last_result": r[10],
            }
            for r in rows
        ]

    def count_pending_notification_outbox(self) -> int:
        with self.read() as db:
            row = db.execute(
                f"SELECT count(*) FROM {BURNIN_NOTIFICATION_OUTBOX_TABLE} WHERE status='PENDING'"
            ).fetchone()
        return int(row[0]) if row is not None else 0
