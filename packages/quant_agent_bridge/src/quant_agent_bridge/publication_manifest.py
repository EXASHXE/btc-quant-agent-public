"""Atomic QUANT-side READY manifests for complete multi-symbol Radar publications."""
from __future__ import annotations

import json
import re
import sqlite3
import time
from hashlib import sha256
from pathlib import Path

from quant_core.model import digest, encode
from quant_transport.budget import secure_database
from quant_transport.routes import DAILY_USE_SYMBOLS
from quant_transport.sqlite_util import (
    DELIVERY_DOMAIN_APP_ID,
    DELIVERY_DOMAIN_DB,
    DELIVERY_DOMAIN_USER_VERSION,
    open_readonly_sqlite,
    open_rw_sqlite,
    sqlite_table_exists,
)

from .outbox import ensure_delivery_domain_core

MANIFEST_DB_NAME = "advisory_v3_publications.sqlite"
MANIFEST_APP_ID = 0x5141504D
MANIFEST_SCHEMA_VERSION = 1
_SHA256 = re.compile(r"[0-9a-f]{64}")
MANIFEST_TABLE_DDL = """CREATE TABLE IF NOT EXISTS publication_manifests_v1 (
    generation_id TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK(status IN ('INCOMPLETE','READY')),
    source_publication_sha256 TEXT NOT NULL,
    source_scan_id INTEGER NOT NULL,
    bar_cutoff_venue_ms INTEGER NOT NULL,
    source_published_venue_ms INTEGER NOT NULL,
    expected_symbols TEXT NOT NULL,
    completed_symbols TEXT NOT NULL,
    card_ids TEXT NOT NULL,
    manifest_sha256 TEXT NOT NULL,
    created_ms INTEGER NOT NULL
) WITHOUT ROWID"""


def resolve_manifest_path(facade_or_state) -> Path:
    configured = getattr(facade_or_state, "publication_manifest_path", None)
    if configured is not None:
        return Path(configured)
    return Path(getattr(facade_or_state, "state", facade_or_state)) / DELIVERY_DOMAIN_DB


def canonical_expected_symbols(universe) -> tuple[str, ...]:
    expected = tuple(universe)
    if len(expected) == len(DAILY_USE_SYMBOLS) and set(expected) == set(DAILY_USE_SYMBOLS):
        return DAILY_USE_SYMBOLS
    return expected


class PublicationManifestError(ValueError):
    """A bounded QUANT publication-manifest error."""


