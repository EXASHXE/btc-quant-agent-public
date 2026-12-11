"""Offline signed GET, lease-free account cache and advisory integration checks."""

import ast
import hmac
import json
import os
import pickle
import sqlite3
import ssl
import stat
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

import pytest
import test_runtime
import test_s5_radar_runtime
from _phase02_helpers import NOW
from loopback import running, serve_proxy
from test_i1_monitoring import MS, TICK, genuine_card, radar_response
from test_s6_bridge import make_envelope, write_sidecar
from test_s6_dependencies import FROZEN_B2_KERNEL_SHA256, FROZEN_CLOCK_SHA256

from quant_agent_bridge.account_context_provider import ReadOnlyAccountContextProvider
from quant_agent_bridge.v6_cards import render_opportunity
from quant_agent_bridge.v6_opportunity_view import build_unified_opportunity_view
from quant_core import cli
from quant_core.collector import GENUINE
from quant_core.journal import Journal
from quant_core.model import DEFAULT_POLICY, digest
from quant_core.radar_runtime import radar_state_path
from quant_transport.clock import TIMING_MODEL, Sample
from quant_transport.layer2 import (
    ACCOUNT,
    APPROVAL_FILENAME,
    APPROVAL_SCHEMA,
    BALANCE,
    CA_FILENAME,
    CREDENTIAL_FILENAME,
    FETCH_ORDER,
    OFFLINE_MODE,
    POSITION_RISK,
    READ_ONLY_ROUTES,
    Layer2Policy,
    Layer2Transport,
    SyntheticCredentials,
)
from quant_transport.layer2_store import Layer2Store
from quant_transport.routes import HOST, SYMBOLS, TIME, SourceBlocked

field_fixture = test_s5_radar_runtime.field_fixture
pki = test_runtime.pki

REPO = Path(__file__).resolve().parents[2]
KEY = "fixture_public_vector_001"
SECRET = "fixture_secret_vector_001"
UID_MARKER = "fixture-account-uid-748264"
EMAIL_MARKER = "synthetic-748264@example.invalid"
VECTOR_SIG = "b153ce98f122348525e28b56c27aa88f68e37ffe95ee8ec65c14b6be699b099d"


class Clock:
    def __init__(self, wall=NOW):
        self.wall, self.mono = wall, 100_000

    def sample(self):
        return Sample(self.wall, self.mono)

    def advance(self, ms):
        self.wall += ms
        self.mono += ms


def private_json(path, obj):
    raw = json.dumps(obj, sort_keys=True).encode()
    path.write_bytes(raw)
    path.chmod(0o600)
    return sha256(raw).hexdigest()


def approval_policy(folder, ca, port, clock, *, proxy_port=None, **changes):
    fixture_ca = folder / CA_FILENAME
    fixture_ca.write_bytes(ca.read_bytes())
    fixture_ca.chmod(0o600)
    private_json(folder / CREDENTIAL_FILENAME, {"api_key": KEY, "api_secret": SECRET})
    path = folder / APPROVAL_FILENAME
    profile = {"mode": "DIRECT", "proxy_uri": None}
    if proxy_port is not None:
        profile = {"mode": "EXPLICIT_LOCAL_PROXY", "proxy_uri": f"http://127.0.0.1:{proxy_port}"}
    document = {
        "schema": APPROVAL_SCHEMA, "mode": OFFLINE_MODE, "revoked": False,
        "not_before_ms": clock.wall - 900_000, "expires_ms": clock.wall + 900_000,
        "profile": profile, "fixture_port": port, "ca_sha256": sha256(ca.read_bytes()).hexdigest(),
        "symbols": list(SYMBOLS), "cache_ttl_seconds": 10,
    }
    return Layer2Policy(True, str(path), private_json(path, document | changes))


