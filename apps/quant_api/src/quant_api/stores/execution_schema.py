"""SQLite schema constants and row decoders for execution/trade_execution.sqlite."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..schemas import amount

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


def row_to_worker_state(row: sqlite3.Row) -> dict[str, Any]:
    """Decode a ``worker_state`` row into canonical API dictionary format."""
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


def row_to_command_execution(row: sqlite3.Row) -> dict[str, Any]:
    """Decode a ``command_executions`` row into canonical dictionary format."""
    return {
        "idempotency_key": row["idempotency_key"],
        "command_id": row["command_id"],
        "command_type": row["command_type"],
        "status": row["status"],
        "processed_ms": row["processed_ms"],
        "result": json.loads(row["result_json"]),
    }
