"""Offline tests for Hermes state backup, SQLite WAL snapshot, verification, and restore."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

RUNTIME_FOUNDATION_DIR = Path(__file__).resolve().parents[1]
if str(RUNTIME_FOUNDATION_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_FOUNDATION_DIR))

from hermes_state import (
    BACKUP_SCHEMA,
    StateBackupError,
    create_state_backup,
    restore_state_backup,
    verify_state_backup,
)


def _create_wal_db(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
        conn.execute("INSERT INTO kv VALUES (?, ?)", ("release", value))
        conn.commit()


def test_state_backup_verify_and_restore_roundtrip(tmp_path):
    state_root = tmp_path / "hermes_home"
    state_root.mkdir(mode=0o700)
    _create_wal_db(state_root / "state.db", "olympus-1.0.0")
    _create_wal_db(state_root / "nested/sessions.sqlite", "session-ok")
    (state_root / "config.yaml").write_text("version: 54\n", encoding="utf-8")

    backup_dir = tmp_path / "backup"
    manifest = create_state_backup(state_root, backup_dir)
    assert manifest["schema"] == BACKUP_SCHEMA
    assert manifest["sqlite_databases"] == 2
    assert manifest["sqlite_integrity"] == "ALL_OK"
    assert (backup_dir / "hermes-home-backup.tar").stat().st_mode & 0o777 == 0o600

    verified = verify_state_backup(backup_dir)
    assert verified["archive_sha256"] == manifest["archive_sha256"]

    restored_dir = tmp_path / "restored"
    result = restore_state_backup(backup_dir, restored_dir)
    assert result["sqlite_databases_verified"] == 2
    with sqlite3.connect(str(restored_dir / "state.db")) as conn:
        assert conn.execute("SELECT v FROM kv WHERE k=?", ("release",)).fetchone() == ("olympus-1.0.0",)
    assert (restored_dir / "config.yaml").read_text(encoding="utf-8") == "version: 54\n"


def test_state_backup_detects_tampering_and_refuses_nonempty_restore(tmp_path):
    state_root = tmp_path / "hermes_home"
    state_root.mkdir(mode=0o700)
    _create_wal_db(state_root / "state.db", "v1")
    backup_dir = tmp_path / "backup"
    create_state_backup(state_root, backup_dir)

    nonempty = tmp_path / "nonempty"
    nonempty.mkdir()
    (nonempty / "existing.txt").write_text("keep", encoding="utf-8")
    with pytest.raises(StateBackupError, match="must be empty"):
        restore_state_backup(backup_dir, nonempty)

    archive = backup_dir / "hermes-home-backup.tar"
    archive.write_bytes(archive.read_bytes() + b"corrupt")
    with pytest.raises(StateBackupError, match="SHA256 mismatch"):
        verify_state_backup(backup_dir)