@contextmanager
def account_venue(leaf, clock, *, status=200, lag=None, malformed=False):
    records, signatures, snis = [], [], []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            parsed = urlsplit(self.path)
            route = parsed.path
            body = {"serverTime": clock.wall}
            valid = self.headers.get("Host") == HOST
            code = 200
            if route == TIME:
                valid = valid and not parsed.query and self.headers.get("X-MBX-APIKEY") is None
                if lag is not None and sum(record[0] == TIME for record in records) == lag:
                    clock.advance(4998)
                    body["serverTime"] = clock.wall
            else:
                query = parse_qsl(parsed.query, strict_parsing=True)
                signed_text, _, supplied = parsed.query.rpartition("&signature=")
                signature = hmac.new(SECRET.encode(), signed_text.encode(), sha256).hexdigest()
                valid = (valid and route in READ_ONLY_ROUTES and self.headers.get("X-MBX-APIKEY") == KEY
                         and [name for name, _ in query] == ["timestamp", "recvWindow", "signature"]
                         and signed_text.startswith(f"timestamp={clock.wall - 1}&recvWindow=")
                         and hmac.compare_digest(signature, supplied))
                # The fixture injects sensitive data into otherwise valid replies.
                # Only synthetic signatures are retained here to test redaction.
                signatures.append(signature)
                private = {"apiKey": KEY, "apiSecret": SECRET, "uid": UID_MARKER,
                           "email": EMAIL_MARKER, "serverSignature": signature, "tradeAction": "fixture"}
                body = {
                    ACCOUNT: {"multiAssetsMargin": False, "totalMarginBalance": "400.0",
                              "totalInitialMargin": "20.000", "availableBalance": "150.500", **private},
                    BALANCE: [{"asset": "USDT", "availableBalance": "150.5", **private}],
                    POSITION_RISK: [
                        {"symbol": "BTCUSDT", "positionSide": "LONG", "positionAmt": "0.0100",
                         "notional": "200.125", **private},
                        {"symbol": "BTCUSDT", "positionSide": "SHORT", "positionAmt": "-0.002",
                         "notional": "-40.025", **private},
                        {"symbol": "ETHUSDT", "positionSide": "BOTH", "positionAmt": "0.1", "notional": "50"},
                        {"symbol": "DOGEUSDT", "positionSide": "BOTH", "positionAmt": "-7", "notional": "-25.1"},
                    ],
                }[route]
                if malformed and route == POSITION_RISK:
                    body[0]["notional"] = SECRET
                code = status if route == ACCOUNT else 200
            records.append((route, valid))
            raw = json.dumps(body, separators=(",", ":")).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Connection", "close")
            self.send_header("Content-Length", str(len(raw)))
            if code == 429:
                self.send_header("Retry-After", "90")
            self.end_headers()
            try:
                self.wfile.write(raw)
            except OSError:
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(*leaf)

    def record_sni(_socket, name, _context):
        snis.append(name)

    context.set_servername_callback(record_sni)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.records, server.signatures, server.snis = records, signatures, snis
    with running(server):
        yield server


def assert_no_secrets(value, signatures=()):
    raw = value if type(value) is bytes else str(value).encode()
    clean = not any(marker.encode() in raw for marker in (KEY, SECRET, UID_MARKER, EMAIL_MARKER, *signatures))
    assert clean


def test_signed_get_vector_and_opaque_values(private_state):
    path = private_state / CREDENTIAL_FILENAME
    private_json(path, {"api_key": KEY, "api_secret": SECRET})
    credentials = SyntheticCredentials.load(str(path))
    signed = credentials.sign(BALANCE, timestamp=1_735_689_600_000)
    query, _, tail = signed._wire.partition(b"&signature=")
    assert query == b"GET /fapi/v2/balance?timestamp=1735689600000&recvWindow=5000"
    valid_signature = hmac.compare_digest(tail.split(b" ", 1)[0], VECTOR_SIG.encode())
    valid_key = b"X-MBX-APIKEY: " + KEY.encode() + b"\r\n" in signed._wire
    assert valid_signature and valid_key
    for value in (credentials, signed):
        assert_no_secrets(repr(value), [VECTOR_SIG])
        with pytest.raises(TypeError):
            json.dumps(value)
        with pytest.raises(TypeError, match="LAYER2_PRIVATE_VALUE"):
            pickle.dumps(value)


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "get", "CONNECT"])
def test_non_get_fails_before_signing(method):
    with pytest.raises(SourceBlocked, match="LAYER2_GET_REQUIRED"):
        SyntheticCredentials(KEY, SECRET).sign(ACCOUNT, method=method, timestamp=NOW)


