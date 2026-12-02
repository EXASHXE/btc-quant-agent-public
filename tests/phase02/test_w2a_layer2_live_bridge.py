"""Exercise the explicit live Layer 2 contract with synthetic loopback HTTPS."""

from contextlib import contextmanager, nullcontext
from dataclasses import asdict
import gzip
from hashlib import sha256
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import ssl
from urllib.parse import parse_qsl, urlsplit

import pytest

from loopback import running, serve_proxy
from test_i3_layer2_readonly_account import Clock, KEY, SECRET, UID_MARKER, assert_no_secrets, private_json
from test_runtime import pki  # noqa: F401
from quant_agent_bridge.account_context_provider import ReadOnlyAccountContextProvider
from quant_core import cli
from quant_core.account_context import (
    refresh_account_cache, validate_account_risk_snapshot_v1, validate_position_snapshot_v1,
)
from quant_transport import layer2
from quant_transport.layer2_store import Layer2Store
from quant_transport.routes import HOST, PORT, SYMBOLS, TIME, SourceBlocked

STATE_DB = "account_context.sqlite"


def approve(folder, ca, clock, *, proxy_port=None, **changes):
    fixture_ca = folder / "fixture-live-ca.pem"
    fixture_ca.write_bytes(ca.read_bytes())
    fixture_ca.chmod(0o600)
    credentials = folder / "fixture-live-key.json"
    pin = private_json(credentials, {"api_key": KEY, "api_secret": SECRET})
    approval = folder / layer2.LIVE_APPROVAL_FILENAME
    private_json(approval, {
        "schema": layer2.LIVE_APPROVAL_SCHEMA, "mode": layer2.LIVE_MODE, "revoked": False,
        "not_before_ms": clock.wall - 1, "expires_ms": clock.wall + 60_000, "host": HOST, "port": PORT,
        "allowed_get_routes": list(layer2.FETCH_ORDER),
        "profile": {"mode": "EXPLICIT_LOCAL_PROXY" if proxy_port else "DIRECT",
                    "proxy_uri": f"http://127.0.0.1:{proxy_port}" if proxy_port else None},
        "ca_path": str(fixture_ca), "ca_sha256": sha256(fixture_ca.read_bytes()).hexdigest(),
        "credential_path": str(credentials), "credential_sha256": pin,
        "symbols": list(SYMBOLS), "cache_ttl_seconds": 5,
    } | changes)
    return approval, credentials


@contextmanager
def venue(leaf, clock, *, account=None, position=None, payloads=None, gzip_routes=()):
    calls, signatures, snis = [], [], []
    private = {"uid": UID_MARKER, "apiKey": KEY, "apiSecret": SECRET}
    responses = {
        TIME: {"serverTime": clock.wall},
        layer2.ACCOUNT: {"multiAssetsMargin": False, "totalMarginBalance": "500",
                         "totalInitialMargin": "12", "availableBalance": "400", **private} | (account or {}),
        layer2.BALANCE: [{"asset": "USDT", "availableBalance": "400.00", **private}],
        layer2.POSITION_RISK: [
            {"symbol": "BTCUSDT", "positionSide": "BOTH", "positionAmt": "-2", "entryPrice": "50",
             "markPrice": "48", "notional": "-96", "unRealizedProfit": "4", **private} | (position or {}),
            {"symbol": "ETHUSDT", "positionSide": "LONG", "positionAmt": "1", "entryPrice": "29",
             "markPrice": "30", "notional": "30", "unRealizedProfit": "1", "liquidationPrice": "10.00"},
        ],
    }

    bodies = {route: json.dumps(body).encode() for route, body in responses.items()}
    bodies.update(payloads or {})
    for route in gzip_routes:
        bodies[route] = gzip.compress(bodies[route])

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            url = urlsplit(self.path)
            good = self.headers.get("Host") == HOST
            if url.path == TIME:
                good &= not url.query and self.headers.get("X-MBX-APIKEY") is None
            else:
                query, _, supplied = url.query.rpartition("&signature=")
                signature = hmac.new(SECRET.encode(), query.encode(), sha256).hexdigest()
                signatures.append(signature)
                good &= (hmac.compare_digest(signature, supplied) and self.headers.get("X-MBX-APIKEY") == KEY
                         and url.path in layer2.READ_ONLY_ROUTES
                         and parse_qsl(query) == [("timestamp", str(clock.wall - 1)), ("recvWindow", "5000")])
            calls.append((self.command, url.path, good))
            raw = bodies[url.path]
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            if url.path in gzip_routes:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(*leaf)
    context.set_servername_callback(lambda _sock, name, _context: snis.append(name))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    with running(server):
        yield server.server_address[1], calls, signatures, snis


