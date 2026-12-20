#!/usr/bin/env python3
"""Offline 3-store SQLite backup/restore & EXEC-08 restart recovery rehearsal for INFRA-2.0.

Performs:
  1. Safe online SQLite backup (`sqlite3.Connection.backup`) of all 3 active Pilot Stage A
     SQLite stores at a common synchronized checkpoint:
       - `terminal/terminal_app.sqlite` (burn-in telemetry, notifications/receipts, commands)
       - `execution/trade_execution.sqlite` (Paper orders, fills, protections, ledger, pilot cursor)
       - `radar/prospective_scorecard.sqlite` (Shadow observations, states, cycles)
     preserving `PRAGMA journal_mode=DELETE` and `0600` file permissions.
  2. Integrity, application_id, user_version, journal_mode, permission, and SHA-256 checks.
  3. Isolated restore into a clean target root (zero `/opt/quant` or production mutation)
     with `0`-diff canonical table digest & row-count verification across all 3 stores and
     common checkpoint slot alignment checks.
  4. Full `EXEC-08` 7-step restart recovery verification on the restored state root,
     proving zero-diff state reconstruction, accounting conservation, preserved pilot cursor,
     and overdue pending action transition to `MANUAL_REVIEW`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import stat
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

from quant_api.config import DOMAINS, Config
from quant_api.execution_store import (
    EXECUTION_APP_ID,
    EXECUTION_USER_VERSION,
    ExecutionReader,
)
from quant_api.execution_worker import ExecutionWorker
from quant_api.pilot1 import PilotRuntime
from quant_api.push.notifier import (
    Notification,
    OfflineNoopPushAdapter,
    PushNotifier,
    Severity,
)
from quant_api.terminal_store import APP_ID as TERMINAL_APP_ID
from quant_api.terminal_store import BURNIN_TELEMETRY_TABLE, TerminalStore

from quant_core.execution_kernel import (
    ZERO,
    ExecutionSinkKind,
    PairedPnLDecomposition,
    compute_execution_lift,
)
from quant_core.pilot1 import CHALLENGER, HOUR, POST_DEV, PRIMARY, STEP, SYMBOLS
from quant_core.shadow_v2 import SHADOW_CYCLES_TABLE, SHADOW_OBSERVATIONS_TABLE, SHADOW_STATE_TABLE
from quant_core.strategy_v2 import BarV2, CrossAssetFrameV2, PositionLifecycleView

PROSPECTIVE_SCORECARD_APP_ID = DOMAINS["prospective_scorecard"][1]
PROSPECTIVE_SCORECARD_USER_VERSION = DOMAINS["prospective_scorecard"][2]


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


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
    mode = stat.S_IMODE(dst.stat().st_mode)
    if mode != 0o600:
        raise RuntimeError(f"SQLITE_BACKUP_PERMS_INVALID:{dst}:{oct(mode)}")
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
        "mode": oct(mode),
        "application_id": hex(app_id),
        "user_version": user_version,
        "size_bytes": dst.stat().st_size,
        "sha256": _sha256(dst),
    }


def snapshot_sqlite_canonical(path: Path) -> dict[str, Any]:
    """Compute canonical per-table row counts and digests for a SQLite store (read-only)."""
    tables: dict[str, dict[str, Any]] = {}
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as conn:
        conn.execute("PRAGMA query_only=ON")
        table_names = [
            row[0]
            for row in conn.execute(
                """SELECT name FROM sqlite_master
                   WHERE type='table' AND name NOT LIKE 'sqlite_%'
                   ORDER BY name ASC"""
            ).fetchall()
        ]
        for table in table_names:
            cols = [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall()]
            rows = conn.execute(f'SELECT * FROM "{table}"').fetchall()
            encoded_rows = sorted(
                _canonical_json(
                    [
                        v.hex() if isinstance(v, (bytes, bytearray)) else v
                        for v in row
                    ]
                )
                for row in rows
            )
            digest_payload = _canonical_json({"columns": cols, "rows": encoded_rows})
            tables[table] = {
                "row_count": len(encoded_rows),
                "sha256": hashlib.sha256(digest_payload.encode("utf-8")).hexdigest(),
            }
    overall_digest = hashlib.sha256(_canonical_json(tables).encode("utf-8")).hexdigest()
    return {
        "canonical_sha256": overall_digest,
        "table_count": len(tables),
        "total_rows": sum(t["row_count"] for t in tables.values()),
        "tables": tables,
    }


def compare_store_snapshots(src_snap: dict[str, Any], dst_snap: dict[str, Any]) -> dict[str, Any]:
    """Return 0-diff comparison between source and restored canonical store snapshots."""
    diffs: list[dict[str, Any]] = []
    all_tables = sorted(set(src_snap["tables"]) | set(dst_snap["tables"]))
    for table in all_tables:
        s_tbl = src_snap["tables"].get(table)
        d_tbl = dst_snap["tables"].get(table)
        if s_tbl != d_tbl:
            diffs.append({"table": table, "source": s_tbl, "restored": d_tbl})
    return {
        "zero_diff": len(diffs) == 0 and src_snap["canonical_sha256"] == dst_snap["canonical_sha256"],
        "source_canonical_sha256": src_snap["canonical_sha256"],
        "restored_canonical_sha256": dst_snap["canonical_sha256"],
        "table_counts": {k: v["row_count"] for k, v in dst_snap["tables"].items()},
        "total_rows": dst_snap["total_rows"],
        "diffs": diffs,
    }


def read_3store_checkpoint_alignment(state_root: Path) -> dict[str, Any]:
    """Read synchronized Pilot Stage A checkpoint slot across all 3 SQLite stores."""
    term_db = state_root / "terminal/terminal_app.sqlite"
    exec_db = state_root / "execution/trade_execution.sqlite"
    score_db = state_root / "radar/prospective_scorecard.sqlite"

    burnin_last_slot_ms: int | None = None
    with sqlite3.connect(f"file:{term_db}?mode=ro", uri=True) as conn:
        row = conn.execute(
            f"SELECT last_slot_ms FROM {BURNIN_TELEMETRY_TABLE} WHERE runner_id='pilot1_stage_a'"
        ).fetchone()
        if row is not None and row[0] is not None:
            burnin_last_slot_ms = int(row[0])

    exec_pilot_last_ms: int | None = None
    with sqlite3.connect(f"file:{exec_db}?mode=ro", uri=True) as conn:
        row = conn.execute("SELECT snapshot_json FROM pilot_checkpoint WHERE id=1").fetchone()
        if row is not None and row[0]:
            snap = json.loads(row[0])
            if snap.get("last_ms") is not None:
                exec_pilot_last_ms = int(snap["last_ms"])

    scorecard_latest_cycle_ms: int | None = None
    scorecard_latest_obs_ms: int | None = None
    scorecard_counts: dict[str, int] = {}
    with sqlite3.connect(f"file:{score_db}?mode=ro", uri=True) as conn:
        row_c = conn.execute(f"SELECT max(bar_cutoff_ms), count(*) FROM {SHADOW_CYCLES_TABLE}").fetchone()
        if row_c is not None:
            if row_c[0] is not None:
                scorecard_latest_cycle_ms = int(row_c[0])
            scorecard_counts["cycles"] = int(row_c[1])
        row_o = conn.execute(
            f"SELECT max(bar_cutoff_ms), count(*) FROM {SHADOW_OBSERVATIONS_TABLE}"
        ).fetchone()
        if row_o is not None:
            if row_o[0] is not None:
                scorecard_latest_obs_ms = int(row_o[0])
            scorecard_counts["observations"] = int(row_o[1])
        row_s = conn.execute(f"SELECT count(*) FROM {SHADOW_STATE_TABLE}").fetchone()
        scorecard_counts["states"] = int(row_s[0]) if row_s is not None else 0

    slots = (
        burnin_last_slot_ms,
        exec_pilot_last_ms,
        scorecard_latest_cycle_ms,
    )
    aligned = (
        all(s is not None for s in slots)
        and len(set(slots)) == 1
        and scorecard_latest_obs_ms is not None
        and scorecard_latest_obs_ms <= burnin_last_slot_ms
    )
    return {
        "aligned": aligned,
        "common_checkpoint_slot_ms": burnin_last_slot_ms if aligned else None,
        "terminal_burnin_last_slot_ms": burnin_last_slot_ms,
        "execution_pilot_last_ms": exec_pilot_last_ms,
        "scorecard_latest_cycle_ms": scorecard_latest_cycle_ms,
        "scorecard_latest_observation_ms": scorecard_latest_obs_ms,
        "scorecard_counts": scorecard_counts,
    }


def backup_and_restore_state_root(
    source_root: Path,
    backup_dir: Path,
    restore_root: Path,
) -> dict[str, Any]:
    """Back up all 3 active stores (terminal_app, trade_execution, prospective_scorecard) and restore."""
    stores = (
        (
            "terminal_app",
            source_root / "terminal/terminal_app.sqlite",
            backup_dir / "terminal_app.sqlite.bak",
            restore_root / "terminal/terminal_app.sqlite",
            TERMINAL_APP_ID,
            1,
        ),
        (
            "trade_execution",
            source_root / "execution/trade_execution.sqlite",
            backup_dir / "trade_execution.sqlite.bak",
            restore_root / "execution/trade_execution.sqlite",
            EXECUTION_APP_ID,
            EXECUTION_USER_VERSION,
        ),
        (
            "prospective_scorecard",
            source_root / "radar/prospective_scorecard.sqlite",
            backup_dir / "prospective_scorecard.sqlite.bak",
            restore_root / "radar/prospective_scorecard.sqlite",
            PROSPECTIVE_SCORECARD_APP_ID,
            PROSPECTIVE_SCORECARD_USER_VERSION,
        ),
    )

    backup_report: dict[str, Any] = {}
    restore_report: dict[str, Any] = {}
    consistency_report: dict[str, Any] = {}

    for name, src, bak, dst, expected_app_id, expected_ver in stores:
        src_snap = snapshot_sqlite_canonical(src)
        bak_meta = safe_sqlite_backup(src, bak)
        if int(bak_meta["application_id"], 16) != expected_app_id:
            raise RuntimeError(f"{name.upper()}_APP_ID_MISMATCH")
        if bak_meta["user_version"] != expected_ver:
            raise RuntimeError(f"{name.upper()}_USER_VERSION_MISMATCH")

        res_meta = safe_sqlite_backup(bak, dst)
        if int(res_meta["application_id"], 16) != expected_app_id:
            raise RuntimeError(f"{name.upper()}_RESTORE_APP_ID_MISMATCH")
        if res_meta["user_version"] != expected_ver:
            raise RuntimeError(f"{name.upper()}_RESTORE_USER_VERSION_MISMATCH")

        dst_snap = snapshot_sqlite_canonical(dst)
        diff_info = compare_store_snapshots(src_snap, dst_snap)
        if not diff_info["zero_diff"]:
            raise RuntimeError(f"{name.upper()}_RESTORE_DIFF_DETECTED")

        backup_report[name] = bak_meta
        restore_report[name] = res_meta
        consistency_report[name] = diff_info

    src_alignment = read_3store_checkpoint_alignment(source_root)
    dst_alignment = read_3store_checkpoint_alignment(restore_root)

    return {
        "backup": backup_report,
        "restore": restore_report,
        "consistency": consistency_report,
        "all_zero_diff": all(v["zero_diff"] for v in consistency_report.values()),
        "checkpoint_alignment": {
            "source": src_alignment,
            "restored": dst_alignment,
            "identical": src_alignment == dst_alignment and dst_alignment["aligned"],
        },
    }


def _synthetic_bar(end_ms: int, width_ms: int, o: int, h: int, low: int, c: int, vol: int = 10000) -> BarV2:
    return BarV2(
        end_ms - width_ms,
        end_ms,
        Decimal(o),
        Decimal(h),
        Decimal(low),
        Decimal(c),
        Decimal(vol),
    )


def _synthetic_pilot_frame(slot_ms: int, *, signal: bool = True) -> CrossAssetFrameV2:
    """Build a purely synthetic pre-Holdout CrossAssetFrameV2 triggering Pilot Stage A entries."""
    btc, eth, sol = SYMBOLS
    data: dict[str, dict[str, tuple[BarV2, ...]]] = {}
    for sym in (btc, eth, sol):
        data[sym] = {
            "5m": (
                _synthetic_bar(slot_ms - STEP, STEP, 110, 111, 109, 110, 10000),
                _synthetic_bar(slot_ms, STEP, 110, 111, 109, 110, 10000),
            )
        }
        if signal and sym in (btc, eth):
            history = [
                _synthetic_bar(slot_ms - i * 4 * HOUR, 4 * HOUR, 100, 103 + i // 15, 97 - i // 15, 100)
                for i in range(194, 0, -1)
            ]
            history.append(_synthetic_bar(slot_ms, 4 * HOUR, 100, 121 if sym == eth else 110, 100, 110))
            data[sym]["4h"] = tuple(history)
            data[sym]["1h"] = tuple(
                _synthetic_bar(slot_ms - i * HOUR, HOUR, 100, 101, 99, 100 + (i % 2 if i > 23 else 0))
                for i in range(82, -1, -1)
            )
        elif signal:
            # Non-breakout flat SOL history
            data[sym]["4h"] = tuple(
                _synthetic_bar(slot_ms - i * 4 * HOUR, 4 * HOUR, 100, 102, 98, 100)
                for i in range(194, -1, -1)
            )
            data[sym]["1h"] = tuple(
                _synthetic_bar(slot_ms - i * HOUR, HOUR, 100, 101, 99, 100)
                for i in range(82, -1, -1)
            )
    return CrossAssetFrameV2(
        "1" * 64,
        slot_ms,
        slot_ms,
        SYMBOLS,
        "SYNTHETIC",
        "FIXTURE",
        "2" * 64,
        data,
    )


def run_offline_rehearsal(work_dir: Path | None = None) -> dict[str, Any]:
    """Run a self-contained offline 3-store backup/restore + EXEC-08 zero-diff recovery rehearsal."""
    if work_dir is None:
        with tempfile.TemporaryDirectory(prefix="infra20-backup-rehearsal-") as td:
            return run_offline_rehearsal(Path(td))

    # Pre-Holdout synthetic checkpoint (2026-04-28T00:00:00Z..00:10:00Z < 2026-05-01 UTC Holdout)
    start_slot_ms = POST_DEV
    checkpoint_slot_ms = start_slot_ms + 2 * STEP
    now_ms = [start_slot_ms]
    source_root = work_dir / "source_state"
    backup_dir = work_dir / "backups"
    restore_root = work_dir / "restored_state"
    source_root.mkdir(parents=True, exist_ok=True)
    restore_root.mkdir(parents=True, exist_ok=True)

    src_cfg = Config(source_root, trade_mode="SIMULATION", build_pin="rehearsal-3store-v1")
    term_store = TerminalStore(src_cfg.terminal_db)
    notifier = PushNotifier(term_store, OfflineNoopPushAdapter(), lambda: now_ms[0])

    # 1. Seed synchronized Pilot Stage A cycles across prospective_scorecard + trade_execution + terminal_app
    worker = ExecutionWorker(
        src_cfg,
        now=lambda: now_ms[0],
        notifier=notifier,
        pilot_strategy_id=PRIMARY,
        initial_cash=Decimal("10000"),
    )
    pilot_runtime = PilotRuntime(src_cfg, worker)
    marks = {sym: Decimal("110") for sym in SYMBOLS}
    for step_idx in (0, 1, 2):
        slot_ms = start_slot_ms + step_idx * STEP
        now_ms[0] = slot_ms
        syn_frame = _synthetic_pilot_frame(slot_ms, signal=(step_idx == 0))
        shadow_positions = None
        if step_idx == 2:
            # Active read-only shadow position view exercises 5m active-position cadence at checkpoint
            active_view = PositionLifecycleView(
                symbol=SYMBOLS[0],
                side="LONG",
                entry_vwap=Decimal("110"),
                remaining_qty=Decimal("1"),
                initial_qty=Decimal("1"),
                opened_ms=start_slot_ms + STEP,
                as_of_ms=slot_ms,
                hard_stop_price=Decimal("95"),
                best_favorable_close=Decimal("110"),
            )
            shadow_positions = {
                PRIMARY: {SYMBOLS[0]: active_view},
                CHALLENGER: {SYMBOLS[0]: active_view},
            }
        observations = pilot_runtime.run_cycle(
            syn_frame, shadow_positions=shadow_positions, marks=marks
        )
        if step_idx == 0 and not observations.get(PRIMARY):
            raise RuntimeError("REHEARSAL_PILOT_SHADOW_OBSERVATIONS_MISSING")
        term_store.upsert_burnin_telemetry(
            updated_ms=slot_ms + 150,
            last_slot_ms=slot_ms,
            latest_venue_slot_ms=slot_ms,
            cursor_lag_slots=0,
            venue_clock_offset_ms=12,
            venue_bracket_width_ms=8,
            consecutive_errors=0,
            degraded_reason=None,
            last_slot_mode="LIVE",
            increment_live=True,
            last_live_slot_ms=slot_ms,
            last_live_completed_ms=slot_ms + 150,
            last_live_latency_ms=150,
            catchup_mode="bounded_chunked",
            max_catchup_slots=12,
        )

    # Seed CRITICAL notification + HUMAN_ACTION receipt + overdue pending user action at checkpoint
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
    worker.register_pending_opportunity(
        action_id="pending-overdue-1",
        episode_id="ep-rehearsal-overdue",
        revision=1,
        symbol="BTCUSDT",
        direction="LONG",
        expires_ms=now_ms[0] + 500,
    )

    # Record paired ExecutionLift sample from the Pilot Paper entry fill in trade_execution.sqlite
    src_snap = ExecutionReader(src_cfg.execution_db).read_snapshot()
    if src_snap is None or not src_snap["fills"]:
        raise RuntimeError("REHEARSAL_PILOT_PAPER_FILL_MISSING")
    first_fill = src_snap["fills"][0]
    fill_notional = Decimal(first_fill["fill_px"]) * Decimal(first_fill["fill_qty"])
    obs_fee = Decimal(first_fill["fee_usdt"])
    lift = compute_execution_lift(
        PairedPnLDecomposition(
            pair_id=first_fill["pair_id"],
            sink=ExecutionSinkKind.SYNTHETIC_LIVE.value,
            gross_price_pnl_usdt=ZERO,
            fees_usdt=obs_fee,
            funding_usdt=ZERO,
        ),
        PairedPnLDecomposition(
            pair_id=first_fill["pair_id"],
            sink=ExecutionSinkKind.SHADOW_SIM.value,
            gross_price_pnl_usdt=ZERO,
            fees_usdt=obs_fee,
            funding_usdt=ZERO,
        ),
    )
    worker.store.record_execution_lift(
        lift=lift,
        symbol="BTCUSDT",
        notional_usdt=fill_notional,
        recorded_ms=now_ms[0] + 120,
        episode_id="ep-rehearsal-pilot-fill",
    )

    # 3. Online 3-store SQLite backup & isolated restore + 0-diff + checkpoint alignment checks
    br_report = backup_and_restore_state_root(source_root, backup_dir, restore_root)

    # 4. Advance clock past pending action expiry and execute full EXEC-08 restart recovery on restored root
    now_ms[0] += 1_000
    restored_cfg = Config(restore_root, trade_mode="SIMULATION", build_pin="rehearsal-3store-v1")
    restored_term = TerminalStore(restored_cfg.terminal_db)
    restored_notifier = PushNotifier(restored_term, OfflineNoopPushAdapter(), lambda: now_ms[0])
    restored_worker = ExecutionWorker(
        restored_cfg,
        now=lambda: now_ms[0],
        notifier=restored_notifier,
        pilot_strategy_id=PRIMARY,
        initial_cash=Decimal("10000"),
        auto_bootstrap=True,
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
    restored_pilot_last_ms = (
        restored_worker.pilot.last_ms if restored_worker.pilot is not None else None
    )

    passed = (
        br_report["all_zero_diff"]
        and br_report["checkpoint_alignment"]["identical"]
        and restored_pilot_last_ms == checkpoint_slot_ms
        and recovery.zero_diff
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
        "stores_verified": ["terminal_app", "trade_execution", "prospective_scorecard"],
        "checkpoint_slot_ms": checkpoint_slot_ms,
        "backup_restore": br_report,
        "exec08_recovery": {
            "zero_diff": recovery.zero_diff,
            "final_account_state": recovery.final_account_state.value,
            "steps_passed": sum(1 for s in recovery.steps if s.passed),
            "total_steps": len(recovery.steps),
            "uncovered_protection_qty": str(recovery.uncovered_protection_qty),
            "restored_pilot_last_ms": restored_pilot_last_ms,
            "restored_open_positions": len(restored_snap["worker_state"]["positions"]),
            "restored_open_orders": len(restored_snap["worker_state"]["open_orders"]),
            "restored_fills": len(restored_snap["fills"]),
        },
        "ledger_conserved": conservation.conserved,
        "overdue_pending_status": overdue_statuses.get("pending-overdue-1"),
        "restored_receipts": receipts_after,
        "execution_lift_samples": lift_after["sample_count"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="INFRA-2.0 offline 3-store SQLite backup/restore & EXEC-08 rehearsal"
    )
    parser.add_argument("--work-dir", type=Path, default=None)
    parser.add_argument("--output", type=Path, default=None, help="Optional JSON receipt path")
    args = parser.parse_args()
    report = run_offline_rehearsal(args.work_dir)
    rendered = json.dumps(report, indent=2, sort_keys=True)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
