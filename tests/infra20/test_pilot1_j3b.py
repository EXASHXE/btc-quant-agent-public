"""J3-B coverage using generated venue responses and a synthetic clock."""

import json
from decimal import Decimal as D

import httpx
import pytest
from fastapi.testclient import TestClient
from quant_api.app import create_app
from quant_api.config import Config
from quant_api.execution_worker import ExecutionWorker
from quant_api.pilot1 import PilotRuntime
from quant_api.pilot1_feed import BinancePilotFeed, BurnInRunner, FeedGap, StaleFilters, main
from quant_api.push.notifier import OfflineNoopPushAdapter, PushNotifier
from quant_api.terminal_store import TerminalStore
from test_pilot1 import BTC, MARKS, T, bar, frame

from quant_core.execution_kernel import IntentKind
from quant_core.execution_kernel.filters import build_offline_exchange_info_fixtures
from quant_core.pilot1 import (
    CHALLENGER,
    PRIMARY,
    STEP,
    SYMBOLS,
    ExchangeInfoFilterResolver,
    wilder_series,
)
from quant_transport.routes import FUNDING, INSTRUMENTS, INTERVALS, KLINES, MARK, TIME


class Venue:
    def __init__(self):
        self.info = build_offline_exchange_info_fixtures()["standard_core3_proxy"]
        for row in self.info["symbols"]:
            row["status"] = "TRADING"
        self.calls = []
        self.gap = False
        self.fail = False
        self.reverse = False
        self.forming = True
        self.mark_time = T
        self.server_time = None

    def __call__(self, request):
        route, params = request.url.path, request.url.params
        assert request.url.scheme == "https" and request.url.host == "fapi.binance.com"
        assert request.method == "GET" and not request.content
        assert "authorization" not in request.headers and "x-mbx-apikey" not in request.headers
        assert "signature" not in params
        self.calls.append(route)
        if self.fail and route == KLINES:
            return httpx.Response(503)
        if route == TIME:
            server_ms = (self.mark_time + 100) if self.server_time is None else self.server_time
            data = {"serverTime": server_ms}
        elif route == INSTRUMENTS:
            data = self.info
        elif route == MARK:
            data = {"symbol": params["symbol"], "markPrice": "110.00001", "time": self.mark_time}
        elif route == FUNDING:
            data = (
                [
                    {
                        "symbol": params["symbol"],
                        "fundingTime": T,
                        "fundingRate": "0.00001",
                        "markPrice": "110",
                    }
                ]
                if int(params["startTime"]) <= T <= int(params["endTime"])
                else []
            )
        else:
            assert route == KLINES
            interval = params["interval"]
            width = INTERVALS[interval]
            start, end = int(params["startTime"]), int(params["endTime"])
            slots = frame().bars.get(params["symbol"], {}).get(interval, ())
            known = {b.open_ms: b for b in slots}
            data = []
            for opened in range(start, end + width, width):
                if self.gap and interval == "5m" and opened == end:
                    continue
                if interval == "5m" and opened >= T:
                    known[opened] = bar(opened + width, width, 110, 111, 109, 110)
                b = known.get(opened) or bar(opened + width, width, 100, 109, 91, 100)
                data.append(
                    [
                        opened,
                        *(str(v) for v in (b.open, b.high, b.low, b.close, b.volume)),
                        b.end_ms - 1,
                    ]
                )
            if self.reverse:
                data.reverse()
            if self.forming:
                data.append([end + width, "999", "999", "999", "999", "1", end + 2 * width - 1])
        return httpx.Response(200, json=data)


def test_verified_filters_and_expiry():
    venue = Venue()
    resolver = ExchangeInfoFilterResolver(ttl_ms=STEP)
    assert resolver(BTC, T) is None
    venue.info["symbols"][1]["status"] = "BREAK"
    venue.info["symbols"].pop()
    resolver.refresh(venue.info, T)
    spec = resolver(BTC, T)
    assert spec.tick_size == D(".10") and spec.lot_step == D(".001")
    assert resolver(BTC, T + STEP - 1) == spec
    assert resolver(BTC, T + STEP) is resolver(BTC, T - 1) is None
    assert all(resolver(symbol, T) is None for symbol in SYMBOLS[1:])