def route_direct_locally(monkeypatch, port):
    socket_to = layer2.socket_to
    mock_public_ip = "192.0.2.1"
    monkeypatch.setattr(layer2, "resolve_direct", lambda _: mock_public_ip)
    monkeypatch.setattr(layer2, "public_ipv4", lambda peer: peer == mock_public_ip)

    def test_socket(peer, destination, deadline):
        assert (peer, destination) == (mock_public_ip, PORT)
        return socket_to("127.0.0.1", port, deadline)

    monkeypatch.setattr(layer2, "socket_to", test_socket)


@pytest.mark.parametrize("proxy_mode", [False, True])
def test_live_cli_port_routes_contracts_and_cache(private_state, pki, monkeypatch, capsys, proxy_mode):
    clock = Clock()
    ca, leaves = pki
    monkeypatch.setattr(cli, "SystemClock", lambda: clock)
    monkeypatch.setattr(cli, "require_foreground", lambda: None)
    with venue(leaves["good"], clock) as (port, calls, signatures, snis):
        with (serve_proxy(port) if proxy_mode else nullcontext()) as proxy:
            if not proxy_mode:
                route_direct_locally(monkeypatch, port)
            path, credential = approve(private_state, ca, clock, proxy_port=proxy.server_address[1] if proxy else None)
            policy = layer2.LiveLayer2Policy.from_path(str(path))
            db_path = private_state / STATE_DB
            provider = ReadOnlyAccountContextProvider(db_path, policy, clock=clock)
            assert provider.read().status == provider.read_risk().freshness == "UNAVAILABLE_LOCKED"
            assert provider.read_positions() == () and not db_path.exists()
            assert cli.main(["account-refresh", "--live-readonly", "--approval", str(path),
                             "--state", str(private_state)]) == 0
            output = capsys.readouterr()
            assert json.loads(output.out) == {"layer2": "FRESH"}
            assert calls == [("GET", route, True) for route in (TIME, *layer2.FETCH_ORDER, TIME)]
            assert snis == [HOST] * 5
            if proxy:
                assert len(proxy.records) == 5
                assert all(row.startswith(f"CONNECT {HOST}:{PORT} HTTP/1.1") for row in proxy.records)
                assert_no_secrets(proxy.records, signatures)
    credential.unlink()
    combined = provider.read_snapshot()
    assert combined.context.status == "FRESH"
    summary = combined.risk
    assert validate_account_risk_snapshot_v1(asdict(summary)) == summary
    assert (summary.total_equity_usdt, summary.available_margin_usdt, summary.initial_margin_usdt) == ("500", "400", "12")
    assert (summary.gross_exposure_usdt, summary.net_exposure_usdt, summary.effective_leverage) == ("126", "-66", "0.252")
    assert summary.margin_mode == "SINGLE_ASSET" and summary.open_position_count == 2
    btc, eth = provider.read_positions()
    assert validate_position_snapshot_v1(asdict(btc)) == btc
    assert (btc.entry_price, btc.mark_price, btc.unrealized_pnl_usdt, btc.liquidation_price) == ("50", "48", "4", None)
    assert (eth.position_qty, eth.side, eth.liquidation_price) == ("1", "LONG", "10")
    assert set(asdict(btc)) == {"symbol", "side", "position_qty", "entry_price", "mark_price", "notional_usdt",
                               "unrealized_pnl_usdt", "liquidation_price", "margin_mode"}
    with pytest.raises(SourceBlocked):
        validate_position_snapshot_v1(asdict(btc) | {"realized_pnl_usdt": "0"})
    with pytest.raises(SourceBlocked):
        validate_account_risk_snapshot_v1(asdict(summary) | {"open_position_count": False})
    assert_no_secrets((output, combined, db_path.read_bytes()), signatures)
    assert db_path.stat().st_mode & 0o777 == 0o600
    clock.advance(5_001)
    assert provider.read().status == provider.read_risk().freshness == "STALE"


