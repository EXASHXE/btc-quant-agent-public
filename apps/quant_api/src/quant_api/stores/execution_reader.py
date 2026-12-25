"""Read-only SQLite projection for execution/trade_execution.sqlite."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..schemas import amount
from ._sqlite import open_domain_ro
from .execution_schema import (
    EXECUTION_APP_ID,
    EXECUTION_USER_VERSION,
    row_to_command_execution,
    row_to_worker_state,
)


def _unavailable_execution_lift(*, zero_totals: bool = False) -> dict[str, Any]:
    zero_val = "0" if zero_totals else None
    return {
        "status": "UNAVAILABLE",
        "observed_minus_shadow_bps": None,
        "total_execution_lift_usdt": zero_val,
        "total_observed_net_pnl_usdt": zero_val,
        "total_shadow_net_pnl_usdt": zero_val,
        "sample_count": 0,
        "double_count_guard_passed": True,
        "records": [],
    }


class ExecutionReader:
    """Strictly read-only SQLite projection of execution/trade_execution.sqlite for quant_api."""

    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def _open(self):
        with open_domain_ro(
            self.path,
            app_id=EXECUTION_APP_ID,
            user_version=EXECUTION_USER_VERSION,
            row_factory=sqlite3.Row,
            timeout=1,
            begin=True,
        ) as db:
            yield db

    def exists(self) -> bool:
        return self.path.exists()

    def probe(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"read_only": True, "status": "UNAVAILABLE", "size_bytes": None}
        try:
            with self._open() as db:
                db.execute("SELECT name FROM sqlite_schema LIMIT 1").fetchone()
            return {
                "read_only": True,
                "status": "AVAILABLE",
                "size_bytes": self.path.stat().st_size,
            }
        except (OSError, ValueError, sqlite3.Error):
            return {"read_only": True, "status": "UNAVAILABLE", "size_bytes": None}

    def pin(self) -> tuple[Any, ...] | None:
        if not self.path.exists():
            return None
        try:
            with self._open() as db:
                ws = db.execute(
                    "SELECT account_state, updated_ms, kill_switch_armed, daily_loss_tier FROM worker_state WHERE id=1"
                ).fetchone()
                cnt = db.execute("SELECT count(*), max(seq) FROM ledger_replay_log").fetchone()
                cmds = db.execute(
                    "SELECT count(*), max(processed_ms) FROM command_executions"
                ).fetchone()
                lift = db.execute(
                    "SELECT count(*), max(recorded_ms) FROM execution_lift_records"
                ).fetchone()
            return (
                tuple(ws) if ws else (),
                tuple(cnt) if cnt else (),
                tuple(cmds) if cmds else (),
                tuple(lift) if lift else (),
            )
        except (OSError, ValueError, sqlite3.Error):
            return None

    def pilot_checkpoint(self) -> dict[str, Any] | None:
        if not self.path.exists():
            return None
        with self._open() as db:
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='pilot_checkpoint'").fetchone():
                return None
            row = db.execute("SELECT snapshot_json FROM pilot_checkpoint WHERE id=1").fetchone()
            return json.loads(row[0]) if row else None

    def read_worker_state(self) -> dict[str, Any] | None:
        if not self.path.exists():
            return None
        try:
            with self._open() as db:
                row = db.execute("SELECT * FROM worker_state WHERE id=1").fetchone()
            return None if row is None else row_to_worker_state(row)
        except (OSError, ValueError, sqlite3.Error, json.JSONDecodeError):
            return None

    def get_command_execution(self, idempotency_key: str) -> dict[str, Any] | None:
        """Read a worker-processed command execution by idempotency_key (read-only)."""
        if not self.path.exists():
            return None
        try:
            with self._open() as db:
                row = db.execute(
                    """SELECT idempotency_key, command_id, command_type, status, processed_ms, result_json
                       FROM command_executions WHERE idempotency_key=?""",
                    (idempotency_key,),
                ).fetchone()
            return None if row is None else row_to_command_execution(row)
        except (OSError, ValueError, sqlite3.Error, json.JSONDecodeError):
            return None

    def read_snapshot(self, *, limit: int = 50) -> dict[str, Any] | None:
        if not self.path.exists():
            return None
        try:
            with self._open() as db:
                ws = db.execute("SELECT * FROM worker_state WHERE id=1").fetchone()
                fills = db.execute(
                    "SELECT payload_json FROM fill_events ORDER BY fill_ns DESC LIMIT ?", (limit,)
                ).fetchall()
                orders = db.execute(
                    "SELECT payload_json FROM order_events ORDER BY local_utc_ns DESC LIMIT ?",
                    (limit,),
                ).fetchall()
                recons = db.execute(
                    "SELECT payload_json FROM reconciliation_events ORDER BY checkpoint_ns DESC LIMIT 20"
                ).fetchall()
                risk_evs = db.execute(
                    "SELECT payload_json FROM risk_state_events ORDER BY event_ns DESC LIMIT 30"
                ).fetchall()
                cmds = db.execute(
                    "SELECT idempotency_key, command_id, command_type, status, processed_ms, result_json "
                    "FROM command_executions ORDER BY processed_ms DESC LIMIT ?",
                    (limit,),
                ).fetchall()
                pending = db.execute(
                    "SELECT action_id, episode_id, revision, symbol, direction, status, expires_ms, snooze_until_ms, updated_ms "
                    "FROM pending_user_actions ORDER BY updated_ms DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            if ws is None:
                return None
            return {
                "worker_state": row_to_worker_state(ws),
                "fills": [json.loads(r["payload_json"]) for r in fills],
                "order_events": [json.loads(r["payload_json"]) for r in orders],
                "reconciliations": [json.loads(r["payload_json"]) for r in recons],
                "risk_state_events": [json.loads(r["payload_json"]) for r in risk_evs],
                "commands": [row_to_command_execution(r) for r in cmds],
                "pending_user_actions": [dict(r) for r in pending],
            }
        except (OSError, ValueError, sqlite3.Error, json.JSONDecodeError):
            return None

    def read_execution_lift(
        self,
        *,
        symbol: str | None = None,
        episode_id: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Compute live ExecutionLift (Observed - Shadow) projection from trade_execution.sqlite."""
        if not self.path.exists():
            return _unavailable_execution_lift()
        try:
            with self._open() as db:
                rows = db.execute(
                    """SELECT pair_id, symbol, episode_id, recorded_ms,
                              observed_net_pnl_usdt, shadow_net_pnl_usdt, execution_lift_usdt,
                              notional_usdt, observed_minus_shadow_bps,
                              delta_gross_price_pnl_usdt, delta_fees_usdt, delta_funding_usdt,
                              adverse_selection_diagnostic_bps, double_count_guard_passed
                       FROM execution_lift_records
                       WHERE (? IS NULL OR symbol=?)
                         AND (? IS NULL OR episode_id=?)
                       ORDER BY recorded_ms DESC LIMIT ?""",
                    (symbol, symbol, episode_id, episode_id, limit),
                ).fetchall()
        except (OSError, ValueError, sqlite3.Error):
            return _unavailable_execution_lift()

        if not rows:
            return _unavailable_execution_lift(zero_totals=True)

        total_lift = Decimal("0")
        total_obs = Decimal("0")
        total_shd = Decimal("0")
        total_notional = Decimal("0")
        guard_ok = True
        records: list[dict[str, Any]] = []
        for r in rows:
            lift_d = Decimal(r["execution_lift_usdt"])
            obs_d = Decimal(r["observed_net_pnl_usdt"])
            shd_d = Decimal(r["shadow_net_pnl_usdt"])
            not_d = Decimal(r["notional_usdt"])
            total_lift += lift_d
            total_obs += obs_d
            total_shd += shd_d
            total_notional += not_d
            guard_ok = guard_ok and bool(r["double_count_guard_passed"])
            records.append(
                {
                    "pair_id": r["pair_id"],
                    "symbol": r["symbol"],
                    "episode_id": r["episode_id"],
                    "recorded_ms": r["recorded_ms"],
                    "observed_net_pnl_usdt": amount(obs_d),
                    "shadow_net_pnl_usdt": amount(shd_d),
                    "execution_lift_usdt": amount(lift_d),
                    "notional_usdt": amount(not_d),
                    "observed_minus_shadow_bps": amount(r["observed_minus_shadow_bps"]),
                    "delta_gross_price_pnl_usdt": amount(r["delta_gross_price_pnl_usdt"]),
                    "delta_fees_usdt": amount(r["delta_fees_usdt"]),
                    "delta_funding_usdt": amount(r["delta_funding_usdt"]),
                    "adverse_selection_diagnostic_bps": amount(
                        r["adverse_selection_diagnostic_bps"]
                    ),
                    "double_count_guard_passed": bool(r["double_count_guard_passed"]),
                }
            )
        weighted_bps = (
            amount(total_lift / total_notional * Decimal("10000"))
            if total_notional > Decimal("0")
            else None
        )
        return {
            "status": "AVAILABLE",
            "observed_minus_shadow_bps": weighted_bps,
            "total_execution_lift_usdt": amount(total_lift),
            "total_observed_net_pnl_usdt": amount(total_obs),
            "total_shadow_net_pnl_usdt": amount(total_shd),
            "sample_count": len(records),
            "double_count_guard_passed": guard_ok,
            "records": records,
        }