@pytest.mark.parametrize("route", [
    "/fapi/v1/order", "/fapi/v1/batchOrders", "/fapi/v1/userTrades", "/fapi/v1/leverage",
    "/fapi/v1/marginType", "/fapi/v1/positionMargin", "/fapi/v1/listenKey", "/sapi/v1/asset/transfer",
    "/fapi/v2/balance?recvWindow=6000", "/fapi/v2/account/../order", TIME,
])
def test_not_in_immutable_allowlist(route):
    assert type(READ_ONLY_ROUTES) is frozenset
    assert READ_ONLY_ROUTES == {ACCOUNT, BALANCE, POSITION_RISK}
    with pytest.raises(SourceBlocked, match="LAYER2_ROUTE_FORBIDDEN"):
        SyntheticCredentials(KEY, SECRET).sign(route, timestamp=NOW)


@pytest.mark.parametrize("window", [0, 5001, True, "5000"])
def test_recv_window_bound(window):
    with pytest.raises(SourceBlocked, match="LAYER2_RECV_WINDOW_INVALID"):
        SyntheticCredentials(KEY, SECRET).sign(ACCOUNT, timestamp=NOW, recv_window=window)


@pytest.mark.parametrize("fault", ["mode", "symlink", "git", "parent", "relative", "noncanonical", "hardlink", "bad-json"])
def test_synthetic_credential_path_and_content_fail_closed(private_state, fault):
    path = private_state / CREDENTIAL_FILENAME
    private_json(path, {"api_key": KEY, "api_secret": SECRET})
    original = str(path)
    if fault == "mode":
        path.chmod(0o644)
    elif fault == "symlink":
        real = path.rename(private_state / "fixture-original")
        path.symlink_to(real)
    elif fault == "git":
        (private_state / ".git").touch()
    elif fault == "parent":
        private_state.chmod(0o750)
    elif fault == "relative":
        original = CREDENTIAL_FILENAME
    elif fault == "noncanonical":
        original = f"{private_state}/./{CREDENTIAL_FILENAME}"
    elif fault == "hardlink":
        os.link(path, private_state / "another-fixture")
    else:
        path.write_bytes(('{"' + SECRET + '":0,"' + SECRET + '":1}').encode())
    with pytest.raises(SourceBlocked, match="^LAYER2_CREDENTIALS_UNAVAILABLE$") as caught:
        SyntheticCredentials.load(original)
    assert_no_secrets(caught.value)
    assert caught.value.__cause__ is None and caught.value.__context__ is None


@pytest.mark.parametrize("proxy_mode", [False, True])
def test_direct_and_loopback_connect_normalization_and_cache(private_state, pki, proxy_mode):
    ca, leaves = pki
    clock = Clock()
    with account_venue(leaves["good"], clock) as server:
        port = server.server_address[1]
        with (serve_proxy(port) if proxy_mode else nullcontext()) as proxy:
            policy = approval_policy(private_state, ca, port, clock,
                                     proxy_port=proxy.server_address[1] if proxy else None)
            path = private_state / "account.sqlite"
            provider = ReadOnlyAccountContextProvider(path, policy, clock=clock, boot="fixture-boot")
            assert provider.read().status == "UNAVAILABLE_LOCKED" and not path.exists()
            fresh = provider.refresh()
            assert fresh.status == "FRESH"
            assert fresh.gross_exposure_usdt == "315.25"
            assert fresh.net_exposure_usdt == "185"
            assert fresh.initial_margin_usdt == "20" and fresh.available_margin_usdt == "150.5"
            assert fresh.effective_leverage == "0.788125"
            assert server.records == [(route, True) for route in (TIME, *FETCH_ORDER, TIME)]
            assert server.snis == [HOST] * 5
            if proxy:
                assert len(proxy.records) == 5
                assert all(row.startswith(f"CONNECT 127.0.0.1:{port} HTTP/1.1") for row in proxy.records)
                assert_no_secrets(proxy.records, server.signatures)
    approval = policy.require_approval(clock.wall)
    snapshot = provider.cache.read(approval, clock, "fixture-boot")
    assert [(pos.symbol, pos.gross_exposure_usdt, pos.net_exposure_usdt) for pos in snapshot.positions] == [
        ("BTCUSDT", "240.15", "160.1"), ("ETHUSDT", "50", "50"), ("SOLUSDT", "0", "0"),
    ]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with sqlite3.connect(path) as db:
        rows = db.execute("SELECT * FROM account_snapshot").fetchall()
    assert_no_secrets(rows, server.signatures)
    assert_no_secrets(path.read_bytes(), server.signatures)
    assert_no_secrets(snapshot, server.signatures)
    clock.advance(9999)
    assert provider.read().status == "FRESH"
    clock.advance(1)
    assert provider.read().status == "STALE"
    clock.wall -= 100
    assert provider.read().status == "STALE"
    clock.wall -= 3000
    assert provider.read().status == "UNAVAILABLE_LOCKED"