@pytest.mark.parametrize("fault", ["absent", "revoked", "expired", "host", "port", "route", "permission", "default"])
def test_live_approval_fails_closed_before_key_or_socket(private_state, pki, monkeypatch, capsys, fault):
    ca, _ = pki
    clock = Clock()
    monkeypatch.setattr(cli, "SystemClock", lambda: clock)
    changes = {
        "revoked": {"revoked": True}, "expired": {"not_before_ms": clock.wall - 2, "expires_ms": clock.wall},
        "host": {"host": "127.0.0.1"}, "port": {"port": 444},
        "route": {"allowed_get_routes": [layer2.ACCOUNT, layer2.BALANCE, "/fapi/v1/order"]},
    }
    approval, _ = approve(private_state, ca, clock, **changes.get(fault, {}))
    if fault == "permission":
        approval.chmod(0o644)
    if fault == "absent":
        approval.unlink()

    def denied(*_):
        pytest.fail("Invalid approval attempted a credential read or socket")

    monkeypatch.setattr(layer2, "_live_credentials", denied)
    monkeypatch.setattr(layer2, "socket_to", denied)
    with pytest.raises(SourceBlocked):
        layer2.Layer2Policy(True, str(approval), "1" * 64).require_approval(clock.wall)
    mode = ["--live-readonly"] if fault != "default" else []
    assert cli.main(["account-refresh", *mode, "--approval", str(approval), "--state", str(private_state)]) == 2
    assert json.loads(capsys.readouterr().err)["error"] == "LAYER2_NOT_AUTHORIZED"
    assert not (private_state / STATE_DB).exists()


@pytest.mark.parametrize("fault", ["credential-pin", "credential-mode", "multi-asset", "missing-entry", "secret-in-price"])
def test_live_capture_errors_have_no_secret_or_chain(private_state, pki, monkeypatch, fault):
    clock = Clock()
    ca, leaves = pki
    account = {"multiAssetsMargin": True} if fault == "multi-asset" else None
    position = {"entryPrice": SECRET if fault == "secret-in-price" else None} if fault in (
        "missing-entry", "secret-in-price",
    ) else None
    with venue(leaves["good"], clock, account=account, position=position) as (port, calls, signatures, _):
        route_direct_locally(monkeypatch, port)
        approval, credential = approve(private_state, ca, clock)
        if fault == "credential-pin":
            private_json(credential, {"api_key": KEY, "api_secret": SECRET + "_changed"})
        if fault == "credential-mode":
            credential.chmod(0o644)
        policy = layer2.LiveLayer2Policy.from_path(str(approval))
        store = Layer2Store(private_state / STATE_DB)
        with pytest.raises(SourceBlocked) as caught:
            refresh_account_cache(policy, store, clock=clock)
        error = caught.value
        assert error.__cause__ is None and error.__context__ is None
        assert_no_secrets((repr(error), str(error), store.path.read_bytes()), signatures)
        if fault.startswith("credential"):
            assert error.code == "LAYER2_CREDENTIALS_UNAVAILABLE" and not calls
        assert ReadOnlyAccountContextProvider(store.path, policy, clock=clock).read_risk().freshness == "UNAVAILABLE_LOCKED"


def large_portfolio_payloads():
    # Single-asset account data and flat risk records both include inactive symbols.
    # Exercise mixed position sides across 400 symbols.
    zero = "0.000000000000000000"
    risk_rows = [
        {
            "symbol": f"COIN{index:03}USDT", "positionSide": side,
            "positionAmt": zero, "entryPrice": zero, "breakEvenPrice": zero,
            "markPrice": "1.200000000000000000", "unRealizedProfit": zero,
            "liquidationPrice": zero, "leverage": "20", "maxNotionalValue": "1000000.00000000",
            "marginType": "cross", "isolatedMargin": zero, "isAutoAddMargin": "false",
            "notional": zero, "isolatedWallet": zero, "updateTime": 1735689600000,
            "uid": UID_MARKER,
        }
        for index in range(399)
        for side in ("BOTH", "LONG", "SHORT")
    ]
    risk_rows[-1].update(positionAmt="-3", entryPrice="15", markPrice="10", notional="-30", unRealizedProfit="15")
    risk_rows.append(risk_rows[0] | {"symbol": "BTCUSDT", "positionAmt": "2", "entryPrice": "49",
                                    "markPrice": "50", "notional": "100", "unRealizedProfit": "2"})
    account_rows = [
        {
            "symbol": row["symbol"], "positionSide": row["positionSide"], "positionAmt": row["positionAmt"],
            "entryPrice": row["entryPrice"], "notional": row["notional"], "unrealizedProfit": row["unRealizedProfit"],
            "initialMargin": zero, "maintMargin": zero, "positionInitialMargin": zero,
            "openOrderInitialMargin": zero, "bidNotional": zero, "askNotional": zero,
            "isolatedWallet": zero, "maxNotional": "1000000.00000000", "leverage": "20",
            "isolated": False, "updateTime": row["updateTime"], "uid": UID_MARKER,
        }
        for row in risk_rows
    ]
    account = {
        "multiAssetsMargin": False, "totalMarginBalance": "500", "totalInitialMargin": "12",
        "availableBalance": "400", "positions": account_rows,
        "assets": [{"asset": "USDT", "marginBalance": "500", "availableBalance": "400"}],
        "uid": UID_MARKER,
    }
    return {layer2.ACCOUNT: json.dumps(account).encode(), layer2.POSITION_RISK: json.dumps(risk_rows).encode()}


