"""Regression tests for Astra R2 N1 (POSIX lock safety), N3 (pre-open Holdout guard), and N8 (0600 modes)."""

from __future__ import annotations

import os
import sqlite3
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest
from quant_api.feed_v2.store import HourlyFeatureCacheV2
from quant_api.pilot_feed import cli as pilot_cli
from quant_api.stores import ExecutionReader, ExecutionStore, TerminalStore
from quant_api.stores import _sqlite as api_sqlite

from quant_transport.budget import BudgetLedger, secure_database
from quant_transport.routes import SourceBlocked
from quant_transport.sqlite_util import (
    SEALED_FINAL_HOLDOUT_APP_ID,
    SealedHoldoutError,
    open_readonly_sqlite,
    open_rw_sqlite,
)


def _competing_begin_immediate(db_path: Path) -> str:
    return subprocess.check_output(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            "-c",
            (
                "import sqlite3, sys\n"
                "db = sqlite3.connect(sys.argv[1], timeout=0)\n"
                "try:\n"
                "    db.execute('BEGIN IMMEDIATE')\n"
                "except sqlite3.OperationalError as exc:\n"
                "    print(exc)\n"
                "else:\n"
                "    print('acquired')\n"
                "    db.rollback()\n"
                "db.close()\n"
            ),
            str(db_path),
        ],
        text=True,
    ).strip()


def _make_holdout_canaries(root: Path) -> tuple[Path, Path]:
    header_only = root / "sealed-header-only.sqlite"
    header_only.write_bytes(
        b"SQLite format 3\0" + bytes(52) + SEALED_FINAL_HOLDOUT_APP_ID.to_bytes(4, "big")
    )
    header_only.chmod(0o600)

    valid_db = root / "sealed-valid-db.sqlite"
    with sqlite3.connect(valid_db) as db:
        db.execute(f"PRAGMA application_id={SEALED_FINAL_HOLDOUT_APP_ID}")
        db.execute("CREATE TABLE canary(x)")
    db.close()
    valid_db.chmod(0o600)
    return header_only, valid_db


@pytest.mark.parametrize("store_cls", [TerminalStore, ExecutionStore])
def test_n1_secure_database_and_second_store_init_preserve_posix_lock(
    tmp_path: Path, store_cls: type[TerminalStore | ExecutionStore]
) -> None:
    store_dir = tmp_path / store_cls.__name__
    store_dir.mkdir(mode=0o700)
    db_path = store_dir / "domain.sqlite"
    store = store_cls(db_path)

    # Case 1: secure_database(path) called in another thread during an active write tx.
    with store.write():
        assert "locked" in _competing_begin_immediate(db_path).lower()
        with ThreadPoolExecutor(1) as pool:
            pool.submit(secure_database, db_path).result()
        assert "locked" in _competing_begin_immediate(db_path).lower()

    # Case 2: Second store constructor runs through init_domain_db -> secure_database
    # on another thread while an active write tx holds the POSIX lock.
    orig_secure = api_sqlite.secure_database
    after_state: dict[str, str] = {}

    def _checked_secure(path: Path) -> None:
        orig_secure(path)
        after_state["after"] = _competing_begin_immediate(db_path)
        raise InterruptedError("stop after secure_database")

    with store.write(), patch.object(api_sqlite, "secure_database", _checked_secure):
        assert "locked" in _competing_begin_immediate(db_path).lower()
        with ThreadPoolExecutor(1) as pool, pytest.raises(InterruptedError):
            pool.submit(store_cls, db_path).result()
        assert "locked" in after_state["after"].lower()
        assert "locked" in _competing_begin_immediate(db_path).lower()


def test_n1_feature_cache_concurrent_read_preserves_posix_lock(tmp_path: Path) -> None:
    db_path = tmp_path / "feature_cache.sqlite"
    cache = HourlyFeatureCacheV2(db_path)
    with open_rw_sqlite(
        db_path,
        mode="rw",
        require_delete_journal=True,
        begin="IMMEDIATE",
    ):
        assert "locked" in _competing_begin_immediate(db_path).lower()
        with ThreadPoolExecutor(1) as pool:
            assert pool.submit(cache.count_rows).result() == 0
        assert "locked" in _competing_begin_immediate(db_path).lower()