def test_completed_frame_and_wilder_convergence():
    venue = Venue()
    feed = BinancePilotFeed(transport=httpx.MockTransport(venue), clock=lambda: T)
    with feed.client:
        f, marks, funding = feed.build_slot(T, latest=True)
    bars = f.bars[BTC]
    assert {key: len(seq) for key, seq in bars.items()} == {"5m": 12, "1h": 90, "4h": 250}
    assert all(seq[-1].end_ms == T and seq[-1].close != 999 for seq in bars.values())
    assert marks[BTC] == D("110.00001")
    assert (T, BTC, D(".00001"), D("110")) in funding
    history = (
        tuple(
            bar(T - i * 4 * INTERVALS["1h"], INTERVALS["4h"], 104, 115 + i % 7, 90, 105)
            for i in range(400, 250, -1)
        )
        + bars["4h"]
    )
    expected = wilder_series(history)[-1]
    actual = wilder_series(bars["4h"])[-1]
    assert abs(actual - expected) / expected < D("1e-8")


def runner_parts(tmp_path, venue, clock, adapter=None, *, catchup_mode="bounded_chunked"):
    cfg = Config(tmp_path, trade_mode="SIMULATION")
    feed = BinancePilotFeed(transport=httpx.MockTransport(venue), clock=clock, sleep=lambda _: None)
    store = TerminalStore(cfg.terminal_db)
    notifier = PushNotifier(store, adapter or OfflineNoopPushAdapter(), clock)
    worker = ExecutionWorker(
        cfg,
        pilot_strategy_id=PRIMARY,
        now=clock,
        notifier=notifier,
        filter_resolver=feed.resolve_filter,
    )
    runner = BurnInRunner(
        feed,
        PilotRuntime(cfg, worker, filter_resolver=feed.resolve_filter),
        notifier,
        max_catchup_slots=3,
        poll_buffer_sec=0,
        catchup_mode=catchup_mode,
    )
    return runner, feed, worker


def test_restart_catchup_isolation_projections_and_gap(tmp_path):
    venue, now = Venue(), [T]
    runner, feed, worker = runner_parts(tmp_path, venue, lambda: now[0])
    with feed.client:
        runner.poll()
    client = TestClient(create_app(worker.config, now=lambda: now[0]))
    for path, key in [("opportunities", "opportunities"), ("ops", "strategy_manifests")]:
        projection = client.get("/v1/" + path).json()[key]
        lanes = {
            (row["strategy_id"], row["observation_mode"], row["paper"])
            for row in projection
            if row["strategy_id"] in (PRIMARY, CHALLENGER)
        }
        assert lanes == {
            (PRIMARY, "SIMULATION", True),
            (PRIMARY, "SHADOW_OBSERVATION", True),
            (CHALLENGER, "SHADOW_OBSERVATION", False),
        }
    assert D(worker.pilot.latest[BTC]["filter_meta"]["tick_size"]) == D("0.1")
    now[0] += 3 * STEP
    venue.mark_time = now[0]

    class Capture:
        def send(self, notification):
            alerts.append(notification)
            return "provider-id"

    alerts = []
    runner, feed, worker = runner_parts(
        tmp_path, venue, lambda: now[0], Capture(), catchup_mode="strict"
    )
    with feed.client:
        runner.poll()
        assert worker.pilot.last_ms == now[0]
        assert worker.engine.positions[BTC] > 0
        now[0] += 4 * STEP
        venue.mark_time = now[0]
        with pytest.raises(FeedGap, match="PILOT_CATCHUP_LIMIT"):
            runner.poll()
    assert alerts[-1].code == "PILOT_FEED_GAP"


