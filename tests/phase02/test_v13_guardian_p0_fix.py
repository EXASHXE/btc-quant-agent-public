"""Offline regressions for Guardian capture, sizing lockout and delivery diagnostics."""

import http.client
import json
import sqlite3
import ssl
from contextlib import nullcontext
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler
from types import SimpleNamespace

import pytest
import test_runtime
from _phase02_helpers import _open_orders_venue
from loopback import serve_proxy
from test_i3_layer2_readonly_account import (
    SECRET,
    Clock,
    account_venue,
    approval_policy,
    assert_no_secrets,
    private_json,
)
from test_w2_g2_native_runtime_5sym import load_infra

from quant_agent_bridge._primitives import BridgeError
from quant_agent_bridge.account_context_provider import ReadOnlyAccountContextProvider
from quant_core.account_context import (
    AccountContextCache,
    capture_guardian_context,
    refresh_account_cache,
)
from quant_transport import layer2
from quant_transport.layer2_store import Layer2Store
from quant_transport.routes import TIME, SourceBlocked

pki = test_runtime.pki

BOOT = "guardian-p0-test"
ACCOUNT_RESPONSES = {
    layer2.ACCOUNT: {"multiAssetsMargin": False, "totalMarginBalance": "1000",
                     "totalInitialMargin": "20", "availableBalance": "980"},
    layer2.BALANCE: [{"asset": "USDT", "availableBalance": "980"}],
    layer2.POSITION_RISK: [],
}


@pytest.mark.parametrize("proxy_mode", [False, True])
@pytest.mark.parametrize("disconnect", [None, "eof", "broken-pipe"])
def test_guardian_reuses_pinned_connection_without_replaying_gets(private_state, pki, monkeypatch,
                                                                 proxy_mode, disconnect):
    monkeypatch.setattr(BaseHTTPRequestHandler, "protocol_version", "HTTP/1.1")
    clock = Clock()
    ca, leaves = pki
    connects = []
    socket_to = layer2.socket_to

    def connect(peer, port, deadline):
        connects.append((peer, port))
        return socket_to(peer, port, deadline)

    monkeypatch.setattr(layer2, "socket_to", connect)
    if disconnect == "eof":
        original_recv = ssl.SSLSocket.recv

        def recv(sock, size, flags=0):
            return b"" if len(connects) == 1 else original_recv(sock, size, flags)

        monkeypatch.setattr(ssl.SSLSocket, "recv", recv)
    if disconnect == "broken-pipe":
        send = ssl.SSLSocket.send

        def broken_pipe_once(sock, wire, flags=0):
            if len(connects) == 1 and isinstance(wire, bytes) and wire.startswith(b"GET " + layer2.ACCOUNT.encode()):
                raise BrokenPipeError(SECRET)
            return send(sock, wire, flags)

        monkeypatch.setattr(ssl.SSLSocket, "send", broken_pipe_once)

    routes = (*layer2.FETCH_ORDER, *layer2.OPEN_ORDER_FETCH_ORDER)
    with _open_orders_venue(leaves["good"], clock, normal_orders=[],
                            account_responses=ACCOUNT_RESPONSES) as (port, calls, signatures):
        with (serve_proxy(port) if proxy_mode else nullcontext()) as proxy:
            policy = approval_policy(private_state, ca, port, clock,
                                     proxy_port=proxy.server_address[1] if proxy else None,
                                     allowed_get_routes=list(routes))
            store = Layer2Store(private_state / "account.sqlite")
            approval = policy.require_approval(clock.wall)
            snapshot, orders = capture_guardian_context(policy, store, approval, clock=clock, boot=BOOT)
            assert snapshot.context.status == "FRESH" and orders is not None
            assert calls == [("GET", route, True) for route in (TIME, *routes, TIME)]
            assert len(connects) == (1 if disconnect is None else 2)
            if proxy:
                assert len(proxy.records) == len(connects)
                assert_no_secrets(proxy.records, signatures)