def test_n1_secure_database_rejects_symlinks_hardlinks_and_bad_modes(tmp_path: Path) -> None:
    private_dir = tmp_path / "private"
    private_dir.mkdir(mode=0o700)

    target = private_dir / "real.sqlite"
    secure_database(target)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600

    # Symlink rejected without opening target
    symlink = private_dir / "link.sqlite"
    symlink.symlink_to(target.name)
    with pytest.raises(SourceBlocked, match="LEDGER_FILE_PERMISSIONS"):
        secure_database(symlink)

    # Hardlink rejected (st_nlink == 2)
    hardlink = private_dir / "hardlink.sqlite"
    os.link(target, hardlink)
    try:
        with pytest.raises(SourceBlocked, match="LEDGER_FILE_PERMISSIONS"):
            secure_database(target)
    finally:
        hardlink.unlink()

    # Over-permissive existing file rejected
    target.chmod(0o644)
    with pytest.raises(SourceBlocked, match="LEDGER_FILE_PERMISSIONS"):
        secure_database(target)


def test_n3_preopen_holdout_guard_across_all_api_and_transport_boundaries(tmp_path: Path) -> None:
    private_root = tmp_path / "holdout-root"
    private_root.mkdir(mode=0o700)
    header_only, valid_db = _make_holdout_canaries(private_root)

    for canary in (header_only, valid_db):
        before = canary.read_bytes()
        calls = [
            lambda p=canary: _enter_exit(open_readonly_sqlite(p)),
            lambda p=canary: _enter_exit(open_rw_sqlite(p, mode="rw")),
            lambda p=canary: _enter_exit(open_rw_sqlite(p, mode="rwc")),
            lambda p=canary: TerminalStore(p),
            lambda p=canary: ExecutionStore(p),
            lambda p=canary: ExecutionReader(p).probe(),
            lambda p=canary: ExecutionReader(p).read_worker_state(),
            lambda p=canary: ExecutionReader(p).read_snapshot(),
            lambda p=canary: HourlyFeatureCacheV2(p),
            lambda p=canary: BudgetLedger(p, boot="test"),
        ]
        for fn in calls:
            with patch.object(sqlite3, "connect", wraps=sqlite3.connect) as spy:
                with pytest.raises(SealedHoldoutError, match="SEALED_FINAL_HOLDOUT"):
                    fn()
                assert spy.call_count == 0
            assert canary.read_bytes() == before


def test_n3_pilot_lease_rejects_sealed_holdout_before_connect(tmp_path: Path) -> None:
    header_only, valid_db = _make_holdout_canaries(tmp_path)
    for label, src in (("header", header_only), ("valid", valid_db)):
        state_root = tmp_path / f"pilot-{label}"
        state_root.mkdir(mode=0o700)
        lease_path = state_root / "pilot1_burnin.lock.sqlite"
        lease_path.write_bytes(src.read_bytes())
        lease_path.chmod(0o600)
        before = lease_path.read_bytes()
        with (
            patch.object(sqlite3, "connect", wraps=sqlite3.connect) as spy,
            patch.object(pilot_cli, "TerminalStore", side_effect=AssertionError("lease acquired")),
        ):
            with pytest.raises(SealedHoldoutError, match="SEALED_FINAL_HOLDOUT"):
                pilot_cli.main(["--state-root", str(state_root), "--trade-mode", "SIMULATION", "--once"])
            assert spy.call_count == 0
        assert lease_path.read_bytes() == before


