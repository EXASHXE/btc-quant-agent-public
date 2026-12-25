"""SQLite persistence and read-only projection for execution/trade_execution.sqlite.

Ownership contract (INFRA20_CONTRACTS Section 3):
  - ``PRAGMA journal_mode=DELETE`` strictly preserved.
  - ``ExecutionStore`` (write) is owned exclusively by ``quant-execution-worker``.
  - ``ExecutionReader`` (query-only) is used by ``quant_api`` and AI tools.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from contextlib import contextmanager, nullcontext
from decimal import Decimal
from pathlib import Path
from typing import Any

from quant_core.execution_kernel import (
    ExecutionEventLedger,
    ExecutionLiftResult,
    FillEvent,
    FundingEvent,
    IntentEvent,
    MarkoutEvent,
    OrderEvent,
    ReconciliationEvent,
    RiskStateEvent,
    canonical_jsonable,
)
from quant_transport.budget import secure_database
from quant_transport.sqlite_util import ensure_domain_schema, open_readonly_sqlite, open_rw_sqlite

from .schemas import amount

EXECUTION_APP_ID = 0x51455845  # "QEXE"
EXECUTION_USER_VERSION = 1

EXECUTION_DDL = (
    """CREATE TABLE IF NOT EXISTS pilot_checkpoint (
       id INTEGER PRIMARY KEY CHECK(id = 1), snapshot_json TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS worker_state (
       id INTEGER PRIMARY KEY CHECK(id = 1),
       trade_mode TEXT NOT NULL,
       account_state TEXT NOT NULL,
       connection_epoch INTEGER NOT NULL,
       cash_usdt TEXT NOT NULL,
       total_fees_usdt TEXT NOT NULL,
       total_funding_usdt TEXT NOT NULL,
       day_start_nav_usdt TEXT NOT NULL,
       current_nav_usdt TEXT NOT NULL,
       external_cashflows_total_usdt TEXT NOT NULL,
       external_cashflows_today_usdt TEXT NOT NULL,
       daily_loss_tier TEXT NOT NULL CHECK(daily_loss_tier IN ('D0','D1','D2')),
       daily_loss_used_pct TEXT NOT NULL,
       daily_loss_limit_pct TEXT NOT NULL,
       kill_switch_armed INTEGER NOT NULL CHECK(kill_switch_armed IN (0,1)),
       last_utc_day INTEGER,
       positions_json TEXT NOT NULL,
       active_risk_locks_json TEXT NOT NULL,
       sticky_halt_reasons_json TEXT NOT NULL,
       open_orders_json TEXT NOT NULL,
       heartbeat_ms INTEGER NOT NULL,
       updated_ms INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS intent_events (
       intent_id TEXT PRIMARY KEY,
       pair_id TEXT NOT NULL,
       signal_id TEXT NOT NULL,
       symbol TEXT NOT NULL,
       side INTEGER NOT NULL,
       intent_kind TEXT NOT NULL,
       origin_ms INTEGER NOT NULL,
       admission_status TEXT NOT NULL,
       reject_code TEXT,
       payload_json TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS order_events (
       event_id TEXT PRIMARY KEY,
       intent_id TEXT NOT NULL,
       client_order_id TEXT NOT NULL,
       event_seq INTEGER NOT NULL,
       event_type TEXT NOT NULL,
       order_state TEXT NOT NULL,
       local_utc_ns INTEGER NOT NULL,
       payload_json TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS fill_events (
       fill_id TEXT PRIMARY KEY,
       intent_id TEXT NOT NULL,
       client_order_id TEXT NOT NULL,
       pair_id TEXT NOT NULL,
       fill_ns INTEGER NOT NULL,
       fill_px TEXT NOT NULL,
       fill_qty TEXT NOT NULL,
       fee_usdt TEXT NOT NULL,
       slippage_bps TEXT NOT NULL,
       payload_json TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS markout_events (
       fill_id TEXT NOT NULL,
       horizon_ms INTEGER NOT NULL,
       valid INTEGER NOT NULL CHECK(valid IN (0,1)),
       payload_json TEXT NOT NULL,
       PRIMARY KEY(fill_id, horizon_ms))""",
    """CREATE TABLE IF NOT EXISTS funding_events (
       settlement_id TEXT PRIMARY KEY,
       symbol TEXT NOT NULL,
       settlement_ns INTEGER NOT NULL,
       observed_funding TEXT NOT NULL,
       payload_json TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS reconciliation_events (
       reconcile_id TEXT PRIMARY KEY,
       checkpoint_ns INTEGER NOT NULL,
       connection_epoch INTEGER NOT NULL,
       severity TEXT NOT NULL,
       action TEXT NOT NULL,
       resolved INTEGER NOT NULL CHECK(resolved IN (0,1)),
       payload_json TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS risk_state_events (
       event_id TEXT PRIMARY KEY,
       event_ns INTEGER NOT NULL,
       event_kind TEXT NOT NULL,
       lock_name TEXT,
       reason TEXT NOT NULL,
       payload_json TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS ledger_replay_log (
       seq INTEGER PRIMARY KEY AUTOINCREMENT,
       table_name TEXT NOT NULL,
       record_id TEXT NOT NULL,
       payload_json TEXT NOT NULL,
       UNIQUE(table_name, record_id))""",
    """CREATE TABLE IF NOT EXISTS command_executions (
       idempotency_key TEXT PRIMARY KEY,
       command_id TEXT NOT NULL,
       command_type TEXT NOT NULL,
       status TEXT NOT NULL,
       processed_ms INTEGER NOT NULL,
       result_json TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS pending_user_actions (
       action_id TEXT PRIMARY KEY,
       episode_id TEXT NOT NULL,
       revision INTEGER NOT NULL,
       symbol TEXT NOT NULL,
       direction TEXT NOT NULL,
       status TEXT NOT NULL CHECK(status IN ('PENDING_USER_ACTION','CONFIRMED','CANCELED','SNOOZED','MANUAL_REVIEW','EXPIRED')),
       expires_ms INTEGER NOT NULL,
       snooze_until_ms INTEGER,
       created_ms INTEGER NOT NULL,
       updated_ms INTEGER NOT NULL,
       detail_json TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS execution_lift_records (
       pair_id TEXT PRIMARY KEY,
       symbol TEXT NOT NULL,
       episode_id TEXT,
       recorded_ms INTEGER NOT NULL,
       observed_net_pnl_usdt TEXT NOT NULL,
       shadow_net_pnl_usdt TEXT NOT NULL,
       execution_lift_usdt TEXT NOT NULL,
       notional_usdt TEXT NOT NULL,
       observed_minus_shadow_bps TEXT,
       delta_gross_price_pnl_usdt TEXT NOT NULL,
       delta_fees_usdt TEXT NOT NULL,
       delta_funding_usdt TEXT NOT NULL,
       adverse_selection_diagnostic_bps TEXT,
       double_count_guard_passed INTEGER NOT NULL CHECK(double_count_guard_passed IN (0,1)))""",
)


def _dump(value: Any) -> str:
    return json.dumps(canonical_jsonable(value), sort_keys=True, separators=(",", ":"), allow_nan=False)


class ExecutionStore:
    """Exclusive single-writer SQLite store owned by quant-execution-worker (DELETE journal)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        secure_database(path)
        with self.write(initial=True) as db:
            ensure_domain_schema(
                db,
                primary_app_id=EXECUTION_APP_ID,
                primary_user_version=EXECUTION_USER_VERSION,
                ddl=EXECUTION_DDL,
            )

    @contextmanager
    def write(self, *, initial: bool = False):
        with open_rw_sqlite(
            self.path,
            app_id=None if initial else EXECUTION_APP_ID,
            user_version=None if initial else EXECUTION_USER_VERSION,
            require_delete_journal=True,
            foreign_keys=True,
            begin="IMMEDIATE",
        ) as db:
            yield db

    @contextmanager
    def read(self):
        with open_readonly_sqlite(
            self.path,
            app_id=EXECUTION_APP_ID,
            user_version=EXECUTION_USER_VERSION,
            require_delete_journal=True,
            row_factory=sqlite3.Row,
        ) as db:
            yield db

    def _tx(self, db: sqlite3.Connection | None):
        return nullcontext(db) if db is not None else self.write()

    def save_worker_state(
        self, state: dict[str, Any], *, db: sqlite3.Connection | None = None
    ) -> None:
        with self._tx(db) as conn:
            conn.execute(
                """INSERT INTO worker_state (
                     id, trade_mode, account_state, connection_epoch,
                     cash_usdt, total_fees_usdt, total_funding_usdt,
                     day_start_nav_usdt, current_nav_usdt,
                     external_cashflows_total_usdt, external_cashflows_today_usdt,
                     daily_loss_tier, daily_loss_used_pct, daily_loss_limit_pct,
                     kill_switch_armed, last_utc_day,
                     positions_json, active_risk_locks_json, sticky_halt_reasons_json,
                     open_orders_json, heartbeat_ms, updated_ms
                   ) VALUES (1,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                     trade_mode=excluded.trade_mode,
                     account_state=excluded.account_state,
                     connection_epoch=excluded.connection_epoch,
                     cash_usdt=excluded.cash_usdt,
                     total_fees_usdt=excluded.total_fees_usdt,
                     total_funding_usdt=excluded.total_funding_usdt,
                     day_start_nav_usdt=excluded.day_start_nav_usdt,
                     current_nav_usdt=excluded.current_nav_usdt,
                     external_cashflows_total_usdt=excluded.external_cashflows_total_usdt,
                     external_cashflows_today_usdt=excluded.external_cashflows_today_usdt,
                     daily_loss_tier=excluded.daily_loss_tier,
                     daily_loss_used_pct=excluded.daily_loss_used_pct,
                     daily_loss_limit_pct=excluded.daily_loss_limit_pct,
                     kill_switch_armed=excluded.kill_switch_armed,
                     last_utc_day=excluded.last_utc_day,
                     positions_json=excluded.positions_json,
                     active_risk_locks_json=excluded.active_risk_locks_json,
                     sticky_halt_reasons_json=excluded.sticky_halt_reasons_json,
                     open_orders_json=excluded.open_orders_json,
                     heartbeat_ms=excluded.heartbeat_ms,
                     updated_ms=excluded.updated_ms""",
                (
                    state["trade_mode"],
                    state["account_state"],
                    int(state["connection_epoch"]),
                    str(state["cash_usdt"]),
                    str(state["total_fees_usdt"]),
                    str(state["total_funding_usdt"]),
                    str(state["day_start_nav_usdt"]),
                    str(state["current_nav_usdt"]),
                    str(state["external_cashflows_total_usdt"]),
                    str(state["external_cashflows_today_usdt"]),
                    state["daily_loss_tier"],
                    str(state["daily_loss_used_pct"]),
                    str(state["daily_loss_limit_pct"]),
                    1 if state["kill_switch_armed"] else 0,
                    state["last_utc_day"],
                    _dump(state["positions"]),
                    _dump(state["active_risk_locks"]),
                    _dump(state["sticky_halt_reasons"]),
                    _dump(state["open_orders"]),
                    int(state["heartbeat_ms"]),
                    int(state["updated_ms"]),
                ),
            )

    def sync_ledger(
        self, ledger: ExecutionEventLedger, *, db: sqlite3.Connection | None = None
    ) -> None:
        """Persist all newly appended 6-table telemetry + RiskStateEvent rows idempotently."""
        with self._tx(db) as conn:
            timeline = {"order_events": [], "fill_events": [], "risk_state_events": []}
            for ev in ledger.intent_events:
                payload = _dump(ev)
                conn.execute(
                    """INSERT OR IGNORE INTO intent_events (
                         intent_id, pair_id, signal_id, symbol, side, intent_kind,
                         origin_ms, admission_status, reject_code, payload_json
                       ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (
                        ev.intent_id,
                        ev.pair_id,
                        ev.signal_id,
                        ev.symbol,
                        ev.side,
                        ev.intent_kind,
                        ev.origin_ms,
                        ev.admission_status,
                        ev.reject_code,
                        payload,
                    ),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO ledger_replay_log(table_name,record_id,payload_json) VALUES (?,?,?)",
                    ("intent_events", ev.intent_id, payload),
                )
            for ev in ledger.order_events:
                payload = _dump(ev)
                conn.execute(
                    """INSERT OR IGNORE INTO order_events (
                         event_id, intent_id, client_order_id, event_seq, event_type,
                         order_state, local_utc_ns, payload_json
                       ) VALUES (?,?,?,?,?,?,?,?)""",
                    (
                        ev.event_id,
                        ev.intent_id,
                        ev.client_order_id,
                        ev.event_seq,
                        ev.event_type,
                        ev.order_state,
                        ev.local_utc_ns,
                        payload,
                    ),
                )
                timeline["order_events"].append(("order_events", ev.event_id, payload))
            for ev in ledger.fill_events:
                payload = _dump(ev)
                conn.execute(
                    """INSERT OR IGNORE INTO fill_events (
                         fill_id, intent_id, client_order_id, pair_id, fill_ns,
                         fill_px, fill_qty, fee_usdt, slippage_bps, payload_json
                       ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (
                        ev.fill_id,
                        ev.intent_id,
                        ev.client_order_id,
                        ev.pair_id,
                        ev.fill_ns,
                        str(ev.fill_px),
                        str(ev.fill_qty),
                        str(ev.fee_usdt),
                        str(ev.slippage_bps),
                        payload,
                    ),
                )
                timeline["fill_events"].append(("fill_events", ev.fill_id, payload))
            for ev in ledger.markout_events:
                payload = _dump(ev)
                conn.execute(
                    """INSERT OR IGNORE INTO markout_events (fill_id, horizon_ms, valid, payload_json)
                       VALUES (?,?,?,?)""",
                    (ev.fill_id, ev.horizon_ms, 1 if ev.valid else 0, payload),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO ledger_replay_log(table_name,record_id,payload_json) VALUES (?,?,?)",
                    ("markout_events", f"{ev.fill_id}:{ev.horizon_ms}", payload),
                )
            for ev in ledger.funding_events:
                payload = _dump(ev)
                conn.execute(
                    """INSERT OR IGNORE INTO funding_events (
                         settlement_id, symbol, settlement_ns, observed_funding, payload_json
                       ) VALUES (?,?,?,?,?)""",
                    (
                        ev.settlement_id,
                        ev.symbol,
                        ev.settlement_ns,
                        str(ev.observed_funding),
                        payload,
                    ),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO ledger_replay_log(table_name,record_id,payload_json) VALUES (?,?,?)",
                    ("funding_events", ev.settlement_id, payload),
                )
            for ev in ledger.reconciliation_events:
                payload = _dump(ev)
                conn.execute(
                    """INSERT OR IGNORE INTO reconciliation_events (
                         reconcile_id, checkpoint_ns, connection_epoch, severity,
                         action, resolved, payload_json
                       ) VALUES (?,?,?,?,?,?,?)""",
                    (
                        ev.reconcile_id,
                        ev.checkpoint_ns,
                        ev.connection_epoch,
                        ev.severity,
                        ev.action,
                        1 if ev.resolved else 0,
                        payload,
                    ),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO ledger_replay_log(table_name,record_id,payload_json) VALUES (?,?,?)",
                    ("reconciliation_events", ev.reconcile_id, payload),
                )
            for ev in ledger.risk_state_events:
                payload = _dump(ev)
                conn.execute(
                    """INSERT OR IGNORE INTO risk_state_events (
                         event_id, event_ns, event_kind, lock_name, reason, payload_json
                       ) VALUES (?,?,?,?,?,?)""",
                    (
                        ev.event_id,
                        ev.event_ns,
                        ev.event_kind,
                        ev.lock_name,
                        ev.reason,
                        payload,
                    ),
                )
                timeline["risk_state_events"].append(("risk_state_events", ev.event_id, payload))

            # A single cycle can interleave fills, replacement protection and risk events.
            # Grouping by SQL table here would manufacture a clock regression on restart.
            streams = {name: iter(rows) for name, rows in timeline.items()}
            conn.executemany(
                "INSERT OR IGNORE INTO ledger_replay_log(table_name,record_id,payload_json) VALUES (?,?,?)",
                (next(streams[name]) for name in ledger.processing_streams),
            )

    def load_ledger(self) -> ExecutionEventLedger:
        """Reconstruct canonical ExecutionEventLedger from durable SQLite replay log."""
        ledger = ExecutionEventLedger()
        with self.read() as db:
            rows = db.execute(
                "SELECT table_name, payload_json FROM ledger_replay_log ORDER BY seq ASC"
            ).fetchall()
        for row in rows:
            table = row["table_name"]
            data = json.loads(row["payload_json"])
            if table == "intent_events":
                ledger.append_intent(IntentEvent(**data))
            elif table == "order_events":
                ledger.append_order(OrderEvent(**data))
            elif table == "fill_events":
                ledger.append_fill(FillEvent(**data))
            elif table == "markout_events":
                ledger.append_markout(MarkoutEvent(**data))
            elif table == "funding_events":
                ledger.append_funding(FundingEvent(**data))
            elif table == "reconciliation_events":
                ledger.append_reconciliation(ReconciliationEvent(**data))
            elif table == "risk_state_events":
                ledger.append_risk_state(RiskStateEvent(**data))
        return ledger

    def record_command_execution(
        self,
        *,
        idempotency_key: str,
        command_id: str,
        command_type: str,
        status: str,
        processed_ms: int,
        result: dict[str, Any],
        db: sqlite3.Connection | None = None,
    ) -> None:
        with self._tx(db) as conn:
            conn.execute(
                """INSERT OR REPLACE INTO command_executions (
                     idempotency_key, command_id, command_type, status, processed_ms, result_json
                   ) VALUES (?,?,?,?,?,?)""",
                (idempotency_key, command_id, command_type, status, processed_ms, _dump(result)),
            )

    def get_command_execution(self, idempotency_key: str) -> dict[str, Any] | None:
        """Return a previously persisted command execution by idempotency_key, if any."""
        with self.read() as db:
            row = db.execute(
                """SELECT idempotency_key, command_id, command_type, status, processed_ms, result_json
                   FROM command_executions WHERE idempotency_key=?""",
                (idempotency_key,),
            ).fetchone()
        if row is None:
            return None
        return {
            "idempotency_key": row["idempotency_key"],
            "command_id": row["command_id"],
            "command_type": row["command_type"],
            "status": row["status"],
            "processed_ms": row["processed_ms"],
            "result": json.loads(row["result_json"]),
        }

    def get_executed_idempotency_keys(self, idempotency_keys: Sequence[str]) -> set[str]:
        """Return the subset of ``idempotency_keys`` already committed in ``command_executions``."""
        keys = list(dict.fromkeys(idempotency_keys))
        if not keys:
            return set()
        placeholders = ",".join("?" for _ in keys)
        with self.read() as db:
            rows = db.execute(
                f"SELECT idempotency_key FROM command_executions WHERE idempotency_key IN ({placeholders})",
                keys,
            ).fetchall()
        return {str(r["idempotency_key"]) for r in rows}

    def commit_atomic(
        self,
        *,
        ledger: ExecutionEventLedger,
        worker_state: dict[str, Any],
        command_execution: dict[str, Any] | None = None,
        pending_actions: Sequence[dict[str, Any]] = (),
        execution_lifts: Sequence[dict[str, Any]] = (),
        transition_overdue_before_ms: int | None = None,
    ) -> list[dict[str, Any]]:
        """Commit ledger delta, staged side-tables, overdue transitions, worker_state, and command receipt in ONE SQLite tx."""
        with self.write() as db:
            self.sync_ledger(ledger, db=db)
            for action in pending_actions:
                self.upsert_pending_action(**action, db=db)
            for lift_rec in execution_lifts:
                self.record_execution_lift(**lift_rec, db=db)
            moved_overdue = (
                self.transition_overdue_pending_actions(transition_overdue_before_ms, db=db)
                if transition_overdue_before_ms is not None
                else []
            )
            self.save_worker_state(worker_state, db=db)
            if "pilot" in worker_state:
                db.execute(
                    "INSERT INTO pilot_checkpoint VALUES (1, ?) ON CONFLICT(id) DO UPDATE "
                    "SET snapshot_json=excluded.snapshot_json",
                    (_dump(worker_state["pilot"]),),
                )
            if command_execution is not None:
                cmd_exec = dict(command_execution)
                if (
                    transition_overdue_before_ms is not None
                    and isinstance(cmd_exec.get("result"), dict)
                    and "overdue_moved_to_manual_review" in cmd_exec["result"]
                ):
                    cmd_exec["result"] = {
                        **cmd_exec["result"],
                        "overdue_moved_to_manual_review": len(moved_overdue),
                    }
                self.record_command_execution(**cmd_exec, db=db)
        return moved_overdue

    def upsert_pending_action(
        self,
        *,
        action_id: str,
        episode_id: str,
        revision: int,
        symbol: str,
        direction: str,
        status: str,
        expires_ms: int,
        now_ms: int,
        snooze_until_ms: int | None = None,
        detail: dict[str, Any] | None = None,
        db: sqlite3.Connection | None = None,
    ) -> None:
        with self._tx(db) as conn:
            conn.execute(
                """INSERT INTO pending_user_actions (
                     action_id, episode_id, revision, symbol, direction, status,
                     expires_ms, snooze_until_ms, created_ms, updated_ms, detail_json
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(action_id) DO UPDATE SET
                     status=excluded.status,
                     expires_ms=excluded.expires_ms,
                     snooze_until_ms=excluded.snooze_until_ms,
                     updated_ms=excluded.updated_ms,
                     detail_json=excluded.detail_json""",
                (
                    action_id,
                    episode_id,
                    revision,
                    symbol,
                    direction,
                    status,
                    expires_ms,
                    snooze_until_ms,
                    now_ms,
                    now_ms,
                    _dump(detail or {}),
                ),
            )

    def transition_overdue_pending_actions(
        self, now_ms: int, *, db: sqlite3.Connection | None = None
    ) -> list[dict[str, Any]]:
        """Move overdue PENDING_USER_ACTION rows to MANUAL_REVIEW upon restart/reconcile."""
        moved: list[dict[str, Any]] = []
        with self._tx(db) as conn:
            rows = conn.execute(
                """SELECT action_id, episode_id, revision, symbol, direction, expires_ms
                   FROM pending_user_actions
                   WHERE status='PENDING_USER_ACTION' AND expires_ms <= ?""",
                (now_ms,),
            ).fetchall()
            for r in rows:
                conn.execute(
                    """UPDATE pending_user_actions
                       SET status='MANUAL_REVIEW', updated_ms=?
                       WHERE action_id=?""",
                    (now_ms, r[0]),
                )
                moved.append(
                    {
                        "action_id": r[0],
                        "episode_id": r[1],
                        "revision": r[2],
                        "symbol": r[3],
                        "direction": r[4],
                        "expires_ms": r[5],
                        "status": "MANUAL_REVIEW",
                    }
                )
        return moved

    def record_execution_lift(
        self,
        lift: ExecutionLiftResult,
        *,
        symbol: str,
        notional_usdt: Decimal,
        recorded_ms: int,
        episode_id: str | None = None,
        db: sqlite3.Connection | None = None,
    ) -> None:
        bps: str | None = None
        if notional_usdt > Decimal("0"):
            bps = amount(lift.execution_lift_usdt / notional_usdt * Decimal("10000"))
        with self._tx(db) as conn:
            conn.execute(
                """INSERT OR REPLACE INTO execution_lift_records (
                     pair_id, symbol, episode_id, recorded_ms,
                     observed_net_pnl_usdt, shadow_net_pnl_usdt, execution_lift_usdt,
                     notional_usdt, observed_minus_shadow_bps,
                     delta_gross_price_pnl_usdt, delta_fees_usdt, delta_funding_usdt,
                     adverse_selection_diagnostic_bps, double_count_guard_passed
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    lift.pair_id,
                    symbol,
                    episode_id,
                    recorded_ms,
                    amount(lift.observed_net_pnl_usdt),
                    amount(lift.shadow_net_pnl_usdt),
                    amount(lift.execution_lift_usdt),
                    amount(notional_usdt),
                    bps,
                    amount(lift.delta_gross_price_pnl_usdt),
                    amount(lift.delta_fees_usdt),
                    amount(lift.delta_funding_usdt),
                    amount(lift.adverse_selection_diagnostic_bps),
                    1 if lift.double_count_guard_passed else 0,
                ),
            )


class ExecutionReader:
    """Strictly read-only SQLite projection of execution/trade_execution.sqlite for quant_api."""

    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def _open(self):
        with open_readonly_sqlite(
            self.path,
            app_id=EXECUTION_APP_ID,
            user_version=EXECUTION_USER_VERSION,
            require_delete_journal=True,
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
            if row is None:
                return None
            return {
                "trade_mode": row["trade_mode"],
                "account_state": row["account_state"],
                "connection_epoch": row["connection_epoch"],
                "cash_usdt": amount(row["cash_usdt"]),
                "total_fees_usdt": amount(row["total_fees_usdt"]),
                "total_funding_usdt": amount(row["total_funding_usdt"]),
                "day_start_nav_usdt": amount(row["day_start_nav_usdt"]),
                "current_nav_usdt": amount(row["current_nav_usdt"]),
                "external_cashflows_total_usdt": amount(row["external_cashflows_total_usdt"]),
                "external_cashflows_today_usdt": amount(row["external_cashflows_today_usdt"]),
                "daily_loss_tier": row["daily_loss_tier"],
                "daily_loss_used_pct": amount(row["daily_loss_used_pct"]),
                "daily_loss_limit_pct": amount(row["daily_loss_limit_pct"]),
                "kill_switch_armed": bool(row["kill_switch_armed"]),
                "last_utc_day": row["last_utc_day"],
                "positions": json.loads(row["positions_json"]),
                "active_risk_locks": json.loads(row["active_risk_locks_json"]),
                "sticky_halt_reasons": json.loads(row["sticky_halt_reasons_json"]),
                "open_orders": json.loads(row["open_orders_json"]),
                "heartbeat_ms": row["heartbeat_ms"],
                "updated_ms": row["updated_ms"],
            }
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
            if row is None:
                return None
            return {
                "idempotency_key": row["idempotency_key"],
                "command_id": row["command_id"],
                "command_type": row["command_type"],
                "status": row["status"],
                "processed_ms": row["processed_ms"],
                "result": json.loads(row["result_json"]),
            }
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
                "worker_state": {
                    "trade_mode": ws["trade_mode"],
                    "account_state": ws["account_state"],
                    "connection_epoch": ws["connection_epoch"],
                    "cash_usdt": amount(ws["cash_usdt"]),
                    "total_fees_usdt": amount(ws["total_fees_usdt"]),
                    "total_funding_usdt": amount(ws["total_funding_usdt"]),
                    "day_start_nav_usdt": amount(ws["day_start_nav_usdt"]),
                    "current_nav_usdt": amount(ws["current_nav_usdt"]),
                    "external_cashflows_total_usdt": amount(ws["external_cashflows_total_usdt"]),
                    "external_cashflows_today_usdt": amount(ws["external_cashflows_today_usdt"]),
                    "daily_loss_tier": ws["daily_loss_tier"],
                    "daily_loss_used_pct": amount(ws["daily_loss_used_pct"]),
                    "daily_loss_limit_pct": amount(ws["daily_loss_limit_pct"]),
                    "kill_switch_armed": bool(ws["kill_switch_armed"]),
                    "last_utc_day": ws["last_utc_day"],
                    "positions": json.loads(ws["positions_json"]),
                    "active_risk_locks": json.loads(ws["active_risk_locks_json"]),
                    "sticky_halt_reasons": json.loads(ws["sticky_halt_reasons_json"]),
                    "open_orders": json.loads(ws["open_orders_json"]),
                    "heartbeat_ms": ws["heartbeat_ms"],
                    "updated_ms": ws["updated_ms"],
                },
                "fills": [json.loads(r["payload_json"]) for r in fills],
                "order_events": [json.loads(r["payload_json"]) for r in orders],
                "reconciliations": [json.loads(r["payload_json"]) for r in recons],
                "risk_state_events": [json.loads(r["payload_json"]) for r in risk_evs],
                "commands": [
                    {
                        "idempotency_key": r["idempotency_key"],
                        "command_id": r["command_id"],
                        "command_type": r["command_type"],
                        "status": r["status"],
                        "processed_ms": r["processed_ms"],
                        "result": json.loads(r["result_json"]),
                    }
                    for r in cmds
                ],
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
            return {
                "status": "UNAVAILABLE",
                "observed_minus_shadow_bps": None,
                "total_execution_lift_usdt": None,
                "total_observed_net_pnl_usdt": None,
                "total_shadow_net_pnl_usdt": None,
                "sample_count": 0,
                "double_count_guard_passed": True,
                "records": [],
            }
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
            return {
                "status": "UNAVAILABLE",
                "observed_minus_shadow_bps": None,
                "total_execution_lift_usdt": None,
                "total_observed_net_pnl_usdt": None,
                "total_shadow_net_pnl_usdt": None,
                "sample_count": 0,
                "double_count_guard_passed": True,
                "records": [],
            }

        if not rows:
            return {
                "status": "UNAVAILABLE",
                "observed_minus_shadow_bps": None,
                "total_execution_lift_usdt": "0",
                "total_observed_net_pnl_usdt": "0",
                "total_shadow_net_pnl_usdt": "0",
                "sample_count": 0,
                "double_count_guard_passed": True,
                "records": [],
            }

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