@pytest.mark.parametrize(
    "fault,code,exception",
    [
        ("gap", "PILOT_FEED_GAP", FeedGap),
        ("inactive", "PILOT_FILTER_STALE", StaleFilters),
        ("fail", "PILOT_FEED_FAILED", httpx.HTTPStatusError),
        ("reverse", "PILOT_FEED_GAP", FeedGap),
    ],
)
def test_failed_feed_does_not_advance(tmp_path, fault, code, exception):
    venue, alerts = Venue(), []
    if fault == "inactive":
        venue.info["symbols"][0]["status"] = "BREAK"
    else:
        setattr(venue, fault, True)

    class Capture:
        def send(self, notification):
            alerts.append(notification)

    runner, feed, worker = runner_parts(tmp_path, venue, lambda: T, Capture())
    with feed.client, pytest.raises(exception):
        runner.poll()
    assert worker.pilot.last_ms is None
    assert alerts[-1].code == code and alerts[-1].severity == "CRITICAL"
    if fault == "fail":
        assert venue.calls.count(KLINES) == 3


@pytest.mark.parametrize("manual_halt", [False, True])
def test_owner_flatten_and_exec08(tmp_path, manual_halt):
    now = [T]
    cfg = Config(tmp_path, trade_mode="SIMULATION")
    worker = ExecutionWorker(cfg, now=lambda: now[0], pilot_strategy_id=PRIMARY)
    worker.run_pilot_cycle(frame(), MARKS)
    for _ in range(2):
        now[0] += STEP
        worker.run_pilot_cycle(frame(now[0], signal=False, volume=1), MARKS)
    assert worker.engine.positions[BTC]
    expected_qty = abs(worker.engine.positions[BTC])
    assert worker.pilot.active[BTC].entry and worker.pilot.active[BTC].protection

    def command(kind, key, strategy=PRIMARY, confirm=True):
        return worker.execute_command(
            command_id=key,
            idempotency_key=key,
            command_type=kind,
            payload={"confirm": confirm, "strategy_id": strategy},
        )

    for kind in ("CONFIRM", "TWEAK", "CANCEL"):
        assert command(kind, kind)["reason"] == "PILOT_REQUIRES_STRATEGY_CYCLE"
    assert command("FLATTEN_REDUCE_ONLY", "alpha", CHALLENGER)["reason"] == (
        "SHADOW_ONLY_BLOCKED_FROM_LAYER3"
    )
    assert command("FLATTEN_REDUCE_ONLY", "no-confirm", confirm=False)["reason"] == (
        "EXPLICIT_CONFIRMATION_REQUIRED"
    )
    assert command("FLATTEN_REDUCE_ONLY", "")["reason"] == "IDEMPOTENCY_KEY_REQUIRED"
    if manual_halt:
        assert command("ARM_KILL_SWITCH", "arm", "B2_TREND_SETUP_V1")["accepted"]

    app = create_app(cfg, now=lambda: now[0])
    client = TestClient(app)
    payload = {
        "command_type": "FLATTEN_REDUCE_ONLY",
        "confirm": True,
        "idempotency_key": "flatten",
        "strategy_id": PRIMARY,
    }
    queued = client.post("/v1/commands", json=payload)
    assert queued.status_code == 202
    (result,) = worker.poll_terminal_commands(app.state.store)
    assert result["flattened_positions"] == 2
    replay = client.post("/v1/commands", json=payload).json()
    assert replay["idempotent_replay"] and replay["result"] == result
    assert not worker.poll_terminal_commands(app.state.store)
    assert not worker.pilot.active and not any(worker.engine.positions.values())
    assert all(
        not o.remaining_qty or o.state.value == "CANCELED" for o in worker.engine.orders.values()
    )
    fill = next(
        f
        for f in worker.engine.ledger.fill_events
        if worker.engine.orders[f.client_order_id].symbol == BTC
        and worker.engine.orders[f.client_order_id].intent_kind == IntentKind.FLATTEN
    )
    assert fill.fill_px == MARKS[BTC] and fill.fill_qty == expected_qty
    assert fill.fee_usdt == fill.fill_qty * fill.fill_px * D(".0005")
    restarted = ExecutionWorker(cfg, now=lambda: now[0], pilot_strategy_id=PRIMARY)
    recovery = restarted.recover_on_restart()
    if manual_halt:
        event = recovery.reconciliation_event
        assert event.local_state_hash == event.observed_state_hash
        assert recovery.final_account_state.value == "HALTED"
        disarm = restarted.execute_command(
            command_id="disarm",
            idempotency_key="disarm",
            command_type="DISARM_KILL_SWITCH",
            payload={"confirm": True},
        )
        assert disarm["accepted"]
        recovery = restarted.recover_on_restart()
    assert recovery.zero_diff
    assert not restarted.pilot.active
    assert restarted.engine.total_fees_usdt == worker.engine.total_fees_usdt