@pytest.mark.parametrize(("fault", "code", "expected_route", "step"), [
    ("connect", "CONNECT_TIMEOUT", TIME, 1),
    ("read", "READ_TIMEOUT", layer2.ACCOUNT, 2),
    ("tls", "TLS_ERROR", TIME, 1),
    ("disconnect", "REMOTE_DISCONNECTED", layer2.ACCOUNT, 2),
    ("http", "HTTP_ERROR", layer2.ACCOUNT, 2),
    ("parse", "PARSE_OR_CONTRACT_ERROR", None, 6),
    ("storage", "STORAGE_ERROR", None, 6),
])
def test_capture_failure_persists_sanitized_outcome_and_locks_sizing(
    private_state, pki, monkeypatch, fault, code, expected_route, step,
):
    ca, leaves = pki
    clock = Clock()
    path = private_state / "account.sqlite"
    with _open_orders_venue(leaves["good"], clock, normal_orders=[],
                            account_responses=ACCOUNT_RESPONSES) as (port, _, signatures):
        policy = approval_policy(private_state, ca, port, clock)
        provider = ReadOnlyAccountContextProvider(path, policy, clock=clock, boot=BOOT)
        assert provider.refresh().status == "FRESH"
        with provider.store.connection() as db:
            previous = db.execute("SELECT * FROM account_snapshot").fetchone()
        with monkeypatch.context() as patch:
            if fault == "connect":
                def timed_out(*_):
                    raise TimeoutError(SECRET)
                patch.setattr(layer2, "socket_to", timed_out)
            elif fault == "tls":
                def tls_error(*_, **__):
                    raise ssl.SSLError(SECRET)
                patch.setattr(ssl.SSLContext, "wrap_socket", tls_error)
            elif fault in {"read", "disconnect", "http"}:
                begin = http.client.HTTPResponse.begin
                replies = 0

                def fail_response(response):
                    nonlocal replies
                    begin(response)
                    replies += 1
                    if replies == 2:
                        raise {"read": TimeoutError, "disconnect": http.client.RemoteDisconnected,
                               "http": http.client.BadStatusLine}[fault](SECRET)

                patch.setattr(http.client.HTTPResponse, "begin", fail_response)
            elif fault == "parse":
                def fail_normalization(*_):
                    raise TypeError(SECRET)
                patch.setattr("quant_core.account_context.normalize_account_capture", fail_normalization)
            else:
                save = AccountContextCache.save

                def fail_save(capture, snapshot):
                    # The lockout is visible while the writer's new snapshot is uncommitted.
                    save(capture, snapshot)
                    assert provider.read_risk().freshness == "UNAVAILABLE_LOCKED"
                    raise sqlite3.OperationalError(SECRET)

                patch.setattr(AccountContextCache, "save", staticmethod(fail_save))
            clock.advance(1)
            with pytest.raises(SourceBlocked, match=f"^{code}$") as caught:
                refresh_account_cache(policy, provider.store, clock=clock, boot=BOOT)
            if fault in {"read", "disconnect", "http"}:
                assert replies == 2
            assert caught.value.__cause__ is None and caught.value.__context__ is None
            assert (caught.value.capture_route, caught.value.capture_step) == (expected_route, step)
        with provider.store.connection() as db:
            assert db.execute("SELECT status,reason,route,step FROM capture_status WHERE id=1").fetchone() == (
                "FAILED", code, expected_route, step,
            )
            latest = db.execute("SELECT * FROM account_snapshot").fetchone()
            assert latest == (None if fault == "parse" else previous)
        assert_no_secrets(caught.value, signatures)
        assert_no_secrets(path.read_bytes(), signatures)
        assert provider.read_risk().freshness == "UNAVAILABLE_LOCKED"
        assert provider.refresh().status == "FRESH"
        approval = policy.require_approval(clock.wall)
        clock.advance(approval.cache_ttl_seconds * 1000)
        assert provider.read_risk().freshness == "STALE"


@pytest.mark.parametrize("leaf", ["wrong", "rogue"])
def test_tls_rejection_reports_taxonomy_before_any_get(private_state, pki, leaf):
    ca, leaves = pki
    clock = Clock()
    with account_venue(leaves[leaf], clock) as server:
        policy = approval_policy(private_state, ca, server.server_address[1], clock)
        store = Layer2Store(private_state / "account.sqlite")
        with pytest.raises(SourceBlocked, match="^TLS_ERROR$") as caught:
            refresh_account_cache(policy, store, clock=clock, boot=BOOT)
        assert caught.value.__cause__ is None and caught.value.__context__ is None
        assert server.records == []
        with store.connection() as db:
            assert db.execute("SELECT reason,route,step FROM capture_status WHERE id=1").fetchone() == (
                "TLS_ERROR", TIME, 1,
            )


