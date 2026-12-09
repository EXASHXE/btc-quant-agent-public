"""Consistent SQLite snapshot, state archive backup, and verified restore for Hermes home."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tarfile
from datetime import UTC, datetime
from pathlib import Path

BACKUP_SCHEMA = "HERMES_STATE_BACKUP_V1"
SQLITE_SUFFIXES = frozenset({".db", ".sqlite", ".sqlite3"})


class StateBackupError(ValueError):
    """Raised when Hermes state backup, verification, or restore fails."""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _check_sqlite_integrity(db_path: Path) -> str:
    uri = f"file:{db_path}?mode=ro"
    with sqlite3.connect(uri, uri=True) as conn:
        row = conn.execute("PRAGMA integrity_check").fetchone()
    if not row or row[0] != "ok":
        raise StateBackupError(f"SQLite integrity check failed for {db_path}: {row}")
    return str(row[0])


def snapshot_sqlite_databases(state_root: Path, snapshot_dir: Path) -> list[dict[str, object]]:
    """Take consistent online SQLite backups via sqlite3.Connection.backup()."""
    state_root = state_root.resolve()
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(snapshot_dir, 0o700)
    records: list[dict[str, object]] = []
    for path in sorted(state_root.rglob("*")):
        if path.is_symlink() or not path.is_file() or path.suffix.lower() not in SQLITE_SUFFIXES:
            continue
        rel = path.relative_to(state_root).as_posix()
        safe_name = rel.replace("/", "__")
        dest = snapshot_dir / safe_name
        with sqlite3.connect(str(path)) as src, sqlite3.connect(str(dest)) as dst:
            src.backup(dst)
        os.chmod(dest, 0o600)
        integrity = _check_sqlite_integrity(dest)
        records.append({
            "relative_path": rel,
            "snapshot_file": safe_name,
            "size_bytes": dest.stat().st_size,
            "sha256": sha256_file(dest),
            "integrity": integrity,
        })
    return records


def create_state_backup(state_root: Path, backup_dir: Path) -> dict[str, object]:
    """Create a mode-0600 tar archive plus consistent SQLite snapshots and manifest."""
    state_root = state_root.resolve()
    if not state_root.is_dir():
        raise StateBackupError(f"state_root does not exist: {state_root}")
    backup_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(backup_dir, 0o700)

    snapshots_dir = backup_dir / "sqlite-snapshots"
    sqlite_records = snapshot_sqlite_databases(state_root, snapshots_dir)

    archive_name = "hermes-home-backup.tar"
    archive_path = backup_dir / archive_name
    with tarfile.open(archive_path, "w") as tar:
        for entry in sorted(state_root.rglob("*")):
            if entry.is_symlink():
                continue
            tar.add(entry, arcname=entry.relative_to(state_root).as_posix(), recursive=False)
    os.chmod(archive_path, 0o600)

    archive_sha = sha256_file(archive_path)
    sha_file = backup_dir / f"{archive_name}.sha256"
    sha_file.write_text(f"{archive_sha}  {archive_name}\n", encoding="ascii")
    os.chmod(sha_file, 0o600)

    manifest: dict[str, object] = {
        "schema": BACKUP_SCHEMA,
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "state_root": str(state_root),
        "archive": archive_name,
        "archive_size_bytes": archive_path.stat().st_size,
        "archive_sha256": archive_sha,
        "sqlite_databases": len(sqlite_records),
        "sqlite_integrity": "ALL_OK",
        "sqlite_records": sqlite_records,
    }
    manifest_path = backup_dir / "backup-manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(manifest_path, 0o600)
    return manifest


def verify_state_backup(backup_dir: Path) -> dict[str, object]:
    """Verify backup manifest, archive SHA256, and every SQLite snapshot."""
    manifest_path = backup_dir / "backup-manifest.json"
    if not manifest_path.is_file():
        raise StateBackupError("missing backup-manifest.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("schema") != BACKUP_SCHEMA:
        raise StateBackupError("unsupported backup manifest schema")

    archive_path = backup_dir / str(manifest["archive"])
    if not archive_path.is_file():
        raise StateBackupError("missing backup archive")
    actual_sha = sha256_file(archive_path)
    if actual_sha != manifest.get("archive_sha256"):
        raise StateBackupError("backup archive SHA256 mismatch")

    snapshots_dir = backup_dir / "sqlite-snapshots"
    records = manifest.get("sqlite_records", [])
    if not isinstance(records, list) or len(records) != manifest.get("sqlite_databases"):
        raise StateBackupError("sqlite_records count mismatch")
    for rec in records:
        snap = snapshots_dir / str(rec["snapshot_file"])
        if not snap.is_file():
            raise StateBackupError(f"missing SQLite snapshot: {snap.name}")
        if sha256_file(snap) != rec["sha256"]:
            raise StateBackupError(f"SQLite snapshot SHA256 mismatch: {snap.name}")
        _check_sqlite_integrity(snap)
    return manifest


def restore_state_backup(backup_dir: Path, target_dir: Path) -> dict[str, object]:
    """Verify backup and restore safely into an empty target directory."""
    manifest = verify_state_backup(backup_dir)
    if target_dir.exists() and any(target_dir.iterdir()):
        raise StateBackupError(f"restore target must be empty: {target_dir}")
    target_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(target_dir, 0o700)

    archive_path = backup_dir / str(manifest["archive"])
    with tarfile.open(archive_path, "r") as tar:
        for member in tar.getmembers():
            rel = Path(member.name)
            if rel.is_absolute() or ".." in rel.parts or member.issym() or member.islnk():
                raise StateBackupError(f"unsafe archive member rejected: {member.name}")
        tar.extractall(path=target_dir, filter="data")

    restored_dbs = 0
    for rec in manifest["sqlite_records"]:
        db_path = target_dir / str(rec["relative_path"])
        if not db_path.is_file():
            raise StateBackupError(f"restored SQLite database missing: {rec['relative_path']}")
        _check_sqlite_integrity(db_path)
        restored_dbs += 1
    return {
        "restored_to": str(target_dir),
        "archive_sha256": manifest["archive_sha256"],
        "sqlite_databases_verified": restored_dbs,
    }
