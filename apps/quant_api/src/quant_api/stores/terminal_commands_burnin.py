"""Durable command queue and PILOT-1 burn-in telemetry/outbox operations for TerminalStore."""

from __future__ import annotations

import json
import secrets
from typing import Any

from ._sqlite import dump_compact_json
from .terminal_schema import (
    _UNSET,
    BURNIN_LIVE_SLOTS_TABLE,
    BURNIN_NOTIFICATION_OUTBOX_TABLE,
    BURNIN_TELEMETRY_TABLE,
    OUTBOX_STATUSES,
)


class _TerminalCommandsBurninMixin:
    """Mixin implementing execution_commands queue and PILOT-1 burn-in telemetry/outbox tables."""

    # ------------------------------------------------------------------
    # Bounded Durable Command Boundary (quant-api sole writer)
    # ------------------------------------------------------------------
    def enqueue_command(
        self,
        *,
        idempotency_key: str,
        command_type: str,
        schema_version: str,
        payload_sha256: str,
        payload: dict[str, Any],
        submitted_by: str,
        submitted_ms: int,
    ) -> tuple[bool, dict[str, Any]]:
        """Persist an idempotent command in terminal_app.sqlite.

        Returns ``(created_new, record)``. Raises ``ValueError('IDEMPOTENCY_CONFLICT')``
        if the same ``idempotency_key`` was already submitted with a different payload digest.
        """
        encoded = dump_compact_json(payload)
        with self.write() as db:
            existing = db.execute(
                """SELECT command_id, command_type, schema_version, payload_sha256,
                          payload_json, submitted_by, submitted_ms, status, result_json
                   FROM execution_commands WHERE idempotency_key=?""",
                (idempotency_key,),
            ).fetchone()
            if existing is not None:
                if existing[3] != payload_sha256:
                    raise ValueError("IDEMPOTENCY_CONFLICT")
                return False, {
                    "idempotency_key": idempotency_key,
                    "command_id": existing[0],
                    "command_type": existing[1],
                    "schema_version": existing[2],
                    "payload_sha256": existing[3],
                    "payload": json.loads(existing[4]),
                    "submitted_by": existing[5],
                    "submitted_ms": existing[6],
                    "status": existing[7],
                    "result": json.loads(existing[8]) if existing[8] else None,
                }
            command_id = f"cmd-{secrets.token_hex(8)}"
            db.execute(
                """INSERT INTO execution_commands (
                     idempotency_key, command_id, command_type, schema_version,
                     payload_sha256, payload_json, submitted_by, submitted_ms, status, result_json
                   ) VALUES (?,?,?,?,?,?,?,?,'PENDING',NULL)""",
                (
                    idempotency_key,
                    command_id,
                    command_type,
                    schema_version,
                    payload_sha256,
                    encoded,
                    submitted_by,
                    submitted_ms,
                ),
            )
        return True, {
            "idempotency_key": idempotency_key,
            "command_id": command_id,
            "command_type": command_type,
            "schema_version": schema_version,
            "payload_sha256": payload_sha256,
            "payload": payload,
            "submitted_by": submitted_by,
            "submitted_ms": submitted_ms,
            "status": "PENDING",
            "result": None,
        }

    def update_command_status(
        self,
        idempotency_key: str,
        *,
        status: str,
        result: dict[str, Any],
    ) -> None:
        encoded = dump_compact_json(result)
        with self.write() as db:
            db.execute(
                "UPDATE execution_commands SET status=?, result_json=? WHERE idempotency_key=?",
                (status, encoded, idempotency_key),
            )

    def list_commands(self, *, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self.read() as db:
            rows = db.execute(
                """SELECT idempotency_key, command_id, command_type, schema_version,
                          payload_sha256, payload_json, submitted_by, submitted_ms, status, result_json
                   FROM execution_commands
                   WHERE (? IS NULL OR status=?)
                   ORDER BY submitted_ms DESC, command_id DESC LIMIT ?""",
                (status, status, limit),
            ).fetchall()
        return [
            {
                "idempotency_key": r[0],
                "command_id": r[1],
                "command_type": r[2],
                "schema_version": r[3],
                "payload_sha256": r[4],
                "payload": json.loads(r[5]),
                "submitted_by": r[6],
                "submitted_ms": r[7],
                "status": r[8],
                "result": json.loads(r[9]) if r[9] else None,
            }
            for r in rows
        ]

    def list_commands_fifo_page(
        self,
        *,
        status: str | None = "PENDING",
        after_submitted_ms: int | None = None,
        after_rowid: int | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return one deterministic oldest-first FIFO page ordered by ``(submitted_ms, rowid)``."""
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("INVALID_COMMAND_LIMIT")
        if (after_submitted_ms is None) != (after_rowid is None):
            raise ValueError("INVALID_COMMAND_CURSOR")
        with self.read() as db:
            if after_submitted_ms is None:
                rows = db.execute(
                    """SELECT rowid, idempotency_key, command_id, command_type, schema_version,
                              payload_sha256, payload_json, submitted_by, submitted_ms, status, result_json
                       FROM execution_commands
                       WHERE (? IS NULL OR status=?)
                       ORDER BY submitted_ms ASC, rowid ASC
                       LIMIT ?""",
                    (status, status, limit),
                ).fetchall()
            else:
                rows = db.execute(
                    """SELECT rowid, idempotency_key, command_id, command_type, schema_version,
                              payload_sha256, payload_json, submitted_by, submitted_ms, status, result_json
                       FROM execution_commands
                       WHERE (? IS NULL OR status=?)
                         AND (submitted_ms > ? OR (submitted_ms = ? AND rowid > ?))
                       ORDER BY submitted_ms ASC, rowid ASC
                       LIMIT ?""",
                    (status, status, after_submitted_ms, after_submitted_ms, after_rowid, limit),
                ).fetchall()
        return [
            {
                "rowid": int(r[0]),
                "idempotency_key": r[1],
                "command_id": r[2],
                "command_type": r[3],
                "schema_version": r[4],
                "payload_sha256": r[5],
                "payload": json.loads(r[6]),
                "submitted_by": r[7],
                "submitted_ms": int(r[8]),
                "status": r[9],
                "result": json.loads(r[10]) if r[10] else None,
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # PILOT-1 Burn-In Telemetry & Durable Notification Outbox
    # ------------------------------------------------------------------
    def upsert_burnin_telemetry(
        self,
        *,
        updated_ms: int,
        runner_id: str = "pilot1_stage_a",
        last_slot_ms: int | None | object = _UNSET,
        latest_venue_slot_ms: int | None | object = _UNSET,
        cursor_lag_slots: int | None | object = _UNSET,
        venue_clock_offset_ms: int | None | object = _UNSET,
        venue_bracket_width_ms: int | None | object = _UNSET,
        consecutive_errors: int | object = _UNSET,
        degraded_reason: str | None | object = _UNSET,
        last_slot_mode: str | None | object = _UNSET,
        increment_live: bool = False,
        increment_backfill: bool = False,
        last_live_slot_ms: int | None | object = _UNSET,
        last_backfill_slot_ms: int | None | object = _UNSET,
        last_live_completed_ms: int | None | object = _UNSET,
        last_live_latency_ms: int | None | object = _UNSET,
        catchup_mode: str | None | object = _UNSET,
        max_catchup_slots: int | None | object = _UNSET,
    ) -> dict[str, Any]:
        """Atomically persist burn-in runner telemetry in terminal_app.sqlite."""
        with self.write() as db:
            prev = db.execute(
                f"""SELECT last_slot_ms, latest_venue_slot_ms, cursor_lag_slots,
                           venue_clock_offset_ms, venue_bracket_width_ms,
                           consecutive_errors, degraded_reason, last_slot_mode,
                           live_slot_count, backfill_slot_count,
                           last_live_slot_ms, last_backfill_slot_ms,
                           last_live_completed_ms, last_live_latency_ms,
                           catchup_mode, max_catchup_slots
                    FROM {BURNIN_TELEMETRY_TABLE}
                    WHERE runner_id=?""",
                (runner_id,),
            ).fetchone()

            def _resolve(val: Any, idx: int, default: Any = None) -> Any:
                if val is not _UNSET:
                    return val
                return prev[idx] if prev is not None else default

            record = {
                "runner_id": runner_id,
                "updated_ms": int(updated_ms),
                "last_slot_ms": _resolve(last_slot_ms, 0),
                "latest_venue_slot_ms": _resolve(latest_venue_slot_ms, 1),
                "cursor_lag_slots": _resolve(cursor_lag_slots, 2),
                "venue_clock_offset_ms": _resolve(venue_clock_offset_ms, 3),
                "venue_bracket_width_ms": _resolve(venue_bracket_width_ms, 4),
                "consecutive_errors": int(_resolve(consecutive_errors, 5, 0)),
                "degraded_reason": _resolve(degraded_reason, 6),
                "last_slot_mode": _resolve(last_slot_mode, 7),
                "live_slot_count": (int(prev[8]) if prev is not None else 0)
                + (1 if increment_live else 0),
                "backfill_slot_count": (int(prev[9]) if prev is not None else 0)
                + (1 if increment_backfill else 0),
                "last_live_slot_ms": _resolve(last_live_slot_ms, 10),
                "last_backfill_slot_ms": _resolve(last_backfill_slot_ms, 11),
                "last_live_completed_ms": _resolve(last_live_completed_ms, 12),
                "last_live_latency_ms": _resolve(last_live_latency_ms, 13),
                "catchup_mode": _resolve(catchup_mode, 14),
                "max_catchup_slots": _resolve(max_catchup_slots, 15),
            }
            db.execute(
                f"""INSERT INTO {BURNIN_TELEMETRY_TABLE} (
                      runner_id, updated_ms, last_slot_ms, latest_venue_slot_ms,
                      cursor_lag_slots, venue_clock_offset_ms, venue_bracket_width_ms,
                      consecutive_errors, degraded_reason, last_slot_mode,
                      live_slot_count, backfill_slot_count,
                      last_live_slot_ms, last_backfill_slot_ms,
                      last_live_completed_ms, last_live_latency_ms,
                      catchup_mode, max_catchup_slots
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(runner_id) DO UPDATE SET
                      updated_ms=excluded.updated_ms,
                      last_slot_ms=excluded.last_slot_ms,
                      latest_venue_slot_ms=excluded.latest_venue_slot_ms,
                      cursor_lag_slots=excluded.cursor_lag_slots,
                      venue_clock_offset_ms=excluded.venue_clock_offset_ms,
                      venue_bracket_width_ms=excluded.venue_bracket_width_ms,
                      consecutive_errors=excluded.consecutive_errors,
                      degraded_reason=excluded.degraded_reason,
                      last_slot_mode=excluded.last_slot_mode,
                      live_slot_count=excluded.live_slot_count,
                      backfill_slot_count=excluded.backfill_slot_count,
                      last_live_slot_ms=excluded.last_live_slot_ms,
                      last_backfill_slot_ms=excluded.last_backfill_slot_ms,
                      last_live_completed_ms=excluded.last_live_completed_ms,
                      last_live_latency_ms=excluded.last_live_latency_ms,
                      catchup_mode=excluded.catchup_mode,
                      max_catchup_slots=excluded.max_catchup_slots""",
                (
                    record["runner_id"],
                    record["updated_ms"],
                    record["last_slot_ms"],
                    record["latest_venue_slot_ms"],
                    record["cursor_lag_slots"],
                    record["venue_clock_offset_ms"],
                    record["venue_bracket_width_ms"],
                    record["consecutive_errors"],
                    record["degraded_reason"],
                    record["last_slot_mode"],
                    record["live_slot_count"],
                    record["backfill_slot_count"],
                    record["last_live_slot_ms"],
                    record["last_backfill_slot_ms"],
                    record["last_live_completed_ms"],
                    record["last_live_latency_ms"],
                    record["catchup_mode"],
                    record["max_catchup_slots"],
                ),
            )
        return record

    def read_burnin_telemetry(self, runner_id: str = "pilot1_stage_a") -> dict[str, Any] | None:
        with self.read() as db:
            row = db.execute(
                f"""SELECT runner_id, updated_ms, last_slot_ms, latest_venue_slot_ms,
                           cursor_lag_slots, venue_clock_offset_ms, venue_bracket_width_ms,
                           consecutive_errors, degraded_reason, last_slot_mode,
                           live_slot_count, backfill_slot_count,
                           last_live_slot_ms, last_backfill_slot_ms,
                           last_live_completed_ms, last_live_latency_ms,
                           catchup_mode, max_catchup_slots
                    FROM {BURNIN_TELEMETRY_TABLE}
                    WHERE runner_id=?""",
                (runner_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "runner_id": row[0],
            "updated_ms": int(row[1]),
            "last_slot_ms": row[2],
            "latest_venue_slot_ms": row[3],
            "cursor_lag_slots": row[4],
            "venue_clock_offset_ms": row[5],
            "venue_bracket_width_ms": row[6],
            "consecutive_errors": int(row[7]),
            "degraded_reason": row[8],
            "last_slot_mode": row[9],
            "live_slot_count": int(row[10]),
            "backfill_slot_count": int(row[11]),
            "last_live_slot_ms": row[12],
            "last_backfill_slot_ms": row[13],
            "last_live_completed_ms": row[14],
            "last_live_latency_ms": row[15],
            "catchup_mode": row[16],
            "max_catchup_slots": row[17],
        }

    def record_live_slot_inflight(self, slot_ms: int, expiry_ms: int, now_ms: int) -> None:
        with self.write() as db:
            db.execute(
                f"""INSERT OR IGNORE INTO {BURNIN_LIVE_SLOTS_TABLE}
                    (slot_ms, expiry_ms, status, created_ms, updated_ms)
                    VALUES (?,?,'INFLIGHT',?,?)""",
                (int(slot_ms), int(expiry_ms), int(now_ms), int(now_ms)),
            )

    def mark_live_slot_reconciled(self, slot_ms: int, now_ms: int) -> None:
        with self.write() as db:
            db.execute(
                f"""UPDATE {BURNIN_LIVE_SLOTS_TABLE}
                    SET status='RECONCILED', updated_ms=?
                    WHERE slot_ms=?""",
                (int(now_ms), int(slot_ms)),
            )

    def list_inflight_live_slots(self) -> list[dict[str, int]]:
        with self.read() as db:
            rows = db.execute(
                f"""SELECT slot_ms, expiry_ms, created_ms, updated_ms
                    FROM {BURNIN_LIVE_SLOTS_TABLE}
                    WHERE status='INFLIGHT'
                    ORDER BY slot_ms ASC"""
            ).fetchall()
        return [
            {
                "slot_ms": int(r[0]),
                "expiry_ms": int(r[1]),
                "created_ms": int(r[2]),
                "updated_ms": int(r[3]),
            }
            for r in rows
        ]

    def stage_notification_outbox(
        self,
        *,
        dedupe_key: str,
        revision: int,
        slot_ms: int,
        expiry_ms: int,
        episode_id: str,
        symbol: str,
        direction: str,
        now_ms: int,
    ) -> bool:
        with self.write() as db:
            cur = db.execute(
                f"""INSERT OR IGNORE INTO {BURNIN_NOTIFICATION_OUTBOX_TABLE} (
                      dedupe_key, revision, slot_ms, expiry_ms, episode_id,
                      symbol, direction, status, created_ms, updated_ms, last_result
                    ) VALUES (?,?,?,?,?,?,?,'PENDING',?,?,NULL)""",
                (
                    dedupe_key,
                    int(revision),
                    int(slot_ms),
                    int(expiry_ms),
                    episode_id,
                    symbol,
                    direction,
                    int(now_ms),
                    int(now_ms),
                ),
            )
            return cur.rowcount > 0

    def update_notification_outbox_status(
        self,
        dedupe_key: str,
        revision: int,
        *,
        status: str,
        last_result: str,
        now_ms: int,
    ) -> None:
        if status not in OUTBOX_STATUSES:
            raise ValueError("INVALID_OUTBOX_STATUS")
        with self.write() as db:
            db.execute(
                f"""UPDATE {BURNIN_NOTIFICATION_OUTBOX_TABLE}
                    SET status=?, last_result=?, updated_ms=?
                    WHERE dedupe_key=? AND revision=?""",
                (status, last_result, int(now_ms), dedupe_key, int(revision)),
            )

    def list_notification_outbox(
        self, *, status: str | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        with self.read() as db:
            rows = db.execute(
                f"""SELECT dedupe_key, revision, slot_ms, expiry_ms, episode_id,
                           symbol, direction, status, created_ms, updated_ms, last_result
                    FROM {BURNIN_NOTIFICATION_OUTBOX_TABLE}
                    WHERE (? IS NULL OR status=?)
                    ORDER BY slot_ms ASC, dedupe_key ASC, revision ASC
                    LIMIT ?""",
                (status, status, limit),
            ).fetchall()
        return [
            {
                "dedupe_key": r[0],
                "revision": int(r[1]),
                "slot_ms": int(r[2]),
                "expiry_ms": int(r[3]),
                "episode_id": r[4],
                "symbol": r[5],
                "direction": r[6],
                "status": r[7],
                "created_ms": int(r[8]),
                "updated_ms": int(r[9]),
                "last_result": r[10],
            }
            for r in rows
        ]

    def count_pending_notification_outbox(self) -> int:
        with self.read() as db:
            row = db.execute(
                f"SELECT count(*) FROM {BURNIN_NOTIFICATION_OUTBOX_TABLE} WHERE status='PENDING'"
            ).fetchone()
        return int(row[0]) if row is not None else 0
