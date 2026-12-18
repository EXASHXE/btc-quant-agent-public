#!/usr/bin/env python3
"""Offline SQLite backup/restore & EXEC-08 restart recovery rehearsal for INFRA-2.0.

Performs:
  1. Safe online SQLite backup (`sqlite3.Connection.backup`) of `terminal/terminal_app.sqlite`
     and `execution/trade_execution.sqlite` (preserving `PRAGMA journal_mode=DELETE`).
  2. Integrity, application_id, user_version, journal_mode, and SHA-256 verification on backups.
  3. Isolated restore into a clean target root (zero `/opt/quant` or production mutation).
  4. Full `EXEC-08` 7-step restart recovery verification on the restored execution database,
     proving zero-diff state reconstruction, accounting conservation, and preserved risk locks.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
from decimal import Decimal
from pathlib import Path
from typing import Any

# Support direct script invocation without editable install.
_REPO_ROOT = Path(__file__).resolve().parents[2]
for _p in (
    _REPO_ROOT / "apps/quant_api/src",
    _REPO_ROOT / "packages/quant_core/src",
    _REPO_ROOT / "packages/quant_transport/src",
    _REPO_ROOT / "packages/quant_runtime/src",
):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from quant_api.config import Config
from quant_api.execution_store import (
    EXECUTION_APP_ID,
    EXECUTION_USER_VERSION,
    ExecutionReader,
)
from quant_api.execution_worker import ExecutionWorker
from quant_api.push.notifier import (
    Notification,
    OfflineNoopPushAdapter,
    PushNotifier,
    Severity,
)
from quant_api.terminal_store import APP_ID as TERMINAL_APP_ID
from quant_api.terminal_store import TerminalStore

from quant_transport.trade_fixture import FixtureExchange


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def safe_sqlite_backup(src: Path, dst: Path) -> dict[str, Any]:
    """Perform an online SQLite backup preserving DELETE journal mode and verify integrity."""
    if not src.exists():
        raise FileNotFoundError(f"Source SQLite database missing: {src}")
    dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    with (
        sqlite3.connect(f"file:{src}?mode=ro", uri=True) as src_conn,
        sqlite3.connect(dst) as dst_conn,
    ):
        src_conn.backup(dst_conn)
        dst_conn.execute("PRAGMA journal_mode=DELETE")
        dst_conn.commit()
    os.chmod(dst, 0o600)
    with sqlite3.connect(f"file:{dst}?mode=ro", uri=True) as check_conn:
        integrity = check_conn.execute("PRAGMA integrity_check").fetchone()[0]
        journal_mode = str(check_conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        app_id = int(check_conn.execute("PRAGMA application_id").fetchone()[0])
        user_version = int(check_conn.execute("PRAGMA user_version").fetchone()[0])
    if integrity != "ok":
        raise RuntimeError(f"SQLITE_BACKUP_INTEGRITY_FAILED:{dst}:{integrity}")
    if journal_mode != "delete":
        raise RuntimeError(f"SQLITE_BACKUP_JOURNAL_MODE_INVALID:{dst}:{journal_mode}")
    return {
        "source": src.name,
        "backup": dst.name,
        "integrity": integrity,
        "journal_mode": journal_mode,
        "application_id": hex(app_id),
        "user_version": user_version,
        "size_bytes": dst.stat().st_size,
        "sha256": _sha256(dst),
    }


def backup_and_restore_state_root(
    source_root: Path,
    backup_dir: Path,
    restore_root: Path,
) -> dict[str, Any]:
    """Back up terminal_app.sqlite + trade_execution.sqlite and restore into restore_root."""
    term_src = source_root / "terminal/terminal_app.sqlite"
    exec_src = source_root / "execution/trade_execution.sqlite"
    term_bak = backup_dir / "terminal_app.sqlite.bak"
    exec_bak = backup_dir / "trade_execution.sqlite.bak"

    term_meta = safe_sqlite_backup(term_src, term_bak)
    exec_meta = safe_sqlite_backup(exec_src, exec_bak)
    if int(term_meta["application_id"], 16) != TERMINAL_APP_ID:
        raise RuntimeError("TERMINAL_APP_ID_MISMATCH")
    if int(exec_meta["application_id"], 16) != EXECUTION_APP_ID:
        raise RuntimeError("EXECUTION_APP_ID_MISMATCH")
    if exec_meta["user_version"] != EXECUTION_USER_VERSION:
        raise RuntimeError("EXECUTION_USER_VERSION_MISMATCH")

    term_dst = restore_root / "terminal/terminal_app.sqlite"
    exec_dst = restore_root / "execution/trade_execution.sqlite"
    term_restore = safe_sqlite_backup(term_bak, term_dst)
    exec_restore = safe_sqlite_backup(exec_bak, exec_dst)
    return {
        "backup": {"terminal_app": term_meta, "trade_execution": exec_meta},
        "restore": {"terminal_app": term_restore, "trade_execution": exec_restore},
    }


def run_offline_rehearsal(work_dir: Path | None = None) -> dict[str, Any]:
    """Run a self-contained offline backup/restore + EXEC-08 zero-diff recovery rehearsal."""
    if work_dir is None:
        with tempfile.TemporaryDirectory(prefix="infra20-backup-rehearsal-") as td:
            return run_offline_rehearsal(Path(td))

    now_ms = [1_765_000_000_000]
    source_root = work_dir / "source_state"
    backup_dir = work_dir / "backups"
    restore_root = work_dir / "restored_state"
    source_root.mkdir(parents=True, exist_ok=True)
    restore_root.mkdir(parents=True, exist_ok=True)

    src_cfg = Config(source_root, trade_mode="SIMULATION", build_pin="rehearsal-v1")
    term_store = TerminalStore(src_cfg.terminal_db)
    notifier = PushNotifier(term_store, OfflineNoopPushAdapter(), lambda: now_ms[0])
    fixture = FixtureExchange(initial_cash=Decimal("10000"))

    # Seed push receipt state + simulation order + fill + protection + lift + overdue pending action
    notifier.notify(
        Notification(
            Severity.CRITICAL,
            "rehearsal-crit",
            1,
            now_ms[0] + 60_000,
            "GUARDIAN_MISSING_STOP",
            symbol="BTCUSDT",
        )
    )
    term_store.record("rehearsal-crit", 1, "HUMAN_ACTION", now_ms[0] + 100, "rehearsal-ack-1")

    worker = ExecutionWorker(
        src_cfg,
        now=lambda: now_ms[0],
        notifier=notifier,
        fixture=fixture,
        initial_cash=Decimal("10000"),
    )
    worker.register_pending_opportunity(
        action_id="pending-overdue-1",
        episode_id="ep-rehearsal-overdue",
        revision=1,
        symbol="BTCUSDT",
        direction="LONG",
        expires_ms=now_ms[0] + 500,
    )
    cmd_res = worker.execute_command(
        command_id="cmd-rehearsal-1",
        idempotency_key="idem-rehearsal-1",
        command_type="CONFIRM",
        payload={
            "confirm": True,
            "symbol": "BTCUSDT",
            "side": "BUY",
            "order_type": "POST_ONLY_TTL",
            "entry_price": "65000",
            "stop_price": "63000",
            "current_price": "65000",
            "leverage": "3",
            "margin_mode": "ISOLATED",
            "strategy_id": "B2_TREND_SETUP_V1",
            "requested_risk_fraction": "0.005",
            "episode_id": "ep-rehearsal-fill",
            "simulate_fill": True,
        },
    )
    if not cmd_res.get("accepted"):
        raise RuntimeError(f"REHEARSAL_CONFIRM_FAILED:{cmd_res}")

    # Backup & restore into isolated root
    br_report = backup_and_restore_state_root(source_root, backup_dir, restore_root)

    # Advance clock past pending action expiry and execute full EXEC-08 restart recovery on restored DB
    now_ms[0] += 1_000
    restored_cfg = Config(restore_root, trade_mode="SIMULATION", build_pin="rehearsal-v1")
    restored_term = TerminalStore(restored_cfg.terminal_db)
    restored_notifier = PushNotifier(restored_term, OfflineNoopPushAdapter(), lambda: now_ms[0])
    restored_worker = ExecutionWorker(
        restored_cfg,
        now=lambda: now_ms[0],
        notifier=restored_notifier,
        fixture=fixture,
        initial_cash=Decimal("10000"),
        auto_bootstrap=False,
    )
    recovery = restored_worker.recover_on_restart()
    conservation = restored_worker.engine.verify_ledger_conservation(
        now_ns=now_ms[0] * 1_000_000
    )
    restored_snap = ExecutionReader(restored_cfg.execution_db).read_snapshot()
    if restored_snap is None:
        raise RuntimeError("RESTORED_SNAPSHOT_MISSING")

    overdue_statuses = {
        row["action_id"]: row["status"] for row in restored_snap["pending_user_actions"]
    }
    receipts_after = list(restored_term.receipts("rehearsal-crit", 1))
    lift_after = ExecutionReader(restored_cfg.execution_db).read_execution_lift()

    passed = (
        recovery.zero_diff
        and len(recovery.steps) == 7
        and all(s.passed for s in recovery.steps)
        and conservation.conserved
        and overdue_statuses.get("pending-overdue-1") == "MANUAL_REVIEW"
        and receipts_after == ["ATTEMPTED", "HUMAN_ACTION"]
        and lift_after["status"] == "AVAILABLE"
        and lift_after["sample_count"] == 1
    )
    return {
        "passed": passed,
        "backup_restore": br_report,
        "exec08_recovery": {
            "zero_diff": recovery.zero_diff,
            "final_account_state": recovery.final_account_state.value,
            "steps_passed": sum(1 for s in recovery.steps if s.passed),
            "total_steps": len(recovery.steps),
            "uncovered_protection_qty": str(recovery.uncovered_protection_qty),
        },
        "ledger_conserved": conservation.conserved,
        "overdue_pending_status": overdue_statuses.get("pending-overdue-1"),
        "restored_receipts": receipts_after,
        "execution_lift_samples": lift_after["sample_count"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="INFRA-2.0 offline SQLite backup/restore & EXEC-08 rehearsal")
    parser.add_argument("--work-dir", type=Path, default=None)
    args = parser.parse_args()
    report = run_offline_rehearsal(args.work_dir)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