@pytest.mark.parametrize("fault", ["revoked", "sticky"])
def test_revocation_and_sticky_stop_clear_snapshot(private_state, pki, fault):
    ca, leaves = pki
    clock = Clock()
    with account_venue(leaves["good"], clock) as server:
        policy = approval_policy(private_state, ca, server.server_address[1], clock)
        provider = ReadOnlyAccountContextProvider(private_state / "account.sqlite", policy, clock=clock, boot=BOOT)
        assert provider.refresh().status == "FRESH"
        if fault == "revoked":
            path = private_state / layer2.APPROVAL_FILENAME
            raw = path.read_bytes()
            private_json(path, json.loads(raw) | {"revoked": True})
        else:
            with provider.store.connection(write=True) as db:
                db.execute("UPDATE wire_guard SET halt=418")
        code = "LAYER2_NOT_AUTHORIZED" if fault == "revoked" else "STICKY_VENUE_STOP"
        with pytest.raises(SourceBlocked, match=f"^{code}$"):
            refresh_account_cache(policy, provider.store, clock=clock, boot=BOOT)
        assert len(server.records) == 5
        with provider.store.connection() as db:
            assert db.execute("SELECT COUNT(*) FROM account_snapshot").fetchone() == (0,)
        if fault == "revoked":
            path.write_bytes(raw)
        assert provider.read_risk().freshness == "UNAVAILABLE_LOCKED"


def test_legacy_cache_migration_and_interrupted_capture(private_state, pki, monkeypatch):
    ca, leaves = pki
    clock = Clock()
    with _open_orders_venue(leaves["good"], clock, normal_orders=[],
                            account_responses=ACCOUNT_RESPONSES) as (port, _, _):
        policy = approval_policy(private_state, ca, port, clock)
        path = private_state / "account.sqlite"
        provider = ReadOnlyAccountContextProvider(path, policy, clock=clock, boot=BOOT)
        assert provider.refresh().status == "FRESH"
        with sqlite3.connect(path) as db:
            db.execute("DROP TABLE capture_status")
            db.execute("PRAGMA user_version=1")
        assert provider.read_risk().freshness == "FRESH"
        with monkeypatch.context() as patch:
            def interrupted(*_):
                raise KeyboardInterrupt()
            patch.setattr(layer2, "socket_to", interrupted)
            with pytest.raises(KeyboardInterrupt):
                refresh_account_cache(policy, provider.store, clock=clock, boot=BOOT)
        with provider.store.connection() as db:
            assert db.execute("SELECT status FROM capture_status WHERE id=1").fetchone() == ("PENDING",)
            assert db.execute("SELECT COUNT(*) FROM account_snapshot").fetchone() == (1,)
        assert provider.read_risk().freshness == "UNAVAILABLE_LOCKED"
        assert provider.refresh().status == "FRESH"


@pytest.mark.parametrize(("error", "code", "error_class"), [
    (BridgeError("FEISHU_TOKEN_FAILED"), "FEISHU_TOKEN_FAILED", "BridgeError"),
    (BridgeError(SECRET), "DELIVERY_BRIDGE_ERROR", "BridgeError"),
    (OSError(SECRET), "DELIVERY_IO_ERROR", "OSError"),
    (sqlite3.OperationalError(SECRET), "DELIVERY_STORAGE_ERROR", "OperationalError"),
])
def test_failed_delivery_reports_only_sanitized_diagnostics(private_state, pki, monkeypatch,
                                                           capsys, error, code, error_class):
    runner = load_infra(monkeypatch, "run_guardian")
    clock = Clock()
    clock.wall = clock.wall // 60_000 * 60_000 + 5000
    ca, _ = pki
    policy = approval_policy(private_state, ca, 23001, clock)

    def unavailable(*_, **__):
        raise SourceBlocked("READ_TIMEOUT")

    def failed_sink(*_, **__):
        raise error

    config = private_state / "guardian.json"
    private_json(config, {
        "enabled": True, "state": str(private_state), "layer2": asdict(policy),
        "feishu_config_path": str(private_state / "feishu.json"),
        "feishu_config_sha256": "a" * 64, "receive_id": "ou_fixture",
    })
    monkeypatch.setattr(runner, "capture_guardian_context", unavailable)
    monkeypatch.setattr(runner, "SystemClock", lambda: clock)
    monkeypatch.setattr(runner, "FeishuSender", lambda *_, **__: SimpleNamespace(send_guardian_alert=failed_sink))
    assert runner.main(["--config", str(config)]) == 1
    output = capsys.readouterr().out
    result = json.loads(output)
    assert result["status"] == "GUARDIAN_ACCOUNT_UNAVAILABLE"
    assert len(result["delivery"]) == 1
    item = result["delivery"][0]
    assert item["status"] == item["delivery_status"] == "NOT_SENT"
    assert (item["delivery_error_code"], item["delivery_error_class"]) == (code, error_class)
    assert "guardian" not in result
    assert_no_secrets(output)
