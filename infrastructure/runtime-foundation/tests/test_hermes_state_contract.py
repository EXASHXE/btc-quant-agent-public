"""Offline tests for Hermes state backup, SQLite WAL snapshot, verification, and restore."""

from __future__ import annotations

import sqlite3
import sys
import tarfile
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


def test_state_backup_collision_free_snapshots_and_snapshot_backed_restore(tmp_path):
    state_root = tmp_path / "hermes_home"
    state_root.mkdir(mode=0o700)
    # Previously colliding names: a/b.db vs a__b.db
    _create_wal_db(state_root / "a/b.db", "nested-value")
    _create_wal_db(state_root / "a__b.db", "flat-value")
    (state_root / "config.yaml").write_text("version: 54\n", encoding="utf-8")

    backup_dir = tmp_path / "backup"
    manifest = create_state_backup(state_root, backup_dir)
    assert manifest["schema"] == BACKUP_SCHEMA
    assert manifest["sqlite_databases"] == 2
    assert manifest["sqlite_integrity"] == "ALL_OK"
    assert (backup_dir / "hermes-home-backup.tar").stat().st_mode & 0o777 == 0o600

    # Tar excludes raw SQLite files; restore comes from verified consistent snapshots
    with tarfile.open(backup_dir / "hermes-home-backup.tar", "r") as tar:
        names = tar.getnames()
    assert "config.yaml" in names
    assert "a/b.db" not in names
    assert "a__b.db" not in names

    verified = verify_state_backup(backup_dir)
    assert verified["archive_sha256"] == manifest["archive_sha256"]

    restored_dir = tmp_path / "restored"
    result = restore_state_backup(backup_dir, restored_dir)
    assert result["sqlite_databases_verified"] == 2
    with sqlite3.connect(str(restored_dir / "a/b.db")) as conn:
        assert conn.execute("SELECT v FROM kv WHERE k=?", ("release",)).fetchone() == ("nested-value",)
    with sqlite3.connect(str(restored_dir / "a__b.db")) as conn:
        assert conn.execute("SELECT v FROM kv WHERE k=?", ("release",)).fetchone() == ("flat-value",)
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


def test_r2_f01_vanishing_sqlite_sidecar_is_excluded_before_stat(tmp_path: Path, monkeypatch) -> None:
    """R2-F01: vanishing SQLite sidecar must be excluded before is_file/tar.add."""
    state_root = tmp_path / "hermes-state"
    state_root.mkdir()
    db_path = state_root / "state.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
        conn.execute("INSERT INTO kv VALUES (?, ?)", ("status", "ok"))
        conn.commit()

    vanished_wal = state_root / "state.db-wal"
    orig_rglob = Path.rglob
    orig_is_file = Path.is_file
    rglob_calls = 0

    def fake_rglob(self: Path, pattern: str):
        nonlocal rglob_calls
        items = list(orig_rglob(self, pattern))
        if self == state_root and pattern == "*":
            rglob_calls += 1
            if rglob_calls >= 2:
                items.append(vanished_wal)
        return iter(items)

    def fake_is_file(self: Path, *args, **kwargs):
        if self == vanished_wal:
            return True
        return orig_is_file(self, *args, **kwargs)

    monkeypatch.setattr(Path, "rglob", fake_rglob)
    monkeypatch.setattr(Path, "is_file", fake_is_file)

    backup_dir = tmp_path / "backup"
    manifest = create_state_backup(state_root, backup_dir)
    assert manifest["sqlite_databases"] == 1

    archive_file = backup_dir / manifest["archive"]
    with tarfile.open(archive_file, "r:*") as tf:
        names = tf.getnames()
    assert not any(n.endswith("state.db-wal") for n in names)
