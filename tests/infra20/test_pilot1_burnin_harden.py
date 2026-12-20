"""Offline synthetic hardening tests for PILOT-1 Stage A burn-in feed & recovery.

ZERO live network or Binance calls. All tests use httpx.MockTransport and deterministic
fake clocks, samplers, and sleeps.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

import httpx
import pytest
from fastapi.testclient import TestClient
from quant_api.app import create_app
from quant_api.config import Config
from quant_api.execution_worker import ExecutionWorker
from quant_api.pilot1 import PilotRuntime
from quant_api.pilot1_feed import (
    HOLDOUT_END_MS,
    HOLDOUT_START_MS,
    BinancePilotFeed,
    BurnInRunner,
    HoldoutWarmupLocked,
    main,
)
from quant_api.push.notifier import Notification, PushNotifier
from quant_api.terminal_store import TerminalStore
from test_pilot1 import BTC, T, bar, frame

from quant_core.execution_kernel.filters import build_offline_exchange_info_fixtures
from quant_core.pilot1 import PRIMARY, STEP
from quant_core.shadow_v2 import (
    SHADOW_CYCLES_TABLE,
    SHADOW_OBSERVATIONS_TABLE,
    SHADOW_STATE_TABLE,
)
from quant_core.strategy_contracts import canonical_sha256
from quant_transport.clock import Sample
from quant_transport.routes import (
    FUNDING,
    INSTRUMENTS,
    INTERVALS,
    KLINES,
    MARK,
    TIME,
    SourceBlocked,
)

HOLDOUT_OVERLAP_SLOT_MS = 1797753600000  # 2026-12-20T08:00:00Z (250x4h reaches 2026-11-08T16:00:00Z)
POST_HOLDOUT_CLEAR_SLOT_MS = HOLDOUT_END_MS + 250 * INTERVALS["4h"]  # 2027-01-30T16:00:00Z


@dataclass
class FakeClock:
    wall_ms: int
    mono_ms: int = 1_000_000
    rtt_step_ms: int = 4

    def now(self) -> int:
        return self.wall_ms

    def sample(self) -> Sample:
        s = Sample(self.wall_ms, self.mono_ms)
        self.wall_ms += self.rtt_step_ms
        self.mono_ms += self.rtt_step_ms
        return s

    def advance(self, delta_ms: int) -> None:
        self.wall_ms += delta_ms
        self.mono_ms += delta_ms


class SyntheticVenue:
    """Offline Binance USD-M mock transport with programmable clock skew & fault injection."""

    def __init__(
        self,
        clock: FakeClock,
        *,
        clock_offset_ms: int = 0,
        signal_slots: set[int] | None = None,
    ):
        self.clock = clock
        self.clock_offset_ms = clock_offset_ms
        self.signal_slots = {T} if signal_slots is None else set(signal_slots)
        self.info = build_offline_exchange_info_fixtures()["standard_core3_proxy"]
        for row in self.info["symbols"]:
            row["status"] = "TRADING"
        self.calls: list[str] = []
        self.mark_offset_override_ms: int | None = None
        self.mark_time_override_ms: int | None = None
        self.fault_mode: str | None = None  # "disconnect", "503", "429", "bad_kline_window", "bad_kline_type"
        self.forming = True

    def venue_now_ms(self) -> int:
        return self.clock.wall_ms + self.clock_offset_ms

    def __call__(self, request: httpx.Request) -> httpx.Response:
        route, params = request.url.path, request.url.params
        assert request.url.scheme == "https" and request.url.host == "fapi.binance.com"
        assert request.method == "GET" and not request.content
        self.calls.append(route)

        if self.fault_mode == "disconnect":
            raise httpx.ConnectError("simulated disconnect", request=request)
        if self.fault_mode == "503":
            return httpx.Response(503, request=request)
        if self.fault_mode == "429":
            return httpx.Response(429, request=request)

        if route == TIME:
            return httpx.Response(200, json={"serverTime": self.venue_now_ms()})
        if route == INSTRUMENTS:
            return httpx.Response(200, json=self.info)
        if route == MARK:
            if self.mark_time_override_ms is not None:
                stamp = self.mark_time_override_ms
            else:
                extra = self.mark_offset_override_ms or 0
                stamp = self.venue_now_ms() + extra
            return httpx.Response(
                200,
                json={"symbol": params["symbol"], "markPrice": "110.00001", "time": stamp},
            )
        if route == FUNDING:
            return httpx.Response(200, json=[])

        assert route == KLINES
        if self.fault_mode == "bad_kline_type":
            return httpx.Response(200, json={"corrupted": True})
        interval = params["interval"]
        width = INTERVALS[interval]
        start, end = int(params["startTime"]), int(params["endTime"])
        cutoff = end + width

        base_signal_bars = {}
        if cutoff in self.signal_slots:
            base_signal_bars = {
                b.open_ms: b for b in frame(cutoff).bars.get(params["symbol"], {}).get(interval, ())
            }

        data = []
        for opened in range(start, end + width, width):
            if self.fault_mode == "bad_kline_window" and opened == end:
                data.append([opened, "100", "101", "99", "100", "10", opened + width + 50])
                continue
            b = base_signal_bars.get(opened) or bar(opened + width, width, 100, 109, 91, 100)
            data.append(
                [
                    opened,
                    *(str(v) for v in (b.open, b.high, b.low, b.close, b.volume)),
                    b.end_ms - 1,
                ]
            )
        if self.forming:
            data.append([end + width, "999", "999", "999", "999", "1", end + 2 * width - 1])
        return httpx.Response(200, json=data)


class CaptureAdapter:
    def __init__(self):
        self.sent: list[Notification] = []

    def send(self, notification: Notification) -> str | None:
        self.sent.append(notification)
        return f"ack-{len(self.sent)}"


def build_runner(
    tmp_path,
    venue: SyntheticVenue,
    clock: FakeClock,
    *,
    adapter: CaptureAdapter | None = None,
    max_catchup_slots: int = 12,
    poll_buffer_sec: int = 20,
    catchup_mode: str = "bounded_chunked",
    allow_holdout_warmup: bool = False,
    backoff_initial_sec: float = 1.0,
    backoff_max_sec: float = 4.0,
    poll_interval_sec: float = 1.0,
    command_poll_interval_sec: float = 1.0,
):
    cfg = Config(tmp_path, trade_mode="SIMULATION")
    feed = BinancePilotFeed(
        transport=httpx.MockTransport(venue),
        clock=clock.now,
        sampler=clock.sample,
        sleep=lambda _: None,
        allow_holdout_warmup=allow_holdout_warmup,
    )
    store = TerminalStore(cfg.terminal_db)
    cap = adapter if adapter is not None else CaptureAdapter()
    notifier = PushNotifier(store, cap, clock.now)
    worker = ExecutionWorker(
        cfg,
        pilot_strategy_id=PRIMARY,
        now=clock.now,
        notifier=notifier,
        filter_resolver=feed.resolve_filter,
    )
    runtime = PilotRuntime(cfg, worker, filter_resolver=feed.resolve_filter)
    runner = BurnInRunner(
        feed,
        runtime,
        notifier,
        max_catchup_slots=max_catchup_slots,
        poll_buffer_sec=poll_buffer_sec,
        catchup_mode=catchup_mode,
        backoff_initial_sec=backoff_initial_sec,
        backoff_max_sec=backoff_max_sec,
        poll_interval_sec=poll_interval_sec,
        command_poll_interval_sec=command_poll_interval_sec,
    )
    return runner, feed, worker, store, cap


# ----------------------------------------------------------------------
# 1. Venue Clock Synchronization via Frozen VenueTime (P0-J3B-01)
# ----------------------------------------------------------------------


@pytest.mark.parametrize("offset_ms", [760, -760, 2000])
def test_venue_clock_skew_passes_and_exposes_offset(tmp_path, offset_ms):
    clock = FakeClock(wall_ms=T + 25_000, mono_ms=500_000, rtt_step_ms=5)
    venue = SyntheticVenue(clock, clock_offset_ms=offset_ms, signal_slots={T})
    runner, feed, worker, _store, cap = build_runner(tmp_path, venue, clock, poll_buffer_sec=20)

    with feed.client:
        telemetry = runner.poll()

    assert TIME in venue.calls
    assert worker.pilot.last_ms == T
    assert telemetry["last_slot_ms"] == T
    assert telemetry["last_slot_mode"] == "LIVE"
    assert telemetry["live_slot_count"] == 1
    assert telemetry["backfill_slot_count"] == 0
    assert abs(telemetry["venue_clock_offset_ms"] - offset_ms) <= 20
    assert 0 <= telemetry["venue_bracket_width_ms"] <= 5000
    assert any(n.severity == "OPPORTUNITY" for n in cap.sent)

    client = TestClient(create_app(worker.config, now=clock.now))
    ops_body = client.get("/v1/ops").json()
    pb = ops_body["pilot_burnin"]
    assert pb["status"] == "HEALTHY"
    assert pb["last_slot_ms"] == T
    assert pb["cursor_lag_slots"] == 0
    assert abs(pb["venue_clock_offset_ms"] - offset_ms) <= 20


def test_out_of_bracket_future_stale_mark_unbounded_offset_and_mono_regression_fail_closed(
    tmp_path,
):
    # Future mark +30s beyond upper_ms MUST fail closed.
    clock1 = FakeClock(wall_ms=T + 25_000)
    venue1 = SyntheticVenue(clock1, clock_offset_ms=760)
    venue1.mark_offset_override_ms = 30_000
    runner1, feed1, worker1, _s1, _c1 = build_runner(tmp_path / "future", venue1, clock1)
    with feed1.client, pytest.raises(ValueError, match="INVALID_PILOT_MARK_TIME"):
        runner1.poll()
    assert worker1.pilot.last_ms is None

    # Stale mark before slot - STEP MUST fail closed.
    clock2 = FakeClock(wall_ms=T + 25_000)
    venue2 = SyntheticVenue(clock2, clock_offset_ms=0)
    venue2.mark_time_override_ms = T - STEP
    runner2, feed2, worker2, _s2, _c2 = build_runner(tmp_path / "stale", venue2, clock2)
    with feed2.client, pytest.raises(ValueError, match="INVALID_PILOT_MARK_TIME"):
        runner2.poll()
    assert worker2.pilot.last_ms is None

    # Unbounded venue clock offset (> 300s) MUST fail closed.
    clock3 = FakeClock(wall_ms=T + 25_000)
    venue3 = SyntheticVenue(clock3, clock_offset_ms=400_000)
    runner3, feed3, worker3, _s3, _c3 = build_runner(tmp_path / "unbounded", venue3, clock3)
    with feed3.client, pytest.raises(SourceBlocked, match="VENUE_CLOCK_OFFSET_UNBOUNDED"):
        runner3.poll()
    assert worker3.pilot.last_ms is None

    # Regressed monotonic clock MUST fail closed (and be fatal in run_loop).
    samples = iter([Sample(T + 25_000, 10_000), Sample(T + 25_010, 9_990)])
    clock4 = FakeClock(wall_ms=T + 25_000)
    venue4 = SyntheticVenue(clock4, clock_offset_ms=0)
    cfg4 = Config(tmp_path / "mono", trade_mode="SIMULATION")
    feed4 = BinancePilotFeed(
        transport=httpx.MockTransport(venue4),
        clock=clock4.now,
        sampler=lambda: next(samples),
        sleep=lambda _: None,
    )
    store4 = TerminalStore(cfg4.terminal_db)
    notifier4 = PushNotifier(store4, CaptureAdapter(), clock4.now)
    worker4 = ExecutionWorker(
        cfg4,
        pilot_strategy_id=PRIMARY,
        now=clock4.now,
        notifier=notifier4,
        filter_resolver=feed4.resolve_filter,
    )
    runner4 = BurnInRunner(
        feed4,
        PilotRuntime(cfg4, worker4, filter_resolver=feed4.resolve_filter),
        notifier4,
    )
    with feed4.client, pytest.raises(SourceBlocked, match="MONOTONIC_CLOCK_REGRESSED"):
        runner4.run_loop(sleep=lambda _: None, max_iterations=3)
    assert worker4.pilot.last_ms is None

    # Unclosed future slot strictly fails closed (candle finality preserved).
    clock5 = FakeClock(wall_ms=T + 25_000)
    venue5 = SyntheticVenue(clock5, clock_offset_ms=0)
    feed5 = BinancePilotFeed(
        transport=httpx.MockTransport(venue5),
        clock=clock5.now,
        sampler=clock5.sample,
        sleep=lambda _: None,
    )
    with feed5.client, pytest.raises(ValueError, match="INVALID_PILOT_SLOT"):
        feed5.build_slot(T + STEP, latest=True)


# ----------------------------------------------------------------------
# 2. Transient Outage Backoff, Deduplicated Alerts & Command Responsiveness
# ----------------------------------------------------------------------


@pytest.mark.parametrize("fault_mode,cmd_type", [("disconnect", "TRIGGER_RECONCILE"), ("503", "ARM_KILL_SWITCH"), ("429", "TRIGGER_RECONCILE")])
def test_transient_outage_backoff_command_responsiveness_and_recovery(
    tmp_path, fault_mode, cmd_type
):
    clock = FakeClock(wall_ms=T + 25_000, rtt_step_ms=2)
    venue = SyntheticVenue(clock, clock_offset_ms=760, signal_slots={T})
    venue.fault_mode = fault_mode
    runner, feed, worker, store, cap = build_runner(
        tmp_path,
        venue,
        clock,
        backoff_initial_sec=1.0,
        backoff_max_sec=3.0,
        poll_interval_sec=1.0,
        command_poll_interval_sec=1.0,
    )

    sleeps: list[float] = []
    cmd_enqueued = False
    disarm_enqueued = False
    command_processed_during_outage = False
    sleep_calls = 0

    def fake_sleep(sec: float) -> None:
        nonlocal sleep_calls, cmd_enqueued, disarm_enqueued, command_processed_during_outage
        sleep_calls += 1
        sleeps.append(sec)
        clock.advance(int(sec * 1000))
        # Enqueue Owner command during the outage backoff window (after first failure).
        if sleep_calls == 1 and not cmd_enqueued:
            cmd_enqueued = True
            payload = {"command_type": cmd_type, "confirm": True, "idempotency_key": f"key-{cmd_type}"}
            store.enqueue_command(
                idempotency_key=f"key-{cmd_type}",
                command_type=cmd_type,
                schema_version="1",
                payload_sha256=canonical_sha256(payload),
                payload=payload,
                submitted_by="owner",
                submitted_ms=clock.now(),
            )
        # Check command was executed while feed is STILL broken!
        if sleep_calls == 3:
            rec = store.list_commands(limit=10)
            if any(c["idempotency_key"] == f"key-{cmd_type}" and c["status"] == "PROCESSED" for c in rec):
                command_processed_during_outage = True
            if cmd_type == "ARM_KILL_SWITCH" and not disarm_enqueued:
                disarm_enqueued = True
                disarm_payload = {
                    "command_type": "DISARM_KILL_SWITCH",
                    "confirm": True,
                    "idempotency_key": "key-disarm",
                }
                store.enqueue_command(
                    idempotency_key="key-disarm",
                    command_type="DISARM_KILL_SWITCH",
                    schema_version="1",
                    payload_sha256=canonical_sha256(disarm_payload),
                    payload=disarm_payload,
                    submitted_by="owner",
                    submitted_ms=clock.now(),
                )
        # Recover venue feed after 3 failing backoff intervals (1s + 2s + 3s = 6 sleep slices).
        if sleep_calls >= 6:
            venue.fault_mode = None

    with feed.client:
        iterations = runner.run_loop(sleep=fake_sleep, max_iterations=4)

    assert iterations == 4
    # Bounded exponential backoff sliced into 1s command-polling intervals: 1s, then 2s (1+1), then 3s (1+1+1)
    assert sleeps == [1.0, 1.0, 1.0, 1.0, 1.0, 1.0]
    assert command_processed_during_outage is True

    # Deduplicated CRITICAL feed alert: only 1 CRITICAL feed push across all 3 consecutive failures!
    feed_criticals = [n for n in cap.sent if n.severity == "CRITICAL" and n.code == "PILOT_FEED_FAILED"]
    assert len(feed_criticals) == 1

    # Recovered cleanly on iteration 4!
    assert worker.pilot.last_ms == T
    assert runner.consecutive_errors == 0
    assert runner.degraded_reason is None
    telemetry = store.read_burnin_telemetry()
    assert telemetry["consecutive_errors"] == 0
    assert telemetry["degraded_reason"] is None
    assert telemetry["last_slot_ms"] == T
    assert telemetry["last_slot_mode"] == "LIVE"


def test_fatal_schema_corruption_propagates_immediately_in_loop(tmp_path):
    clock = FakeClock(wall_ms=T + 25_000)
    venue = SyntheticVenue(clock)
    venue.fault_mode = "bad_kline_window"
    runner, feed, worker, _store, _cap = build_runner(tmp_path, venue, clock)
    sleeps = []
    with feed.client, pytest.raises(ValueError, match="INVALID_KLINE_WINDOW"):
        runner.run_loop(sleep=sleeps.append, max_iterations=5)
    assert sleeps == []
    assert worker.pilot.last_ms is None


# ----------------------------------------------------------------------
# 3. > 12-Slot Cursor Lag Recovery, Restart Continuity & Ops Telemetry
# ----------------------------------------------------------------------


def test_18_slot_outage_bounded_chunked_recovery_across_restart_and_ops_telemetry(tmp_path):
    clock = FakeClock(wall_ms=T + 25_000, rtt_step_ms=2)
    final_slot = T + 18 * STEP
    # Make EVERY slot in the 18-slot outage carry a breakout signal so we prove
    # backfilled slots suppress stale OPPORTUNITY pushes while the final LIVE slot emits them!
    all_slots = {T + i * STEP for i in range(19)}
    venue = SyntheticVenue(clock, clock_offset_ms=500, signal_slots=all_slots)
    cap = CaptureAdapter()

    # Initial healthy live poll at slot T, followed by an 18-slot outage (90 minutes).
    runner1, feed1, worker1, _store1, _ = build_runner(
        tmp_path, venue, clock, adapter=cap, max_catchup_slots=12, catchup_mode="bounded_chunked"
    )
    with feed1.client:
        runner1.poll()
        assert worker1.pilot.last_ms == T
        initial_opps = [n for n in cap.sent if n.severity == "OPPORTUNITY"]
        assert len(initial_opps) >= 1

        # Simulate an 18-slot outage (90 minutes).
        clock.advance(18 * STEP)
        cap.sent.clear()
        venue.calls.clear()

        # Batch 1: drains 12 BACKFILL slots (T+1 .. T+12) without wedging!
        summary1 = runner1.poll()
    assert worker1.pilot.last_ms == T + 12 * STEP
    assert summary1["cursor_lag_slots"] == 6
    assert summary1["last_slot_mode"] == "BACKFILL"
    assert summary1["backfill_slot_count"] == 12
    assert summary1["live_slot_count"] == 1
    # Persistent-lag CRITICAL alert emitted, ZERO stale OPPORTUNITY pushes, ZERO live MARK calls!
    assert any(n.severity == "CRITICAL" and n.code == "PILOT_FEED_GAP" for n in cap.sent)
    assert [n for n in cap.sent if n.severity == "OPPORTUNITY"] == []
    assert venue.calls.count(MARK) == 0

    client = TestClient(create_app(worker1.config, now=clock.now))
    ops1 = client.get("/v1/ops").json()["pilot_burnin"]
    assert ops1["status"] == "DEGRADED"
    assert ops1["degraded_reason"] == "PILOT_CATCHUP_BACKFILL"
    assert ops1["last_slot_ms"] == T + 12 * STEP
    assert ops1["latest_venue_slot_ms"] == final_slot
    assert ops1["cursor_lag_slots"] == 6
    assert ops1["last_slot_mode"] == "BACKFILL"
    assert ops1["backfill_slot_count"] == 12
    assert ops1["live_slot_count"] == 1
    assert ops1["last_backfill_slot_ms"] == T + 12 * STEP
    assert ops1["last_live_slot_ms"] == T

    # Simulate FULL PROCESS RESTART mid-recovery!
    cap.sent.clear()
    venue.calls.clear()
    runner2, feed2, worker2, _store2, _ = build_runner(
        tmp_path, venue, clock, adapter=cap, max_catchup_slots=12, catchup_mode="bounded_chunked"
    )
    with feed2.client:
        summary2 = runner2.poll()

    assert worker2.pilot.last_ms == final_slot
    assert summary2["cursor_lag_slots"] == 0
    assert summary2["last_slot_mode"] == "LIVE"
    assert summary2["backfill_slot_count"] == 17  # 12 + 5 across restart
    assert summary2["live_slot_count"] == 2  # initial T + final T+18
    # Live MARK called ONLY for the final LIVE slot (3 symbols), NEVER for the 5 backfilled slots!
    assert venue.calls.count(MARK) == 3

    ops2 = client.get("/v1/ops").json()["pilot_burnin"]
    assert ops2["status"] == "HEALTHY"
    assert ops2["degraded_reason"] is None
    assert ops2["consecutive_errors"] == 0
    assert ops2["last_slot_ms"] == final_slot
    assert ops2["latest_venue_slot_ms"] == final_slot
    assert ops2["cursor_lag_slots"] == 0
    assert ops2["last_slot_mode"] == "LIVE"
    assert ops2["backfill_slot_count"] == 17
    assert ops2["live_slot_count"] == 2
    assert ops2["last_backfill_slot_ms"] == T + 17 * STEP
    assert ops2["last_live_slot_ms"] == final_slot
    assert ops2["last_live_latency_ms"] is not None and ops2["last_live_latency_ms"] >= 0


# ----------------------------------------------------------------------
# 4. S3 Holdout Warmup Boundary Isolation Guard
# ----------------------------------------------------------------------


def test_holdout_warmup_boundary_locked_by_default_and_explicit_unlock(tmp_path):
    # 2026-12-20T08:00:00Z -> 250 x 4h warmup reaches 2026-11-08T16:00:00Z inside sealed Holdout.
    assert HOLDOUT_START_MS == 1777593600000
    assert HOLDOUT_END_MS == 1797724800000

    clock = FakeClock(wall_ms=HOLDOUT_OVERLAP_SLOT_MS + 25_000, rtt_step_ms=2)
    venue = SyntheticVenue(clock, clock_offset_ms=0, signal_slots=set())

    # Default (locked): MUST fail closed with PILOT_HOLDOUT_WARMUP_LOCKED and 0 KLINES calls!
    runner_locked, feed_locked, worker_locked, _s, _c = build_runner(
        tmp_path / "locked", venue, clock, allow_holdout_warmup=False
    )
    with feed_locked.client, pytest.raises(HoldoutWarmupLocked, match="PILOT_HOLDOUT_WARMUP_LOCKED"):
        runner_locked.poll()
    assert venue.calls.count(KLINES) == 0
    assert worker_locked.pilot.last_ms is None

    # CLI default (locked): also fails closed with 0 KLINES calls!
    venue.calls.clear()
    with pytest.raises(HoldoutWarmupLocked, match="PILOT_HOLDOUT_WARMUP_LOCKED"):
        main(
            [
                "--state-root",
                str(tmp_path / "cli_locked"),
                "--trade-mode",
                "SIMULATION",
                "--once",
            ],
            transport=httpx.MockTransport(venue),
            clock=clock.now,
            sampler=clock.sample,
            sleep=lambda _: None,
        )
    assert venue.calls.count(KLINES) == 0

    # Explicit opt-in CLI flag (--allow-holdout-warmup): succeeds cleanly!
    venue.calls.clear()
    main(
        [
            "--state-root",
            str(tmp_path / "cli_unlocked"),
            "--trade-mode",
            "SIMULATION",
            "--once",
            "--allow-holdout-warmup",
        ],
        transport=httpx.MockTransport(venue),
        clock=clock.now,
        sampler=clock.sample,
        sleep=lambda _: None,
    )
    assert venue.calls.count(KLINES) > 0

    # Strictly post-Holdout (after full 250x4h warmup clears HOLDOUT_END_MS): passes while locked!
    clock_clear = FakeClock(wall_ms=POST_HOLDOUT_CLEAR_SLOT_MS + 25_000, rtt_step_ms=2)
    venue_clear = SyntheticVenue(clock_clear, clock_offset_ms=0, signal_slots=set())
    runner_clear, feed_clear, worker_clear, _sc, _cc = build_runner(
        tmp_path / "post_holdout_clear", venue_clear, clock_clear, allow_holdout_warmup=False
    )
    with feed_clear.client:
        runner_clear.poll()
    assert worker_clear.pilot.last_ms == POST_HOLDOUT_CLEAR_SLOT_MS
    assert venue_clear.calls.count(KLINES) > 0


# ----------------------------------------------------------------------
# 5. Crash After Paper Commit Before Notification Delivery
# ----------------------------------------------------------------------


def _db_counts(cfg: Config) -> dict[str, int]:
    counts: dict[str, int] = {}
    with sqlite3.connect(cfg.domain("prospective_scorecard")) as db:
        for table in (SHADOW_OBSERVATIONS_TABLE, SHADOW_STATE_TABLE, SHADOW_CYCLES_TABLE):
            counts[table] = int(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
    with sqlite3.connect(cfg.execution_db) as db:
        for table in ("intent_events", "order_events", "fill_events"):
            counts[table] = int(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
    return counts


def test_crash_after_paper_commit_before_notification_unexpired_recovery(tmp_path):
    clock = FakeClock(wall_ms=T + 25_000, rtt_step_ms=2)
    venue = SyntheticVenue(clock, clock_offset_ms=0, signal_slots={T})
    cap1 = CaptureAdapter()
    runner1, feed1, worker1, store1, _ = build_runner(tmp_path, venue, clock, adapter=cap1)

    # Inject a hard crash IMMEDIATELY after runtime.run_cycle commits Shadow + Paper,
    # BEFORE BurnInRunner can stage the outbox or call notifier.notify!
    real_run_cycle = runner1.runtime.run_cycle

    def crashing_run_cycle(*args, **kwargs):
        real_run_cycle(*args, **kwargs)
        raise RuntimeError("SIMULATED_CRASH_AFTER_PAPER_COMMIT")

    runner1.runtime.run_cycle = crashing_run_cycle
    with feed1.client, pytest.raises(RuntimeError, match="SIMULATED_CRASH_AFTER_PAPER_COMMIT"):
        runner1.poll()

    # Paper & Shadow committed, ZERO OPPORTUNITY notifications sent yet!
    assert worker1.pilot.last_ms == T
    assert [n for n in cap1.sent if n.severity == "OPPORTUNITY"] == []
    counts_after_crash = _db_counts(worker1.config)
    assert counts_after_crash[SHADOW_OBSERVATIONS_TABLE] > 0
    assert counts_after_crash["order_events"] > 0
    assert len(store1.list_inflight_live_slots()) == 1

    # Simulate restart within the live slot window (unexpired: T + 60s < T + STEP).
    clock.advance(35_000)
    cap2 = CaptureAdapter()
    runner2, feed2, worker2, store2, _ = build_runner(tmp_path, venue, clock, adapter=cap2)
    with feed2.client:
        runner2.poll()

        # 1. ZERO duplicate Shadow or Paper rows!
        counts_after_recovery = _db_counts(worker2.config)
        assert counts_after_recovery == counts_after_crash
        assert worker2.pilot.last_ms == T

        # 2. Pending live OPPORTUNITY notifications delivered idempotently!
        recovered_opps = [n for n in cap2.sent if n.severity == "OPPORTUNITY"]
        assert len(recovered_opps) >= 1
        assert {n.symbol for n in recovered_opps} >= {BTC}
        outbox = store2.list_notification_outbox()
        assert len(outbox) == len(recovered_opps)
        assert all(
            row["status"] == "DELIVERED" and row["last_result"] == "PROVIDER_ACK" for row in outbox
        )
        assert store2.list_inflight_live_slots() == []

        # 3. Polling again produces ZERO duplicate pushes!
        cap2.sent.clear()
        runner2.poll()
    assert [n for n in cap2.sent if n.severity == "OPPORTUNITY"] == []
    assert _db_counts(worker2.config) == counts_after_crash


def test_crash_after_paper_commit_before_notification_expired_suppression(tmp_path):
    clock = FakeClock(wall_ms=T + 25_000, rtt_step_ms=2)
    venue = SyntheticVenue(clock, clock_offset_ms=0, signal_slots={T})
    cap1 = CaptureAdapter()
    runner1, feed1, worker1, _store1, _ = build_runner(tmp_path, venue, clock, adapter=cap1)

    real_run_cycle = runner1.runtime.run_cycle

    def crashing_run_cycle(*args, **kwargs):
        real_run_cycle(*args, **kwargs)
        raise RuntimeError("SIMULATED_CRASH_AFTER_PAPER_COMMIT")

    runner1.runtime.run_cycle = crashing_run_cycle
    with feed1.client, pytest.raises(RuntimeError, match="SIMULATED_CRASH_AFTER_PAPER_COMMIT"):
        runner1.poll()

    counts_after_crash = _db_counts(worker1.config)
    assert [n for n in cap1.sent if n.severity == "OPPORTUNITY"] == []

    # Advance past slot expiry (+2 * STEP) BEFORE restart!
    clock.advance(2 * STEP)
    cap2 = CaptureAdapter()
    runner2, feed2, worker2, store2, _ = build_runner(tmp_path, venue, clock, adapter=cap2)

    # Reconcile pending notifications on restart -> MUST NOT emit stale pushes; MUST mark EXPIRED!
    with feed2.client:
        reconciled = runner2.reconcile_pending_notifications()
    assert len(reconciled) >= 1
    assert all(item["status"] == "EXPIRED" and item["result"] == "EXPIRED" for item in reconciled)
    assert [n for n in cap2.sent if n.severity == "OPPORTUNITY"] == []
    assert store2.list_inflight_live_slots() == []
    assert _db_counts(worker2.config) == counts_after_crash

    # Confirm terminal_app.sqlite notifications table recorded EXPIRED truthfully (no PROVIDER_ACK).
    outbox = store2.list_notification_outbox()
    assert all(row["status"] == "EXPIRED" for row in outbox)
    for row in outbox:
        assert store2.receipts(row["dedupe_key"], row["revision"]) == ()


def test_crash_after_notifier_send_before_outbox_update_is_deduplicated(tmp_path):
    """If crash occurs after PushNotifier already recorded delivery, restart never sends twice."""
    clock = FakeClock(wall_ms=T + 25_000, rtt_step_ms=2)
    venue = SyntheticVenue(clock, clock_offset_ms=0, signal_slots={T})
    cap = CaptureAdapter()
    runner1, feed1, _worker1, store1, _ = build_runner(tmp_path, venue, clock, adapter=cap)

    real_update = store1.update_notification_outbox_status

    def crash_on_outbox_update(*args, **kwargs):
        raise RuntimeError("SIMULATED_CRASH_AFTER_NOTIFY_SEND")

    store1.update_notification_outbox_status = crash_on_outbox_update
    with feed1.client, pytest.raises(RuntimeError, match="SIMULATED_CRASH_AFTER_NOTIFY_SEND"):
        runner1.poll()
    store1.update_notification_outbox_status = real_update

    sent_before_restart = [n for n in cap.sent if n.severity == "OPPORTUNITY"]
    assert len(sent_before_restart) == 1
    assert store1.count_pending_notification_outbox() >= 1

    # Restart and reconcile: already-delivered observation is DEDUPLICATED, remaining delivered once.
    clock.advance(10_000)
    cap2 = CaptureAdapter()
    runner2, feed2, worker2, store2, _ = build_runner(tmp_path, venue, clock, adapter=cap2)
    with feed2.client:
        runner2.poll()

    assert worker2.pilot.last_ms == T
    assert store2.count_pending_notification_outbox() == 0
    deduped_keys = {n.dedupe_key for n in sent_before_restart}
    # None of the already-sent notifications were resent!
    assert not ({n.dedupe_key for n in cap2.sent if n.severity == "OPPORTUNITY"} & deduped_keys)
    outbox_by_key = {row["dedupe_key"]: row for row in store2.list_notification_outbox()}
    for key in deduped_keys:
        assert outbox_by_key[key]["status"] == "DEDUPLICATED"
        assert outbox_by_key[key]["last_result"] == "DEDUPLICATED"