class PublicationManifestStore:
    """Persist one immutable generation identity and atomically expose READY only when complete."""

    def __init__(self, path: str | Path):
        self.path = Path(path).absolute()
        self._is_domain_db = self.path.name == DELIVERY_DOMAIN_DB
        self._legacy_path = self.path.with_name(MANIFEST_DB_NAME)

    def _read_candidates(self) -> tuple[tuple[Path, int, int], ...]:
        if self._is_domain_db:
            return (
                (self.path, DELIVERY_DOMAIN_APP_ID, DELIVERY_DOMAIN_USER_VERSION),
                (self._legacy_path, MANIFEST_APP_ID, MANIFEST_SCHEMA_VERSION),
            )
        return ((self.path, MANIFEST_APP_ID, MANIFEST_SCHEMA_VERSION),)

    @staticmethod
    def _manifest(*, source_publication_sha256, source_scan_id, bar_cutoff_venue_ms,
                  source_published_venue_ms, expected_symbols, completed_symbols, card_ids):
        expected = tuple(expected_symbols)
        completed = tuple(completed_symbols)
        if (type(card_ids) is not dict or set(card_ids) != set(completed)
                or any(type(cid) is not str or not _SHA256.fullmatch(cid) for cid in card_ids.values())):
            raise PublicationManifestError("PUBLICATION_MANIFEST_CARD_BINDING")
        if (not expected or len(set(expected)) != len(expected)
                or any(type(value) is not str or not value for value in expected)
                or len(set(completed)) != len(completed)
                or any(value not in expected for value in completed)
                or type(source_publication_sha256) is not str or not _SHA256.fullmatch(source_publication_sha256)
                or type(source_scan_id) is not int or source_scan_id <= 0
                or type(bar_cutoff_venue_ms) is not int or bar_cutoff_venue_ms <= 0
                or type(source_published_venue_ms) is not int or source_published_venue_ms <= 0):
            raise PublicationManifestError("PUBLICATION_MANIFEST_INPUT_INVALID")
        status = "READY" if completed == expected else "INCOMPLETE"
        generation_id = digest([
            "QUANT_RADAR_PUBLICATION_GENERATION_V1", source_publication_sha256,
            source_scan_id, bar_cutoff_venue_ms, source_published_venue_ms, list(expected),
        ])
        body = {
            "schema": "QUANT_RADAR_PUBLICATION_MANIFEST_V1",
            "generation_id": generation_id,
            "status": status,
            "source_publication_sha256": source_publication_sha256,
            "source_scan_id": source_scan_id,
            "bar_cutoff_venue_ms": bar_cutoff_venue_ms,
            "source_published_venue_ms": source_published_venue_ms,
            "expected_symbols": list(expected),
            "completed_symbols": list(completed),
            "card_ids": card_ids,
        }
        return body | {"manifest_sha256": sha256(encode(body).encode("utf-8")).hexdigest()}

    def publish(self, *, source_publication_sha256, source_scan_id, bar_cutoff_venue_ms,
                source_published_venue_ms, expected_symbols, completed_symbols, card_ids):
        manifest = self._manifest(
            source_publication_sha256=source_publication_sha256,
            source_scan_id=source_scan_id,
            bar_cutoff_venue_ms=bar_cutoff_venue_ms,
            source_published_venue_ms=source_published_venue_ms,
            expected_symbols=expected_symbols,
            completed_symbols=completed_symbols,
            card_ids=card_ids,
        )
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if self._is_domain_db:
                secure_database(self.path)
            with open_rw_sqlite(
                self.path,
                mode="rw" if self._is_domain_db else "rwc",
                timeout=1.0,
                begin=True,
            ) as db:
                if self._is_domain_db:
                    ensure_delivery_domain_core(
                        db,
                        extra_ddl=(MANIFEST_TABLE_DDL,),
                        error_cls=PublicationManifestError,
                        error_code="PUBLICATION_MANIFEST_SCHEMA_UNSUPPORTED",
                    )
                else:
                    identity = db.execute("PRAGMA application_id").fetchone()[0]
                    version = db.execute("PRAGMA user_version").fetchone()[0]
                    if identity == 0:
                        if db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                            raise PublicationManifestError("PUBLICATION_MANIFEST_SCHEMA_CONFLICT")
                        db.execute(f"PRAGMA application_id={MANIFEST_APP_ID}")
                        db.execute(f"PRAGMA user_version={MANIFEST_SCHEMA_VERSION}")
                    elif identity != MANIFEST_APP_ID or version != MANIFEST_SCHEMA_VERSION:
                        raise PublicationManifestError("PUBLICATION_MANIFEST_SCHEMA_UNSUPPORTED")
                    db.execute(MANIFEST_TABLE_DDL)
                db.execute("""INSERT INTO publication_manifests_v1(
                    generation_id,status,source_publication_sha256,source_scan_id,
                    bar_cutoff_venue_ms,source_published_venue_ms,expected_symbols,
                    completed_symbols,card_ids,manifest_sha256,created_ms
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(generation_id) DO UPDATE SET
                    status=excluded.status,
                    expected_symbols=excluded.expected_symbols,
                    completed_symbols=excluded.completed_symbols,
                    card_ids=excluded.card_ids,
                    manifest_sha256=excluded.manifest_sha256,
                    created_ms=excluded.created_ms
                WHERE publication_manifests_v1.status!='READY'""", (
                    manifest["generation_id"], manifest["status"], manifest["source_publication_sha256"],
                    manifest["source_scan_id"], manifest["bar_cutoff_venue_ms"],
                    manifest["source_published_venue_ms"], json.dumps(manifest["expected_symbols"]),
                    json.dumps(manifest["completed_symbols"]), json.dumps(manifest["card_ids"], sort_keys=True),
                    manifest["manifest_sha256"],
                    time.time_ns() // 1_000_000,
                ))
        except PublicationManifestError:
            raise
        except (OSError, sqlite3.Error):
            raise PublicationManifestError("PUBLICATION_MANIFEST_WRITE_FAILED") from None
        return self.read_ready(manifest["generation_id"]) or manifest

    def publish_cards(self, cards, *, expected_symbols):
        """Publish the producer's completed, journal-verified cards for one scan."""
        if not cards:
            raise PublicationManifestError("PUBLICATION_MANIFEST_INPUT_INVALID")
        from ._primitives import card_evidence
        keys = ("source_publication_sha256", "source_scan_id",
                "bar_cutoff_venue_ms", "source_published_venue_ms")
        expected = tuple(expected_symbols)
        receipts = [card["evaluation_receipt"] for card in cards]
        identity = {key: receipts[0].get(key) for key in keys}
        symbols = [card["symbol"] for card in cards]
        if (len(set(symbols)) != len(symbols) or not set(symbols) <= set(expected)
                or any(any(r.get(key) != identity[key] for key in keys) for r in receipts)
                or any(card_evidence(card) != "GENUINE" for card in cards)):
            raise PublicationManifestError("PUBLICATION_MANIFEST_CARD_BINDING")
        return self.publish(**identity, expected_symbols=expected,
                            completed_symbols=[symbol for symbol in expected if symbol in symbols],
                            card_ids={card["symbol"]: card["card_id"] for card in cards})

    def read_ready(self, generation_id: str):
        if type(generation_id) is not str or not _SHA256.fullmatch(generation_id):
            return None
        for db_path, expected_app, expected_ver in self._read_candidates():
            if not db_path.is_file():
                continue
            try:
                with open_readonly_sqlite(db_path, timeout=0.25, row_factory=sqlite3.Row,
                                          app_id=expected_app, user_version=expected_ver) as db:
                    if not sqlite_table_exists(db, "publication_manifests_v1"):
                        continue
                    row = db.execute("SELECT * FROM publication_manifests_v1 WHERE generation_id=? AND status='READY'",
                                     (generation_id,)).fetchone()
                    if row is None:
                        return None
                    expected = json.loads(row["expected_symbols"])
                    completed = json.loads(row["completed_symbols"])
                    body = {
                        "schema": "QUANT_RADAR_PUBLICATION_MANIFEST_V1",
                        "generation_id": row["generation_id"], "status": row["status"],
                        "source_publication_sha256": row["source_publication_sha256"],
                        "source_scan_id": row["source_scan_id"],
                        "bar_cutoff_venue_ms": row["bar_cutoff_venue_ms"],
                        "source_published_venue_ms": row["source_published_venue_ms"],
                        "expected_symbols": expected, "completed_symbols": completed,
                        "card_ids": json.loads(row["card_ids"]),
                    }
                    if (expected != completed or set(body["card_ids"]) != set(expected)
                            or any(type(cid) is not str or not _SHA256.fullmatch(cid) for cid in body["card_ids"].values())
                            or sha256(encode(body).encode("utf-8")).hexdigest() != row["manifest_sha256"]):
                        return None
                    return body | {"manifest_sha256": row["manifest_sha256"]}
            except (OSError, sqlite3.Error, ValueError, TypeError):
                return None
        return None

    def latest_ready(self):
        """Read the newest committed complete generation, never an in-progress one."""
        for db_path, expected_app, expected_ver in self._read_candidates():
            if not db_path.is_file():
                continue
            try:
                with open_readonly_sqlite(db_path, timeout=0.25, app_id=expected_app,
                                          user_version=expected_ver) as db:
                    if not sqlite_table_exists(db, "publication_manifests_v1"):
                        continue
                    rows = db.execute(
                        "SELECT generation_id,source_published_venue_ms,source_scan_id "
                        "FROM publication_manifests_v1 WHERE status='READY' "
                        "ORDER BY source_published_venue_ms DESC,source_scan_id DESC LIMIT 2"
                    ).fetchall()
                if not rows or (len(rows) > 1 and rows[0][1:] == rows[1][1:]):
                    return None
                return self.read_ready(rows[0][0])
            except (OSError, sqlite3.Error, ValueError):
                return None
        return None
