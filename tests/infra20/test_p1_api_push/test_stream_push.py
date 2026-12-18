"""Real loopback stream flushing and fixture-only provider transport."""

import json
import socket
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import httpx
import pytest
import uvicorn
from quant_api.app import create_app
from quant_api.config import Config
from quant_api.push.notifier import Notification, PushNotifier, Severity
from quant_api.push.ntfy import NtfyPushAdapter
from quant_api.streams.sse import EventBuffer
from quant_api.terminal_store import TerminalStore

NOW = 1_735_689_720_000
TOPICS = {
    Severity.CRITICAL: "critical-fixture",
    Severity.OPPORTUNITY: "opp-fixture",
    Severity.INFO: "info-fixture",
}


def make_ticks(config, tick):
    path = config.domain("guardian_ticks")
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA application_id=0x51533554")
        db.execute("PRAGMA user_version=1")
        db.execute(
            "CREATE TABLE IF NOT EXISTS ticks(tick INTEGER PRIMARY KEY,state TEXT,cycles INTEGER)"
        )
        db.execute("INSERT INTO ticks VALUES(?,?,?)", (tick, "DONE", 1))
    db.close()


def test_cursor_resume_gap_and_private_lane(tmp_path):
    config = Config(
        tmp_path, private_approval_sha256="a" * 64, private_approval_expires_ms=NOW + 10
    )
    make_ticks(config, NOW)
    buffer = EventBuffer(capacity=1)
    pub, frames = buffer.poll(config, NOW, False, None)
    assert "INITIAL_SNAPSHOT" in frames[0]
    priv, frames = buffer.poll(config, NOW, True, None)
    assert "INITIAL_SNAPSHOT" in frames[0]
    make_ticks(config, NOW + 1)
    head, frames = buffer.poll(config, NOW + 1, False, pub)
    assert "ops_changed" in frames[0]
    assert buffer.poll(config, NOW + 1, False, pub)[1] == frames
    _, frames = buffer.poll(config, NOW + 1, False, head)
    assert frames == []
    make_ticks(config, NOW + 2)
    buffer.poll(config, NOW + 2, False, head)
    _, frames = buffer.poll(config, NOW + 2, False, pub)
    assert "CURSOR_GAP" in frames[0]
    priv2, _ = buffer.poll(config, NOW + 2, True, priv)
    _, frames = buffer.poll(config, NOW + 20, True, priv2)
    assert frames == []
    _, frames = buffer.poll(config, NOW + 20, False, priv2)
    assert "CURSOR_GAP" in frames[0] and "risk_changed" not in frames[0]
    _, frames = EventBuffer().poll(config, NOW, False, head)
    assert "CURSOR_GAP" in frames[0]


def first_event(lines):
    frame = []
    for line in lines:
        if not line and frame:
            return frame
        if line and not line.startswith(":"):
            frame.append(line)
    raise AssertionError("STREAM_ENDED")


def test_real_loopback_stream_flush_and_closed_handles(tmp_path, monkeypatch):
    import quant_api.terminal_store as stores
    from quant_api import readers

    config = Config(tmp_path, poll_seconds=0.1)
    app = create_app(config, now=lambda: NOW)
    token = app.state.store.issue("sse-device", ["public_read"], NOW + 60_000, now_ms=NOW)
    active = [0]
    guard = threading.Lock()

    def track(original):
        @contextmanager
        def tracked(*args, **kwargs):
            with original(*args, **kwargs) as db:
                with guard:
                    active[0] += 1
                try:
                    yield db
                finally:
                    with guard:
                        active[0] -= 1

        return tracked

    monkeypatch.setattr(readers, "open_readonly_sqlite", track(readers.open_readonly_sqlite))
    monkeypatch.setattr(stores, "open_readonly_sqlite", track(stores.open_readonly_sqlite))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="warning",
            access_log=False,
            ws="none",
            lifespan="off",
        )
    )
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.started
        headers = {"Authorization": f"Bearer {token}", "Origin": "capacitor://localhost"}
        with httpx.Client(
            base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=4
        ) as client:
            with client.stream("GET", "/v1/events", headers=headers) as response:
                assert response.status_code == 200
                assert response.headers["x-accel-buffering"] == "no"
                assert response.headers["cache-control"] == "no-cache"
                assert response.headers["access-control-allow-origin"] == "capacitor://localhost"
                lines = response.iter_lines()
                initial = first_event(lines)
                assert "event: snapshot_required" in initial
                cursor = next(line[4:] for line in initial if line.startswith("id: "))
                assert active[0] == 0
            make_ticks(config, NOW)
            with client.stream(
                "GET", "/v1/events", headers=headers | {"Last-Event-ID": cursor}
            ) as response:
                lines = response.iter_lines()
                update = first_event(lines)
                assert "event: ops_changed" in update
                assert active[0] == 0
                app.state.store.revoke(token)
                revoked = first_event(lines)
                assert "event: auth_required" in revoked
                assert "REVOKED" in " ".join(revoked)
    finally:
        server.should_exit = True
        thread.join(5)
        sock.close()
    assert not thread.is_alive()
    assert active[0] == 0