def test_n3_preserves_normal_missing_and_corrupt_non_holdout_behavior(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist.sqlite"
    assert ExecutionReader(missing).probe() == {
        "read_only": True,
        "status": "UNAVAILABLE",
        "size_bytes": None,
    }
    with pytest.raises(sqlite3.OperationalError), open_readonly_sqlite(missing):
        pass

    corrupt = tmp_path / "corrupt-non-holdout.sqlite"
    corrupt.write_bytes(b"not a valid sqlite file at all")
    assert ExecutionReader(corrupt).probe() == {
        "read_only": True,
        "status": "UNAVAILABLE",
        "size_bytes": None,
    }


@pytest.mark.parametrize("mask", [0o022, 0o077])
def test_n8_explicit_0600_modes_independent_of_umask(tmp_path: Path, mask: int) -> None:
    old_mask = os.umask(mask)
    try:
        folder = tmp_path / f"umask_{mask:o}"
        HourlyFeatureCacheV2(folder / "feature.sqlite")
        with (
            patch.object(
                pilot_cli, "BinancePilotFeed", side_effect=RuntimeError("stopped before feed")
            ),
            pytest.raises(RuntimeError, match="stopped before feed"),
        ):
            pilot_cli.main(
                ["--state-root", str(folder), "--trade-mode", "SIMULATION", "--once"]
            )
    finally:
        os.umask(old_mask)

    sqlite_files = sorted(folder.rglob("*.sqlite"))
    names = {p.name for p in sqlite_files}
    assert {"feature.sqlite", "pilot1_burnin.lock.sqlite", "terminal_app.sqlite"} <= names
    for db_file in sqlite_files:
        assert stat.S_IMODE(db_file.stat().st_mode) == 0o600, f"{db_file} had mode {oct(db_file.stat().st_mode)}"


def test_n1_cross_package_research_read_preserves_active_api_writer_lock(tmp_path: Path) -> None:
    """Research ExperimentRegistry read on an active API DB must NOT drop the API POSIX lock."""
    repo_root = Path(__file__).resolve().parents[2]
    qr_src = str(repo_root / "packages/quant_research/src")
    if qr_src not in sys.path:
        sys.path.insert(0, qr_src)
    from quant_research.registry import ExperimentRegistry, ResearchError

    store_dir = tmp_path / "cross_lock"
    store_dir.mkdir(mode=0o700)
    db_path = store_dir / "terminal_app.sqlite"
    store = TerminalStore(db_path)

    with store.write():
        assert "locked" in _competing_begin_immediate(db_path).lower()
        with ThreadPoolExecutor(1) as pool:
            fut = pool.submit(ExperimentRegistry(db_path).list)
            with pytest.raises((ResearchError, sqlite3.OperationalError)):
                fut.result()
        assert "locked" in _competing_begin_immediate(db_path).lower()


def test_n8_dangling_symlinks_rejected_without_creating_target(tmp_path: Path) -> None:
    """Dangling symlinks must fail closed before sqlite3.connect creates a 0644 target file."""
    repo_root = Path(__file__).resolve().parents[2]
    qr_src = str(repo_root / "packages/quant_research/src")
    if qr_src not in sys.path:
        sys.path.insert(0, qr_src)
    from quant_research.registry import ExperimentRegistry, ResearchError

    old_mask = os.umask(0o022)
    try:
        # 1. Feature cache dangling symlink
        fc_target = tmp_path / "escaped_feature.sqlite"
        fc_link = tmp_path / "feature_link.sqlite"
        fc_link.symlink_to(fc_target)
        with pytest.raises(PermissionError, match="SQLITE_SYMLINK_FORBIDDEN"):
            HourlyFeatureCacheV2(fc_link)
        assert not fc_target.exists()

        # 2. Pilot writer lease dangling symlink
        pilot_root = tmp_path / "pilot_symlink"
        pilot_root.mkdir(mode=0o700)
        lease_target = tmp_path / "escaped_lease.sqlite"
        (pilot_root / "pilot1_burnin.lock.sqlite").symlink_to(lease_target)
        with pytest.raises(PermissionError, match="SQLITE_SYMLINK_FORBIDDEN"):
            pilot_cli.main(
                ["--state-root", str(pilot_root), "--trade-mode", "SIMULATION", "--once"]
            )
        assert not lease_target.exists()

        # 3. Research registry write through dangling symlink
        reg_target = tmp_path / "escaped_registry.sqlite"
        reg_link = tmp_path / "registry_link.sqlite"
        reg_link.symlink_to(reg_target)
        with pytest.raises(ResearchError, match="SQLITE_SYMLINK_FORBIDDEN"):
            ExperimentRegistry(reg_link).register(
                dataset_manifest_hash="a" * 64,
                spec_hash="b" * 64,
                split_config={"kind": "test"},
                metrics_summary={"ok": True},
            )
        assert not reg_target.exists()
    finally:
        os.umask(old_mask)


def _enter_exit(ctx: object) -> None:
    with ctx:  # type: ignore[attr-defined]
        pass
