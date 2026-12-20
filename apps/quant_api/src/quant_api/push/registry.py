"""Installation-bound UnifiedPush endpoint registry stored additively in terminal_app.sqlite."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from ..config import LOOPBACK_HOSTS
from ..terminal_store import TerminalStore
from .notifier import opaque

PUSH_INSTALLATIONS_TABLE = "push_installations"
INSTALLATION_STATUSES = frozenset(("REGISTERED", "ROTATED", "UNREGISTERED"))
_DISTRIBUTOR_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_MAX_ENDPOINT_LEN = 1024

PUSH_INSTALLATIONS_DDL = f"""CREATE TABLE IF NOT EXISTS {PUSH_INSTALLATIONS_TABLE} (
    installation_id TEXT PRIMARY KEY,
    distributor TEXT NOT NULL,
    endpoint_url TEXT NOT NULL,
    endpoint_sha256 TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
    rotated_from_sha256 TEXT,
    registered_ms INTEGER NOT NULL,
    last_receipt_ms INTEGER,
    status TEXT NOT NULL CHECK(status IN ('REGISTERED','ROTATED','UNREGISTERED'))
)"""


@dataclass(frozen=True, slots=True)
class ActivePushEndpoint:
    installation_id: str
    distributor: str
    endpoint_url: str
    endpoint_sha256: str
    status: str


def validate_distributor(value: str) -> str:
    if not isinstance(value, str) or not _DISTRIBUTOR_RE.fullmatch(value) or ".." in value:
        raise ValueError("INVALID_PUSH_DISTRIBUTOR")
    return value


def validate_push_endpoint(endpoint_url: str) -> str:
    """Validate a UnifiedPush endpoint URL (private HTTPS or loopback HTTP only).

    Rejects public HTTP, embedded credentials, query strings, fragments, path traversal,
    whitespace/control characters, and host-only URLs without a topic/endpoint path.
    """
    if (
        not isinstance(endpoint_url, str)
        or not endpoint_url
        or len(endpoint_url) > _MAX_ENDPOINT_LEN
        or any(ch.isspace() or ord(ch) < 32 for ch in endpoint_url)
    ):
        raise ValueError("INVALID_PUSH_ENDPOINT")
    parsed = urlsplit(endpoint_url)
    host = (parsed.hostname or "").lower()
    is_loopback_http = parsed.scheme == "http" and host in LOOPBACK_HOSTS
    if (
        (parsed.scheme != "https" and not is_loopback_http)
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("PRIVATE_HTTPS_OR_LOOPBACK_ENDPOINT_REQUIRED")
    normalized_path = parsed.path.rstrip("/")
    segments = [seg for seg in normalized_path.split("/") if seg]
    if not segments or any(seg in (".", "..") for seg in segments):
        raise ValueError("INVALID_PUSH_ENDPOINT_PATH")
    return endpoint_url.rstrip("/")


def endpoint_digest(endpoint_url: str) -> str:
    return hashlib.sha256(endpoint_url.encode("utf-8")).hexdigest()


def redact_endpoint(endpoint_url: str) -> str:
    """Return a non-secret redacted display form of a UnifiedPush endpoint URL."""
    parsed = urlsplit(endpoint_url)
    host = parsed.netloc or parsed.hostname or "unknown"
    tail = parsed.path.rstrip("/").rsplit("/", 1)[-1]
    suffix = tail[-4:] if len(tail) > 4 else ""
    return f"{parsed.scheme}://{host}/***{suffix}"


def ensure_push_installations_table(store: TerminalStore) -> None:
    """Create the additive push_installations table in terminal_app.sqlite if absent."""
    with store.write() as db:
        db.execute(PUSH_INSTALLATIONS_DDL)


class PushInstallationRegistry:
    """Short-transaction SQLite registry for installation-bound UnifiedPush endpoints."""

    def __init__(self, store: TerminalStore):
        self.store = store
        ensure_push_installations_table(store)

    def register(
        self,
        *,
        installation_id: str,
        distributor: str,
        endpoint_url: str,
        now_ms: int,
    ) -> dict[str, Any]:
        """Atomically register or rotate an installation's UnifiedPush endpoint."""
        safe_id = opaque(installation_id)
        safe_dist = validate_distributor(distributor)
        normalized_url = validate_push_endpoint(endpoint_url)
        if type(now_ms) is not int or now_ms <= 0:
            raise ValueError("INVALID_TIMESTAMP")
        sha256 = endpoint_digest(normalized_url)

        with self.store.write() as db:
            existing = db.execute(
                f"""SELECT endpoint_sha256, active, rotated_from_sha256, last_receipt_ms, status
                    FROM {PUSH_INSTALLATIONS_TABLE}
                    WHERE installation_id=?""",
                (safe_id,),
            ).fetchone()

            if existing is None:
                rotated_from = None
                status = "REGISTERED"
                last_receipt_ms = None
            else:
                prev_sha, prev_active, prev_rotated_from, last_receipt_ms, prev_status = existing
                if prev_sha != sha256:
                    rotated_from = prev_sha
                    status = "ROTATED"
                else:
                    rotated_from = prev_rotated_from
                    status = "REGISTERED" if not prev_active else prev_status

            db.execute(
                f"""INSERT INTO {PUSH_INSTALLATIONS_TABLE} (
                      installation_id, distributor, endpoint_url, endpoint_sha256,
                      active, rotated_from_sha256, registered_ms, last_receipt_ms, status
                    ) VALUES (?,?,?,?,1,?,?,?,?)
                    ON CONFLICT(installation_id) DO UPDATE SET
                      distributor=excluded.distributor,
                      endpoint_url=excluded.endpoint_url,
                      endpoint_sha256=excluded.endpoint_sha256,
                      active=1,
                      rotated_from_sha256=excluded.rotated_from_sha256,
                      registered_ms=excluded.registered_ms,
                      status=excluded.status""",
                (
                    safe_id,
                    safe_dist,
                    normalized_url,
                    sha256,
                    rotated_from,
                    now_ms,
                    last_receipt_ms,
                    status,
                ),
            )

        return {
            "installation_id": safe_id,
            "distributor": safe_dist,
            "endpoint_sha256": sha256,
            "endpoint_redacted": redact_endpoint(normalized_url),
            "active": True,
            "rotated_from_sha256": rotated_from,
            "registered_ms": now_ms,
            "last_receipt_ms": last_receipt_ms,
            "status": status,
        }

    def unregister(self, installation_id: str, now_ms: int) -> dict[str, Any] | None:
        """Mark an installation endpoint inactive/unregistered."""
        safe_id = opaque(installation_id)
        if type(now_ms) is not int or now_ms <= 0:
            raise ValueError("INVALID_TIMESTAMP")

        with self.store.write() as db:
            existing = db.execute(
                f"""SELECT distributor, endpoint_url, endpoint_sha256, rotated_from_sha256,
                           registered_ms, last_receipt_ms
                    FROM {PUSH_INSTALLATIONS_TABLE}
                    WHERE installation_id=?""",
                (safe_id,),
            ).fetchone()
            if existing is None:
                return None
            db.execute(
                f"""UPDATE {PUSH_INSTALLATIONS_TABLE}
                    SET active=0, status='UNREGISTERED'
                    WHERE installation_id=?""",
                (safe_id,),
            )

        return {
            "installation_id": safe_id,
            "distributor": existing[0],
            "endpoint_sha256": existing[2],
            "endpoint_redacted": redact_endpoint(existing[1]),
            "active": False,
            "rotated_from_sha256": existing[3],
            "registered_ms": int(existing[4]),
            "last_receipt_ms": existing[5],
            "status": "UNREGISTERED",
            "unregistered_ms": now_ms,
        }

    def record_receipt_activity(self, installation_id: str, receipt_ms: int) -> bool:
        """Record monotonic last_receipt_ms for an installation when authentic receipt arrives."""
        safe_id = opaque(installation_id)
        if type(receipt_ms) is not int or receipt_ms <= 0:
            raise ValueError("INVALID_TIMESTAMP")
        with self.store.write() as db:
            cur = db.execute(
                f"""UPDATE {PUSH_INSTALLATIONS_TABLE}
                    SET last_receipt_ms=CASE
                        WHEN last_receipt_ms IS NULL OR last_receipt_ms < ? THEN ?
                        ELSE last_receipt_ms
                    END
                    WHERE installation_id=?""",
                (receipt_ms, receipt_ms, safe_id),
            )
            return cur.rowcount > 0

    def list_active_endpoints(self) -> list[ActivePushEndpoint]:
        """Internal backend delivery query returning active verified UnifiedPush endpoints."""
        with self.store.read() as db:
            rows = db.execute(
                f"""SELECT installation_id, distributor, endpoint_url, endpoint_sha256, status
                    FROM {PUSH_INSTALLATIONS_TABLE}
                    WHERE active=1
                    ORDER BY registered_ms DESC, installation_id ASC"""
            ).fetchall()
        return [
            ActivePushEndpoint(
                installation_id=r[0],
                distributor=r[1],
                endpoint_url=r[2],
                endpoint_sha256=r[3],
                status=r[4],
            )
            for r in rows
        ]

    def list_installations(self, *, active_only: bool = False) -> list[dict[str, Any]]:
        """Return sanitized installation records (never exposing raw UnifiedPush endpoint URLs)."""
        with self.store.read() as db:
            rows = db.execute(
                f"""SELECT installation_id, distributor, endpoint_url, endpoint_sha256,
                           active, rotated_from_sha256, registered_ms, last_receipt_ms, status
                    FROM {PUSH_INSTALLATIONS_TABLE}
                    WHERE (? = 0 OR active = 1)
                    ORDER BY registered_ms DESC, installation_id ASC""",
                (1 if active_only else 0,),
            ).fetchall()
        return [
            {
                "installation_id": r[0],
                "distributor": r[1],
                "endpoint_sha256": r[3],
                "endpoint_redacted": redact_endpoint(r[2]),
                "active": bool(r[4]),
                "rotated_from_sha256": r[5],
                "registered_ms": int(r[6]),
                "last_receipt_ms": r[7],
                "status": r[8],
            }
            for r in rows
        ]

    def get_installation(self, installation_id: str) -> dict[str, Any] | None:
        safe_id = opaque(installation_id)
        with self.store.read() as db:
            row = db.execute(
                f"""SELECT installation_id, distributor, endpoint_url, endpoint_sha256,
                           active, rotated_from_sha256, registered_ms, last_receipt_ms, status
                    FROM {PUSH_INSTALLATIONS_TABLE}
                    WHERE installation_id=?""",
                (safe_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "installation_id": row[0],
            "distributor": row[1],
            "endpoint_sha256": row[3],
            "endpoint_redacted": redact_endpoint(row[2]),
            "active": bool(row[4]),
            "rotated_from_sha256": row[5],
            "registered_ms": int(row[6]),
            "last_receipt_ms": row[7],
            "status": row[8],
        }