def notification(revision=1, expiry=NOW + 10_000):
    return Notification(
        Severity.OPPORTUNITY,
        "episode-key",
        revision,
        expiry,
        "OPPORTUNITY",
        "e" * 64,
        "BTCUSDT",
        "LONG",
    )


def adapter_fixture(calls):
    def send(request):
        body = json.loads(request.content)
        calls.append(body)
        assert request.headers["authorization"] == "Bearer synthetic-fixture-only"
        return httpx.Response(
            200, json={"event": "message", "topic": body["topic"], "id": "provider-ack-1"}
        )

    return NtfyPushAdapter(
        "https://ntfy.fixture.invalid",
        TOPICS,
        "synthetic-fixture-only",
        transport=httpx.MockTransport(send),
    )


def test_push_four_state_receipts_and_reopen(tmp_path):
    config = Config(tmp_path)
    store = TerminalStore(config.terminal_db)
    calls = []
    adapter = adapter_fixture(calls)
    notifier = PushNotifier(store, adapter, lambda: NOW)
    assert notifier.notify(notification()) == "PROVIDER_ACK"
    assert store.receipts("episode-key", 1) == ("ATTEMPTED", "PROVIDER_ACK")
    notifier.receipt("episode-key", 1, "DEVICE_RECEIPT", "device-event")
    notifier.receipt("episode-key", 1, "HUMAN_ACTION", "human-event")
    reopened = TerminalStore(config.terminal_db)
    assert reopened.receipts("episode-key", 1) == (
        "ATTEMPTED",
        "PROVIDER_ACK",
        "DEVICE_RECEIPT",
        "HUMAN_ACTION",
    )
    assert PushNotifier(reopened, adapter, lambda: NOW).notify(notification()) == "DEDUPLICATED"
    # Direct HUMAN_ACTION without DEVICE_RECEIPT is allowed (S1-04) without fabricating DEVICE_RECEIPT
    assert notifier.notify(notification(revision=2)) == "PROVIDER_ACK"
    notifier.receipt("episode-key", 2, "HUMAN_ACTION", "direct-ui-ack")
    assert reopened.receipts("episode-key", 2) == ("ATTEMPTED", "PROVIDER_ACK", "HUMAN_ACTION")
    assert len(calls) == 2
    assert calls[0]["priority"] == 4 and calls[0]["click"] == "quant://opportunity/" + "e" * 64


def test_push_dedupe_concurrent_expiry_revision_and_failure(tmp_path):
    store = TerminalStore(Config(tmp_path).terminal_db)
    calls = []
    adapter = adapter_fixture(calls)

    def send(_):
        return PushNotifier(store, adapter, lambda: NOW).notify(notification(2))

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(send, range(4)))
    assert results.count("PROVIDER_ACK") == 1 and results.count("DEDUPLICATED") == 3
    notifier = PushNotifier(store, adapter, lambda: NOW)
    assert notifier.notify(notification(1)) == "SUPERSEDED"
    assert notifier.notify(notification(3, expiry=NOW)) == "EXPIRED"
    assert notifier.notify(notification(4)) == "PROVIDER_ACK"
    assert len(calls) == 2
    bad = NtfyPushAdapter(
        "https://ntfy.fixture.invalid",
        TOPICS,
        "synthetic-fixture-only",
        transport=httpx.MockTransport(lambda req: httpx.Response(503)),
    )
    assert PushNotifier(store, bad, lambda: NOW).notify(notification(5)) == "ATTEMPTED"
    assert store.receipts("episode-key", 5) == ("ATTEMPTED",)


@pytest.mark.parametrize(
    "unsafe",
    [
        "sk-1234567890abcd",
        "/root/private",
        "C:\\Users",
        "Bearer abc",
        "ep..traversal",
    ],
)
def test_push_privacy_rejects(unsafe):
    with pytest.raises(ValueError):
        Notification(
            Severity.OPPORTUNITY, "key", 1, NOW + 1000, "OPPORTUNITY", unsafe, "BTCUSDT", "LONG"
        )


def test_push_invalid_origin_and_provider_ack(tmp_path):
    store = TerminalStore(Config(tmp_path).terminal_db)
    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, json={"event": "message", "topic": "wrong", "id": "ack"})
    )
    with pytest.raises(ValueError):
        NtfyPushAdapter("http://ntfy.fixture.invalid", TOPICS, "x", transport=transport)
    adapter = NtfyPushAdapter("https://ntfy.fixture.invalid", TOPICS, "x", transport=transport)
    notifier = PushNotifier(store, adapter, lambda: NOW)
    assert notifier.notify(notification()) == "ATTEMPTED"
    assert store.receipts("episode-key", 1) == ("ATTEMPTED",)


def test_push_batch_and_expired_revision_tombstone(tmp_path):
    store = TerminalStore(Config(tmp_path).terminal_db)
    calls = []
    notifier = PushNotifier(store, adapter_fixture(calls), lambda: NOW)
    assert notifier.notify_many([notification(1), notification(3), notification(2)]) == {
        "episode-key": "PROVIDER_ACK"
    }
    assert len(calls) == 1
    assert notifier.notify(notification(5, expiry=NOW)) == "EXPIRED"
    assert store.receipts("episode-key", 5) == ()
    assert notifier.notify(notification(4)) == "SUPERSEDED"
    assert len(calls) == 1
