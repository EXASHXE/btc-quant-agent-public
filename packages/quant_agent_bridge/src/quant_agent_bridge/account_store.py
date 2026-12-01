"""Append-only QACS SQLite snapshot store and strict 0600 local policy loader."""

from __future__ import annotations

import errno
import json
import os
import sqlite3
import stat
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from typing import Any

from quant_core.model import digest, encode
from quant_transport.budget import secure_database
from quant_transport.routes import SourceBlocked

from .account_model import (
    SHA256_RE,
    AccountSnapshotV1,
    compute_snapshot_digest,
    unconfigured_policy,
    validate_account_risk_policy,
    validate_account_snapshot,
)
from .facade import BridgeError

QACS_APP_ID = 0x51414353
QACS_USER_VERSION = 1
ACCOUNT_DB_NAME = "account_snapshots.sqlite"
POLICY_MAX_BYTES = 128 * 1024

SNAPSHOT_TABLE_DDL = (
    "CREATE TABLE account_snapshots (\n"
    "    seq INTEGER PRIMARY KEY,\n"
    "    snapshot_id TEXT NOT NULL UNIQUE,\n"
    "    source_lane TEXT NOT NULL CHECK(source_lane IN ('SYNTHETIC_FIXTURE','LAYER2_READONLY_SNAPSHOT')),\n"
    "    evidence_tag TEXT NOT NULL CHECK(evidence_tag IN ('SYNTHETIC_ACCOUNT_ONLY','PERSONAL_ACCOUNT_READONLY_GENUINE')),\n"
    "    captured_local_ms INTEGER NOT NULL CHECK(captured_local_ms > 0),\n"
    "    venue_update_ms INTEGER CHECK(venue_update_ms IS NULL OR venue_update_ms > 0),\n"
    "    payload TEXT NOT NULL,\n"
    "    payload_sha TEXT NOT NULL,\n"
    "    prior_sha TEXT,\n"
    "    chain_sha TEXT NOT NULL,\n"
    "    CHECK(\n"
    "        (source_lane = 'SYNTHETIC_FIXTURE' AND evidence_tag = 'SYNTHETIC_ACCOUNT_ONLY')\n"
    "        OR (source_lane = 'LAYER2_READONLY_SNAPSHOT' AND evidence_tag = 'PERSONAL_ACCOUNT_READONLY_GENUINE')\n"
    "    )\n"
    ")"
)
SNAPSHOT_INDEX_DDL = (
    "CREATE INDEX idx_account_snapshots_captured ON account_snapshots(captured_local_ms DESC, seq DESC)"
)
TRIGGER_UPDATE_DDL = (
    "CREATE TRIGGER lock_account_snapshots_UPDATE BEFORE UPDATE ON account_snapshots\n"
    "BEGIN SELECT RAISE(ABORT, 'QACS_APPEND_ONLY'); END"
)
TRIGGER_DELETE_DDL = (
    "CREATE TRIGGER lock_account_snapshots_DELETE BEFORE DELETE ON account_snapshots\n"
    "BEGIN SELECT RAISE(ABORT, 'QACS_APPEND_ONLY'); END"
)
EXPECTED_SCHEMA_SQL = {
    "account_snapshots": SNAPSHOT_TABLE_DDL,
    "idx_account_snapshots_captured": SNAPSHOT_INDEX_DDL,
    "lock_account_snapshots_UPDATE": TRIGGER_UPDATE_DDL,
    "lock_account_snapshots_DELETE": TRIGGER_DELETE_DDL,
}


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Forbidden JSON constant: {token}")


def _strict_json_loads(raw: str | bytes) -> Any:
    return json.loads(raw, parse_constant=_reject_json_constant)