@pytest.mark.parametrize("lag", [0, 1])
def test_5000_ms_clock_uncertainty_blocks_publication_without_retry(private_state, pki, lag):
    ca, leaves = pki
    clock = Clock()
    assert TIMING_MODEL.max_clock_uncertainty_ms * 2 == 5000
    with account_venue(leaves["good"], clock, lag=lag) as server:
        policy = approval_policy(private_state, ca, server.server_address[1], clock)
        store = Layer2Store(private_state / "account.sqlite")
        transport = Layer2Transport(policy, store, clock=clock, boot="clock-fixture")
        with pytest.raises(SourceBlocked, match="^CLOCK_UNCERTAIN$"), transport.capture():
            pytest.fail("clock-uncertain capture reached the normalizer")
        expected = [TIME] if lag == 0 else [TIME, *FETCH_ORDER, TIME]
        assert [route for route, _ in server.records] == expected
        assert ReadOnlyAccountContextProvider(store.path, policy, clock=clock).read().status == "UNAVAILABLE_LOCKED"


@pytest.mark.parametrize("fault", ["ca-pin", "hostname", "untrusted"])
def test_fixture_tls_requires_exact_pin_and_hostname(private_state, pki, fault):
    ca, leaves = pki
    clock = Clock()
    leaf = leaves[{"ca-pin": "good", "hostname": "wrong", "untrusted": "rogue"}[fault]]
    with account_venue(leaf, clock) as server:
        policy = approval_policy(private_state, ca, server.server_address[1], clock,
                                 **({"ca_sha256": "0" * 64} if fault == "ca-pin" else {}))
        store = Layer2Store(private_state / "account.sqlite")
        code = "CA_BUNDLE_PIN_MISMATCH" if fault == "ca-pin" else "TLS_ERROR"
        with pytest.raises(SourceBlocked, match=code), Layer2Transport(policy, store, clock=clock).capture():
            pytest.fail("unverified endpoint reached the normalizer")
        assert server.records == []


@pytest.mark.parametrize("status", [403, 418, 451, 429])
def test_terminal_status_is_durable_no_retry_and_no_response_leak(private_state, pki, status):
    ca, leaves = pki
    clock = Clock()
    with account_venue(leaves["good"], clock, status=status) as server:
        policy = approval_policy(private_state, ca, server.server_address[1], clock)
        path = private_state / "account.sqlite"
        code = "VENUE_COOLDOWN" if status == 429 else "STICKY_VENUE_STOP"
        for boot in ("fixture-boot", "after-restart"):
            with (
                pytest.raises(SourceBlocked, match=f'^{code}$') as caught,
                Layer2Transport(policy, Layer2Store(path), clock=clock, boot=boot).capture(),
            ):
                pytest.fail("terminal status reached the normalizer")
            assert_no_secrets(caught.value, server.signatures)
        assert server.records == [(TIME, True), (ACCOUNT, True)]
        assert_no_secrets(path.read_bytes(), server.signatures)
        clock.advance(90_000)
        if status == 429:
            # A new attempt after the durable cooldown is still never retried.
            with (
                pytest.raises(SourceBlocked, match=code),
                Layer2Transport(policy, Layer2Store(path), clock=clock, boot='after-restart').capture(),
            ):
                pytest.fail("additional denial reached the normalizer")
            assert len(server.records) == 4
        else:
            assert ReadOnlyAccountContextProvider(path, policy, clock=clock).refresh().status == "UNAVAILABLE_LOCKED"
            assert len(server.records) == 2