def test_cli_guards_and_ntfy(tmp_path, monkeypatch):
    venue = Venue()
    transport = httpx.MockTransport(venue)
    argv = ["--state-root", str(tmp_path), "--once", "--poll-buffer-sec", "0"]
    for mode in ([], ["--trade-mode", "LIVE_OWNER_CONFIRMED"]):
        with pytest.raises(SystemExit) as exc:
            main(argv + mode, transport=transport)
        assert exc.value.code == 2
    assert not venue.calls
    topics = []

    def ntfy(request):
        message = json.loads(request.content)
        assert request.method == "POST" and request.headers["authorization"] == "Bearer test-token"
        topics.append(message["topic"])
        return httpx.Response(
            200, json={"id": "fixture-ack", "event": "message", "topic": topics[-1]}
        )

    monkeypatch.setenv("PILOT_TEST_TOKEN", "test-token")
    main(
        argv
        + [
            "--trade-mode",
            "SIMULATION",
            "--ntfy-base-url",
            "https://notify.invalid",
            "--ntfy-token-env",
            "PILOT_TEST_TOKEN",
            "--ntfy-topic-info",
            "pilot-info",
        ],
        transport=transport,
        ntfy_transport=httpx.MockTransport(ntfy),
        clock=lambda: T,
    )
    assert set(venue.calls) == {TIME, INSTRUMENTS, KLINES, MARK, FUNDING}
    assert set(topics) == {"pilot-info", "quant-opportunity"}
    app = create_app(Config(tmp_path, trade_mode="SIMULATION"), now=lambda: T)
    client = TestClient(app)
    for state in ("DEVICE_RECEIPT", "HUMAN_ACTION"):
        reply = client.post(
            "/v1/notifications/receipt",
            json={
                "dedupe_key": f"PILOT_BURNIN_STARTED:{T}",
                "revision": 1,
                "state": state,
                "evidence_id": f"fixture-{state}",
            },
        )
        assert reply.status_code == 200
    assert {"ATTEMPTED", "PROVIDER_ACK", "DEVICE_RECEIPT", "HUMAN_ACTION"} == set(
        reply.json()["receipts"]
    )


def test_explicit_proxy_validation_and_cli_wiring(tmp_path):
    direct = BinancePilotFeed(clock=lambda: T)
    proxied = BinancePilotFeed(proxy="http://127.0.0.1:7897", clock=lambda: T)
    try:
        assert direct.proxy is None and not direct.client._mounts
        assert proxied.proxy == "http://127.0.0.1:7897"
        assert len(proxied.client._mounts) == 1
        assert next(iter(proxied.client._mounts.keys())).pattern == "all://"
    finally:
        direct.client.close()
        proxied.client.close()

    for bad in ("", "ftp://127.0.0.1:7897", "http://", "http://127.0.0.1:7897\nbad"):
        with pytest.raises(ValueError, match="INVALID_PROXY_URL"):
            BinancePilotFeed(proxy=bad, clock=lambda: T)

    venue = Venue()
    with pytest.raises(SystemExit) as exc:
        main(
            [
                "--state-root",
                str(tmp_path),
                "--trade-mode",
                "SIMULATION",
                "--once",
                "--proxy",
                "ftp://127.0.0.1:7897",
            ],
            transport=httpx.MockTransport(venue),
            clock=lambda: T,
        )
    assert exc.value.code == 2 and not venue.calls

    main(
        [
            "--state-root",
            str(tmp_path),
            "--trade-mode",
            "SIMULATION",
            "--once",
            "--poll-buffer-sec",
            "0",
            "--proxy",
            "http://127.0.0.1:7897",
        ],
        transport=httpx.MockTransport(venue),
        clock=lambda: T,
    )
    assert set(venue.calls) == {TIME, INSTRUMENTS, KLINES, MARK, FUNDING}