def _open_verified_0600_file(
    path: Path,
    *,
    perm_error: str,
    missing_error: str,
    max_bytes: int | None = None,
) -> bytes | None:
    """Open regular single-link 0600 current-UID file with O_NOFOLLOW."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            raise BridgeError(missing_error) from exc
        if exc.errno == errno.ELOOP:
            raise BridgeError(perm_error) from exc
        raise BridgeError(perm_error) from exc

    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
        ):
            raise BridgeError(perm_error)
        if max_bytes is None:
            return None
        data = stream.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise BridgeError("ACCOUNT_POLICY_INVALID")
        return data


def load_account_risk_policy(path: Path | str | None) -> dict[str, Any]:
    """Load an operator-owned 0600 JSON policy file, or UNCONFIGURED_DEFAULTS when path is None."""
    if path is None:
        return unconfigured_policy()
    resolved = Path(path).absolute()
    raw = _open_verified_0600_file(
        resolved,
        perm_error="ACCOUNT_POLICY_PERMISSIONS",
        missing_error="ACCOUNT_POLICY_INVALID",
        max_bytes=POLICY_MAX_BYTES,
    )
    assert raw is not None
    try:
        parsed = _strict_json_loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise BridgeError("ACCOUNT_POLICY_INVALID") from exc
    return validate_account_risk_policy(parsed)


class AccountSnapshotStore:
    """Append-only hash-chained SQLite store (QACS) for AccountSnapshotV1 records."""

    def __init__(self, state_or_path: Path | str) -> None:
        target = Path(state_or_path).absolute()
        self.path = target if target.suffix == ".sqlite" else target / ACCOUNT_DB_NAME

    @contextmanager
    def _connect(self, *, write: bool = False):
        mode = "rw" if write else "ro"
        db = sqlite3.connect(self.path.as_uri() + f"?mode={mode}", uri=True, timeout=3)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            if write:
                db.execute("PRAGMA synchronous=FULL")
                db.execute("BEGIN IMMEDIATE")
            else:
                db.execute("PRAGMA query_only=ON")
                db.execute("BEGIN")
            yield db
            if write:
                db.commit()
        except BaseException:
            if write:
                db.rollback()
            raise
        finally:
            db.close()

    def _init_db(self) -> None:
        try:
            secure_database(self.path)
        except (SourceBlocked, OSError) as exc:
            raise BridgeError("ACCOUNT_SNAPSHOT_INTEGRITY_FAILURE") from exc
        with self._connect(write=True) as db:
            app_id = db.execute("PRAGMA application_id").fetchone()[0]
            if app_id == 0:
                if db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                    raise BridgeError("ACCOUNT_SNAPSHOT_INTEGRITY_FAILURE")
                db.execute(SNAPSHOT_TABLE_DDL)
                db.execute(SNAPSHOT_INDEX_DDL)
                db.execute(TRIGGER_UPDATE_DDL)
                db.execute(TRIGGER_DELETE_DDL)
                db.execute(f"PRAGMA application_id={QACS_APP_ID}")
                db.execute(f"PRAGMA user_version={QACS_USER_VERSION}")
            else:
                self._verify_schema(db)

    @staticmethod
    def _verify_schema(db: sqlite3.Connection) -> None:
        app_id = db.execute("PRAGMA application_id").fetchone()[0]
        user_ver = db.execute("PRAGMA user_version").fetchone()[0]
        if app_id != QACS_APP_ID or user_ver != QACS_USER_VERSION:
            raise BridgeError("ACCOUNT_SNAPSHOT_INTEGRITY_FAILURE")
        rows = {
            row["name"]: row["sql"]
            for row in db.execute(
                "SELECT name, sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'"
            )
        }
        if set(rows) != set(EXPECTED_SCHEMA_SQL):
            raise BridgeError("ACCOUNT_SNAPSHOT_INTEGRITY_FAILURE")
        for name, expected_sql in EXPECTED_SCHEMA_SQL.items():
            if rows[name] != expected_sql:
                raise BridgeError("ACCOUNT_SNAPSHOT_INTEGRITY_FAILURE")

    @staticmethod
    def _chain_digest(
        *,
        seq: int,
        snapshot_id: str,
        source_lane: str,
        evidence_tag: str,
        captured_local_ms: int,
        venue_update_ms: int | None,
        payload_sha: str,
        prior_sha: str | None,
    ) -> str:
        return digest(
            {
                "seq": seq,
                "snapshot_id": snapshot_id,
                "source_lane": source_lane,
                "evidence_tag": evidence_tag,
                "captured_local_ms": captured_local_ms,
                "venue_update_ms": venue_update_ms,
                "payload_sha": payload_sha,
                "prior_sha": prior_sha,
            }
        )

    def _verify_all_rows(self, db: sqlite3.Connection) -> list[tuple[sqlite3.Row, dict[str, Any]]]:
        expected_seq = 1
        prev_chain: str | None = None
        verified: list[tuple[sqlite3.Row, dict[str, Any]]] = []
        for row in db.execute("SELECT * FROM account_snapshots ORDER BY seq ASC"):
            if row["seq"] != expected_seq or row["prior_sha"] != prev_chain:
                raise BridgeError("ACCOUNT_SNAPSHOT_INTEGRITY_FAILURE")
            try:
                payload = _strict_json_loads(row["payload"])
            except ValueError as exc:
                raise BridgeError("ACCOUNT_SNAPSHOT_INTEGRITY_FAILURE") from exc
            if type(payload) is not dict:
                raise BridgeError("ACCOUNT_SNAPSHOT_INTEGRITY_FAILURE")
            try:
                computed_sha = compute_snapshot_digest(payload)
            except BridgeError as exc:
                raise BridgeError("ACCOUNT_SNAPSHOT_INTEGRITY_FAILURE") from exc
            provenance = payload.get("provenance")
            if (
                computed_sha != row["payload_sha"]
                or computed_sha != row["snapshot_id"]
                or payload.get("snapshot_id") != row["snapshot_id"]
                or type(provenance) is not dict
                or provenance.get("snapshot_sha256") != row["snapshot_id"]
                or provenance.get("source_lane") != row["source_lane"]
                or provenance.get("evidence_tag") != row["evidence_tag"]
                or payload.get("captured_local_ms") != row["captured_local_ms"]
                or payload.get("venue_update_ms") != row["venue_update_ms"]
            ):
                raise BridgeError("ACCOUNT_SNAPSHOT_INTEGRITY_FAILURE")

            expected_chain = self._chain_digest(
                seq=row["seq"],
                snapshot_id=row["snapshot_id"],
                source_lane=row["source_lane"],
                evidence_tag=row["evidence_tag"],
                captured_local_ms=row["captured_local_ms"],
                venue_update_ms=row["venue_update_ms"],
                payload_sha=row["payload_sha"],
                prior_sha=row["prior_sha"],
            )
            if row["chain_sha"] != expected_chain:
                raise BridgeError("ACCOUNT_SNAPSHOT_INTEGRITY_FAILURE")
            verified.append((row, payload))
            prev_chain = row["chain_sha"]
            expected_seq += 1
        return verified

    def _read_verified_rows(self) -> list[tuple[sqlite3.Row, dict[str, Any]]]:
        _open_verified_0600_file(
            self.path,
            perm_error="ACCOUNT_SNAPSHOT_INTEGRITY_FAILURE",
            missing_error="ACCOUNT_STORE_UNAVAILABLE",
        )
        try:
            with self._connect(write=False) as db:
                self._verify_schema(db)
                return self._verify_all_rows(db)
        except BridgeError:
            raise
        except (sqlite3.Error, ValueError, TypeError, KeyError, OSError) as exc:
            raise BridgeError("ACCOUNT_SNAPSHOT_INTEGRITY_FAILURE") from exc

    def append(self, snapshot: AccountSnapshotV1 | dict[str, Any]) -> dict[str, Any]:
        """Validate and append a snapshot into QACS SQLite store; idempotent on exact match."""
        validated = validate_account_snapshot(snapshot)
        self._init_db()
        canonical_payload = encode(validated)
        payload_sha = validated["snapshot_id"]
        provenance = validated["provenance"]

        with self._connect(write=True) as db:
            self._verify_schema(db)
            verified = self._verify_all_rows(db)
            for _, existing_payload in verified:
                if existing_payload["snapshot_id"] == payload_sha:
                    if encode(existing_payload) == canonical_payload:
                        return deepcopy(existing_payload)
                    raise BridgeError("ACCOUNT_SNAPSHOT_INTEGRITY_FAILURE")

            next_seq = (verified[-1][0]["seq"] + 1) if verified else 1
            prior_sha = verified[-1][0]["chain_sha"] if verified else None
            chain_sha = self._chain_digest(
                seq=next_seq,
                snapshot_id=payload_sha,
                source_lane=provenance["source_lane"],
                evidence_tag=provenance["evidence_tag"],
                captured_local_ms=validated["captured_local_ms"],
                venue_update_ms=validated["venue_update_ms"],
                payload_sha=payload_sha,
                prior_sha=prior_sha,
            )
            db.execute(
                "INSERT INTO account_snapshots("
                "seq, snapshot_id, source_lane, evidence_tag, captured_local_ms, "
                "venue_update_ms, payload, payload_sha, prior_sha, chain_sha"
                ") VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    next_seq,
                    payload_sha,
                    provenance["source_lane"],
                    provenance["evidence_tag"],
                    validated["captured_local_ms"],
                    validated["venue_update_ms"],
                    canonical_payload,
                    payload_sha,
                    prior_sha,
                    chain_sha,
                ),
            )
        return deepcopy(validated)

    def latest(self) -> dict[str, Any]:
        """Read, verify integrity, and validate the newest snapshot."""
        rows = self._read_verified_rows()
        if not rows:
            raise BridgeError("ACCOUNT_SNAPSHOT_NOT_FOUND")
        latest_row = max(rows, key=lambda item: (item[0]["captured_local_ms"], item[0]["seq"]))
        return validate_account_snapshot(latest_row[1])

    def get(self, snapshot_id: str) -> dict[str, Any]:
        """Read, verify integrity, and validate one snapshot by 64-hex snapshot_id."""
        if type(snapshot_id) is not str or not SHA256_RE.fullmatch(snapshot_id):
            raise BridgeError("INVALID_ARGUMENT")
        rows = self._read_verified_rows()
        for _, payload in rows:
            if payload["snapshot_id"] == snapshot_id:
                return validate_account_snapshot(payload)
        raise BridgeError("ACCOUNT_SNAPSHOT_NOT_FOUND")

    def list_snapshots(self) -> list[dict[str, Any]]:
        """Read, verify integrity, and validate all snapshots newest-first."""
        rows = self._read_verified_rows()
        ordered = sorted(rows, key=lambda item: (item[0]["captured_local_ms"], item[0]["seq"]), reverse=True)
        return [validate_account_snapshot(payload) for _, payload in ordered]