def test_cache_tamper_permission_revocation_and_fault_are_locked(private_state, pki):
    ca, leaves = pki
    clock = Clock()
    path = private_state / "account.sqlite"
    with account_venue(leaves["good"], clock) as server:
        policy = approval_policy(private_state, ca, server.server_address[1], clock)
        provider = ReadOnlyAccountContextProvider(path, policy, clock=clock)
        assert provider.refresh().status == "FRESH"
        journal = path.with_name(path.name + "-journal")
        with provider.store.connection(write=True) as db:
            db.execute("UPDATE account_snapshot SET payload='{}'")
            assert stat.S_IMODE(journal.stat().st_mode) == 0o600
        assert provider.read().status == "UNAVAILABLE_LOCKED"
        assert provider.refresh().status == "FRESH"
        path.chmod(0o644)
        assert provider.read().status == "UNAVAILABLE_LOCKED"
        path.chmod(0o600)
        journal.touch(mode=0o644)
        assert provider.read().status == "UNAVAILABLE_LOCKED"
        journal.unlink()
        data = json.loads(Path(policy.approval_path).read_bytes())
        private_json(Path(policy.approval_path), data | {"revoked": True})
        assert provider.read().status == "UNAVAILABLE_LOCKED"
    with account_venue(leaves["good"], clock, malformed=True) as server:
        policy = approval_policy(private_state, ca, server.server_address[1], clock)
        provider = ReadOnlyAccountContextProvider(path, policy, clock=clock)
        assert provider.refresh().status == "UNAVAILABLE_LOCKED"
        with sqlite3.connect(path) as db:
            assert db.execute("SELECT count(*) FROM account_snapshot").fetchone() == (0,)
        assert_no_secrets(path.read_bytes(), server.signatures)


def test_disabled_unapproved_and_live_modes_never_load_credentials(private_state, pki, monkeypatch):
    ca, _ = pki
    clock = Clock()
    path = private_state / "account.sqlite"
    unapproved = approval_policy(private_state, ca, 23001, clock, mode="LIVE")

    def denied(*args):
        pytest.fail("unapproved capture attempted credential or socket access")

    monkeypatch.setattr(SyntheticCredentials, "load", denied)
    monkeypatch.setattr("quant_transport.layer2.socket_to", denied)
    for policy in (Layer2Policy(), Layer2Policy(True), unapproved):
        provider = ReadOnlyAccountContextProvider(path, policy, clock=clock)
        assert provider.read().status == provider.refresh().status == "UNAVAILABLE_LOCKED"
        with (
            pytest.raises(SourceBlocked, match='^LAYER2_NOT_AUTHORIZED$'),
            Layer2Transport(policy, provider.store, clock=clock).capture(),
        ):
            pytest.fail("unapproved capture")
        assert not path.exists()


