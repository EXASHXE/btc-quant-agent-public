"""Bounded SSE invalidation journal with execution_changed pin and cursor gap recovery."""

import asyncio
import json
import secrets
import threading
from collections import deque

from fastapi import Request

from quant_core.shadow_v2 import SHADOW_OBSERVATIONS_TABLE

from ..auth import AuthError, authenticate
from ..execution_store import ExecutionReader
from ..readers import READ_ERRORS, source
from ..readers.risk import snapshot_with_digest
from ..schemas import envelope
from ..stores._sqlite import read_batch


def frame(event, data, cursor=None):
    prefix = f"id: {cursor}\n" if cursor is not None else ""
    return (
        prefix
        + f"event: {event}\ndata: "
        + json.dumps(data, separators=(",", ":"), allow_nan=False)
        + "\n\n"
    )


def _pin(config, store, sql):
    try:
        with source(config, store) as db:
            row = db.execute(sql).fetchone()
            return tuple(row) if row else ()
    except READ_ERRORS:
        return None


class EventBuffer:
    def __init__(self, capacity=128):
        if not 1 <= capacity <= 4096:
            raise ValueError("INVALID_EVENT_CAPACITY")
        self._lock = threading.Lock()
        self._sampling = {private: threading.Lock() for private in (False, True)}
        self._epoch = secrets.token_hex(12)
        self._channels = {
            private: {"sequence": 0, "events": deque(maxlen=capacity), "pins": None}
            for private in (False, True)
        }

    def _cursor(self, private, seq):
        return f"{self._epoch}:{int(private)}:{seq}"

    @read_batch()
    def _sample(self, config, now_ms, private):
        exec_pin = ExecutionReader(config.execution_db).pin()
        pins = {
            "market_changed": (
                _pin(
                    config,
                    "market_evidence",
                    "SELECT visible_ms,sha256 FROM publications ORDER BY visible_ms DESC,scan DESC LIMIT 1",
                ),
            ),
            "opportunities_changed": (
                _pin(config, "decision", "SELECT seq,sha FROM events ORDER BY seq DESC LIMIT 1"),
                _pin(config, "workspace_state", "SELECT max(updated_utc),count(*) FROM watchlist"),
                _pin(config, "radar_ops", "SELECT count(*),max(created_utc) FROM candidate_events"),
                _pin(
                    config,
                    "prospective_scorecard",
                    f"""SELECT count(*),max(cycle_ms),max(revision),
                        sum(CASE WHEN outcome_status<>'PENDING' THEN 1 ELSE 0 END),
                        max(completed_ms)
                        FROM {SHADOW_OBSERVATIONS_TABLE}""",
                ),
                _pin(
                    config,
                    "prospective_scorecard",
                    "SELECT count(*),max(created_utc) FROM prospective_signals_and_outcomes",
                ),
            ),
            "ops_changed": (
                _pin(
                    config,
                    "radar_ops",
                    "SELECT tick,state,cycles FROM ticks ORDER BY tick DESC LIMIT 1",
                ),
                _pin(
                    config,
                    "guardian_ticks",
                    "SELECT tick,state,cycles FROM ticks ORDER BY tick DESC LIMIT 1",
                ),
            ),
            "incidents_changed": (
                _pin(
                    config,
                    "workspace_state",
                    "SELECT count(*),max(last_seen_ms) FROM guardian_incidents",
                ),
                _pin(
                    config,
                    "workspace_state",
                    "SELECT count(*),max(seq) FROM guardian_incident_notifications",
                ),
            ),
            "execution_changed": exec_pin,
        }
        if private:
            state, stamp, digest_sha, _, _, _ = snapshot_with_digest(config, now_ms)
            pins["risk_changed"] = (state, stamp, digest_sha, exec_pin)
        return pins

    def _publish(self, pins, now_ms, private):
        channel = self._channels[private]
        old = channel["pins"]
        channel["pins"] = pins
        if old is not None:
            for event, pin in pins.items():
                if old.get(event) != pin:
                    channel["sequence"] += 1
                    channel["events"].append(
                        (
                            channel["sequence"],
                            event,
                            {
                                "schema_version": "INFRA20_V1",
                                "snapshot": "REST",
                                "observed_ms": now_ms,
                            },
                        )
                    )

    def poll(self, config, now_ms, private, cursor):
        # Serialize producers per lane so a slow older sample cannot roll back newer pins.
        with self._sampling[private]:
            pins = self._sample(config, now_ms, private)
            with self._lock:
                self._publish(pins, now_ms, private)
                return self._replay(private, cursor)

    def _replay(self, private, cursor):
        channel = self._channels[private]
        head = channel["sequence"]
        current = self._cursor(private, head)
        if cursor is None:
            return current, [
                frame("snapshot_required", {"reason": "INITIAL_SNAPSHOT"}, current)
            ]
        try:
            epoch, lane, seq_text = cursor.split(":")
            seq = int(seq_text)
            if epoch != self._epoch or lane != str(int(private)) or seq < 0 or seq > head:
                raise ValueError
            events = channel["events"]
            if events and seq < events[0][0] - 1:
                raise ValueError
        except (ValueError, TypeError):
            return current, [frame("snapshot_required", {"reason": "CURSOR_GAP"}, current)]
        return current, [
            frame(event, data, self._cursor(private, n))
            for n, event, data in channel["events"]
            if n > seq
        ]


async def events(request: Request, scopes, cursor):
    state = request.app.state
    private = "private_read" in scopes
    while not await request.is_disconnected():
        try:
            await asyncio.to_thread(authenticate, request)
        except AuthError as exc:
            yield frame(
                "auth_required", envelope(["terminal_app"], status=exc.freshness, reason=exc.reason)
            )
            return
        cursor, frames = await asyncio.to_thread(
            state.events.poll, state.config, state.now(), private, cursor
        )
        for message in frames:
            yield message
        if not frames:
            yield ": heartbeat\n\n"
        await asyncio.sleep(state.config.poll_seconds)
