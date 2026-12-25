"""Device/token authentication and push notification receipt operations for TerminalStore."""

from __future__ import annotations

import hashlib
import secrets
from typing import Any

from .terminal_schema import MAX_EXPIRES_MS, SCOPES, STATES


class _TerminalAuthPushMixin:
    """Mixin implementing personal tokens, device revocation, notifications, and 4-state receipts."""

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
    def hash_token(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def lookup_principal(self, token: str, now_ms: int):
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

    def lookup(self, token: str, now_ms: int):
        state, scopes, _ = self.lookup_principal(token, now_ms)
        return state, scopes

    def revoke(self, token: str) -> None:
        with self.write() as db:
            db.execute("UPDATE tokens SET revoked=1 WHERE token_hash=?", (self.hash_token(token),))

    def revoke_device(self, device_id: str) -> None:
        with self.write() as db:
            db.execute("UPDATE devices SET revoked=1 WHERE device_id=?", (device_id,))

    def claim_notification(
        self,
        key: str,
        revision: int,
        expiry_ms: int,
        severity: str,
        now_ms: int,
        *,
        max_critical_attempts: int = 3,
    ) -> str:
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

    def record(self, key: str, revision: int, state: str, now_ms: int, evidence_id: str) -> None:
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

    def receipts(self, key: str, revision: int) -> tuple[str, ...]:
        with self.read() as db:
            rows = db.execute(
                "SELECT state FROM receipts WHERE dedupe_key=? AND revision=?", (key, revision)
            ).fetchall()
        return tuple(s for s in STATES if (s,) in rows)

    def notification_attempts(self, key: str, revision: int) -> int:
        with self.read() as db:
            row = db.execute(
                "SELECT attempts FROM notification_retries WHERE dedupe_key=? AND revision=?",
                (key, revision),
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def list_notifications(
        self, *, unacknowledged_critical_only: bool = False, limit: int = 100
    ) -> list[dict[str, Any]]:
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

        items: list[dict[str, Any]] = []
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