@pytest.mark.parametrize("setting", ["default", "unauthorized", "authorized"])
def test_radar_runner_reads_only_authorized_cache_and_preserves_card_a(field_fixture, pki, monkeypatch, setting):
    dispatch, _, params = field_fixture
    state = params["state_dir"]
    root = cli.private_state(radar_state_path(state))
    config_path = state / "config.json"
    config = json.loads(config_path.read_bytes()) | {"event_bus": {"enabled": True},
                                                     "event_advisory": {"enabled": True}}
    secret_signatures = []
    if setting == "unauthorized":
        config["layer2"] = {"enabled": True}
    elif setting == "authorized":
        private = state / "synthetic-layer2"
        private.mkdir(mode=0o700)
        ca, leaves = pki
        clock = Clock()
        with account_venue(leaves["good"], clock) as server:
            policy = approval_policy(private, ca, server.server_address[1], clock)
            provider = ReadOnlyAccountContextProvider(root / "account_context.sqlite", policy, clock=clock)
            assert provider.refresh().status == "FRESH"
            config["layer2"] = {"enabled": True, "approval_path": policy.approval_path,
                                "approval_sha256": policy.approval_sha256}
            secret_signatures = server.signatures
        monkeypatch.setattr("quant_transport.clock.SystemClock", lambda: clock)
    config_path.write_text(json.dumps(config))

    def denied(*args, **kwargs):
        pytest.fail("runner attempted credential or socket access")

    monkeypatch.setattr(SyntheticCredentials, "load", denied)
    monkeypatch.setattr("quant_transport.layer2.socket_to", denied)
    preflight = dispatch.load_sibling("preflight_radar")._check_personal_config(
        state, dispatch.STAGE, expected_uid=os.geteuid(), now_ms=NOW,
    )
    assert preflight["status"] == "PASS"
    expected = {"default": None, "unauthorized": "LAYER2_NOT_AUTHORIZED",
                "authorized": "LAYER2_OFFLINE_AUTHORIZED"}[setting]
    assert preflight.get("layer2_status") == expected

    approved = SimpleNamespace(
        config_sha256=sha256(config_path.read_bytes()).hexdigest(),
        approved_destination="fixture-room", release_manifest_sha256="f" * 64, daily_limits=(10, 390, 540),
    )
    monkeypatch.setattr(dispatch, "validate_approval", lambda **_: approved)
    monkeypatch.setattr(dispatch, "_deliver_alerts", lambda *args, **kwargs: [])
    monkeypatch.setattr(cli, "s9_market_publication", lambda state_dir, scan: {
        "attempts": 39, "total_weight": 57, "retry": 0, "publication_sha256": digest([scan, TICK]),
    })
    journal = Journal(state / "decision.sqlite", create=True, policy=DEFAULT_POLICY)

    def persist(tick, regime, scan):
        card = genuine_card(tick, scan=scan)
        with journal.connect(write=True) as db:
            card = journal.publish(db, card, [("PUBLICATION", {
                "status": "NO_SETUP", "evaluated_venue_ms": card["evaluated_ms"],
            })])
        context = radar_response(card, tick, regime=regime)
        write_sidecar(root, card["card_id"], json.dumps(make_envelope(card, context["context"])).encode())
        return card, context

    persist(TICK - MS, "1D_UP|4H_RANGE", 1)
    rendered_a = {}

    def call(*args):
        assert args[:2] == ("quant", "scan")
        card, context = persist(TICK, "1D_DOWN|4H_RANGE", 2)
        rendered_a.update(render_opportunity(build_unified_opportunity_view(card, market_context=context), card))
        return {
            "stage": "S3_PLAN_A", "lane": GENUINE, "retry": 0, "attempts": 39, "total_weight": 57,
            "scan": 2, "card_ids": [card["card_id"]],
            "symbol_errors": {"ETHUSDT": "KLINE_FINALITY", "SOLUSDT": "KLINE_FINALITY"},
            "radar_v2": {"scan": "PUBLISHED", "cards": [{"card_id": card["card_id"]}]},
        }

    result = dispatch.run_recurrence(
        timer_unit_path=params["approval_path"], state_dir=state, expected_uid=os.geteuid(),
        now=datetime.fromtimestamp(NOW / 1000, UTC), call=call, release_verifier=lambda *args: None,
    )
    from quant_agent_bridge.account_context_provider import layer2_account_provider

    assert result["scan"] == "PUBLISHED" and result.get("layer2_status") == expected
    assert result["advisory_publication"]["status"] == "INCOMPLETE"
    assert result["delivery"] == []
    provider = layer2_account_provider(
        root / "account_context.sqlite", Layer2Policy.parse(config.get("layer2", {})), clock=Clock(),
    )
    assert provider.read().status == ("FRESH" if setting == "authorized" else "UNAVAILABLE_LOCKED")
    assert_no_secrets(result, secret_signatures)
    assert_no_secrets((root / "candidate_events.sqlite").read_bytes(), secret_signatures)


def test_runtime_dependency_and_frozen_kernel_pins():
    for package in ("quant_core", "quant_agent_bridge"):
        for path in (REPO / "packages" / package / "src" / package).rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_bytes())):
                if isinstance(node, ast.Import):
                    assert all(alias.name.split(".")[0] != "quant_research" for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    assert (node.module or "").split(".")[0] != "quant_research"
    kernels = REPO / "packages/quant_core/src/quant_core"
    for filename, pin in (FROZEN_B2_KERNEL_SHA256 | {
        "strategy_b2_adapter.py": "d5cbcea63044c119bcf98b70596167caaa5299c5075c15b5438a2cbba9aeaf8d",
    }).items():
        assert sha256((kernels / filename).read_bytes()).hexdigest() == pin
    assert sha256((REPO / "packages/quant_transport/src/quant_transport/clock.py").read_bytes()).hexdigest() == FROZEN_CLOCK_SHA256
    plugin = REPO / "packages/quant_agent_bridge/hermes_assets/plugins/quant-s5/__init__.py"
    assert sha256(plugin.read_bytes()).hexdigest() == "74263e758920937277be7e3b69b7119024492948d58b27c6f830dbb9321f19ef"


def test_non_approval_filename_is_denied_before_read(private_state, monkeypatch):
    path = private_state / "feishu.json"
    pin = private_json(path, {"synthetic": True})

    def deny_read(*args, **kwargs):
        pytest.fail("non-approval path opened")

    monkeypatch.setattr("quant_transport.layer2.protected_file", deny_read)
    policy = Layer2Policy(True, str(path), pin)
    assert policy.status(NOW) == "LAYER2_NOT_AUTHORIZED"