def test_large_portfolio_capture_and_cache(private_state, pki, monkeypatch):
    ca, leaves = pki
    clock = Clock()
    payloads = large_portfolio_payloads()
    for raw in payloads.values():
        assert 512 * 1024 < len(raw) < 1024 * 1024
    with venue(leaves["good"], clock, payloads=payloads, gzip_routes=(layer2.POSITION_RISK,)) as (
        port, calls, signatures, _,
    ):
        route_direct_locally(monkeypatch, port)
        approval, _ = approve(private_state, ca, clock)
        policy = layer2.LiveLayer2Policy.from_path(str(approval))
        store = Layer2Store(private_state / STATE_DB)
        snapshot = refresh_account_cache(policy, store, clock=clock)
    assert calls == [("GET", route, True) for route in (TIME, *layer2.FETCH_ORDER, TIME)]
    cached = ReadOnlyAccountContextProvider(store.path, policy, clock=clock).read_snapshot()
    assert cached == snapshot
    for summary in (cached.context, cached.risk):
        assert (summary.gross_exposure_usdt, summary.net_exposure_usdt, summary.effective_leverage) == (
            "130", "70", "0.26",
        )
    assert cached.risk.open_position_count == 2
    assert [(row.symbol, row.side) for row in cached.position_snapshots] == [
        ("BTCUSDT", "BOTH"), ("COIN398USDT", "SHORT"),
    ]
    assert [(row.symbol, row.gross_exposure_usdt) for row in cached.positions] == [
        ("BTCUSDT", "100"), ("ETHUSDT", "0"), ("SOLUSDT", "0"),
    ]
    durable = store.path.read_bytes()
    assert len(durable) < 64 * 1024
    assert_no_secrets((snapshot, durable), signatures)


@pytest.mark.parametrize("route", layer2.FETCH_ORDER)
def test_layer2_decoded_cap_is_exactly_four_mib(private_state, pki, monkeypatch, route):
    ca, leaves = pki
    clock = Clock()
    raw = large_portfolio_payloads() | {layer2.BALANCE: b'[{"asset":"USDT","availableBalance":"400"}]'}
    cap = 4 * 1024 * 1024
    padding = b" " * (cap - len(raw[route]))
    for excess in (0, 1):
        payloads = raw | {route: raw[route] + padding + b" " * excess}
        assert len(gzip.compress(payloads[route])) < cap
        with venue(leaves["good"], clock, payloads=payloads, gzip_routes=(route,)) as (port, calls, signatures, _):
            with monkeypatch.context() as patch:
                route_direct_locally(patch, port)
                approval, _ = approve(private_state, ca, clock)
                policy = layer2.LiveLayer2Policy.from_path(str(approval))
                store = Layer2Store(private_state / STATE_DB)
                if not excess:
                    assert refresh_account_cache(policy, store, clock=clock).risk.freshness == "FRESH"
                    assert calls == [("GET", item, True) for item in (TIME, *layer2.FETCH_ORDER, TIME)]
                    continue
                with pytest.raises(SourceBlocked, match="^DECODED_PAYLOAD_TOO_LARGE$") as caught:
                    refresh_account_cache(policy, store, clock=clock)
        assert calls[-1] == ("GET", route, True)
        assert len(calls) == 2 + layer2.FETCH_ORDER.index(route)
        assert caught.value.__cause__ is caught.value.__context__ is None
        state = ReadOnlyAccountContextProvider(store.path, policy, clock=clock).read()
        assert state.status == "UNAVAILABLE_LOCKED"
        assert_no_secrets((repr(caught.value), store.path.read_bytes()), signatures)
