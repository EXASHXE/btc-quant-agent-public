# Hermes State Ownership & Portability Contract

Schema: `HERMES_STATE_BACKUP_V1`

## 1. Ownership Boundaries

- **Hermes State Root (`hermes.home`)**: Version-independent directory (default `/var/lib/hermes` under `linux_standard`, `/root/.hermes` under `legacy`, `$XDG_DATA_HOME/hermes/home` under `wsl2`). Stores Hermes runtime databases, sessions, and pinned plugins across Hermes upgrades without embedding release versions in data paths.
- **Hermes Release Root (`hermes.install_root` / `hermes.releases`)**: `hermes.install_root` is a version-independent POSIX symlink pointing into versioned directories under `hermes.releases`. Upgrades and rollbacks atomically replace only the symlink target.
- **QUANT Isolation**: QUANT business stores (`operator`, `radar`, `workspace`, `delivery`, `cache`, `logs`) and protected research/Holdout namespaces remain strictly disjoint from `hermes.home`.

## 2. Consistent Capture & Restore Rules

1. Every SQLite database (`*.db`, `*.sqlite`, `*.sqlite3`) under `hermes.home` is snapshotted via `sqlite3.Connection.backup()` (WAL-safe) and verified with `PRAGMA integrity_check == "ok"`.
2. Backup directories use `0700` permissions; archive files (`hermes-home-backup.tar`) use `0600` permissions with companion `hermes-home-backup.tar.sha256` and `backup-manifest.json`.
3. Restore refuses unverified backups, rejects path traversal/symlinks in archive members, and re-runs `PRAGMA integrity_check` on every restored SQLite database.
