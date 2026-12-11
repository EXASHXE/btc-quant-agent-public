"""G2 regressions using synthetic accounts and loopback gateways."""

import hashlib
import hmac
import http.client
import importlib.util
import json
import ssl
import sys
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import test_runtime
import test_w2_p0_daily_use_hardening
from _phase02_helpers import NOW, _open_orders_venue
from loopback import running
from test_i3_layer2_readonly_account import Clock, approval_policy, private_json
from test_w2_p0_daily_use_hardening import OTHER, SENDER, SIGNING_KEY
from test_w2c_multi_strategy_shadow import _trend_inputs

from quant_agent_bridge._primitives import BridgeError
from quant_agent_bridge.context_reader import read_card_context
from quant_agent_bridge.facade import AgentFacade
from quant_agent_bridge.feishu_environment import bind_actions, review_action_id
from quant_agent_bridge.feishu_interaction import FeishuGatewayIngress
from quant_agent_bridge.hermes_adapter import HOME_CHAT
from quant_agent_bridge.outbox import DeliveryKey, Outbox
from quant_agent_bridge.read_projection import PrivateReadProjectionV1
from quant_agent_bridge.v6_cards import render_opportunity
from quant_agent_bridge.v6_opportunity_view import build_unified_opportunity_view
from quant_core import cli
from quant_core.market_context.contracts import SYMBOL_BASE_ASSET
from quant_core.model import digest
from quant_core.radar_runtime import radar_state_path
from quant_core.reader import CoreJournalReader
from quant_core.regime_router import RegimeRouter
from quant_core.strategy_b2_adapter import B2_STRATEGY_SPEC, B2_SYMBOLS
from quant_core.strategy_catalog import DEFAULT_STRATEGY_CATALOG
from quant_transport import layer2
from quant_transport.routes import DAILY_USE_SYMBOLS, MAX_SYMBOLS, PLAN_REQUEST_LIMIT, SYMBOLS, TIME
from quant_transport.scope import default_personal_config
from quant_transport.transport_v3 import pinned_context

interaction = test_w2_p0_daily_use_hardening.interaction
pki = test_runtime.pki

INFRA = Path(__file__).resolve().parents[2] / "infrastructure/s6-radar"
GATEWAY_KEY = b"synthetic-gateway-key-for-offline-test"
RUN_ID = "run_" + "a" * 32


def load_infra(monkeypatch, name):
    monkeypatch.syspath_prepend(str(INFRA))
    spec = importlib.util.spec_from_file_location(name, INFRA / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


def test_five_symbol_plan_a_context_and_frozen_b2_replay(private_state, monkeypatch):
    cadence = load_infra(monkeypatch, "cadence_policy")
    assert DAILY_USE_SYMBOLS == (*SYMBOLS, "HYPEUSDT", "LINKUSDT")
    assert B2_STRATEGY_SPEC.data_requirements.symbols == B2_SYMBOLS == SYMBOLS
    assert MAX_SYMBOLS == 10 and PLAN_REQUEST_LIMIT == 123
    assert cadence.plan_cost(NOW, 5)["requests"] == 39
    assert cadence.plan_cost(NOW, 5, DAILY_USE_SYMBOLS)["requests"] == 63
    assert {symbol: SYMBOL_BASE_ASSET[symbol] for symbol in DAILY_USE_SYMBOLS[3:]} == {
        "HYPEUSDT": "HYPE", "LINKUSDT": "LINK",
    }
    config = default_personal_config()
    config["symbols"] = list(DAILY_USE_SYMBOLS)
    config["budget"]["max_requests"] = config["budget"]["rolling_60s"]["requests"] = 63
    private_json(private_state / "config.json", config)
    result = cli.scan(cli.parser().parse_args(["scan", "--state", str(private_state), "--radar-v2"]))
    assert result["attempts"] == 63
    reader = CoreJournalReader(private_state / "decision.sqlite")
    cards = {card["symbol"]: card for card in reader.cards()}
    assert set(cards) == set(DAILY_USE_SYMBOLS)
    for symbol in B2_SYMBOLS:
        assert cli.replay(private_state, reader, cards[symbol]["card_id"], symbol)["status"] == "REPLAY_MATCH"
    for symbol in DAILY_USE_SYMBOLS[3:]:
        query = read_card_context(radar_state_path(private_state), cards[symbol], card_lane="SYNTHETIC")
        assert query["context"]["symbol"] == symbol
        assert AgentFacade(private_state).latest_cards(symbol)[0]["card_id"] == cards[symbol]["card_id"]
        original = _trend_inputs()
        shadow = replace(
            original, symbol=symbol,
            bars={frame: tuple(replace(bar, symbol=symbol) for bar in rows) for frame, rows in original.bars.items()},
            oi=tuple(replace(row, symbol=symbol, base_asset=SYMBOL_BASE_ASSET[symbol]) for row in original.oi),
            funding=tuple(replace(row, symbol=symbol) for row in original.funding),
        )
        route = RegimeRouter().route(shadow)
        assert route.strategy_id == "TREND_PULLBACK_SHADOW_V1"
        strategy = DEFAULT_STRATEGY_CATALOG.get(route.strategy_id, "1").instantiate()
        assert symbol in strategy.spec.data_requirements.symbols
        assert strategy.evaluate_cycle(shadow).market_status == "WATCH"


def test_signed_feishu_gateway_over_https_and_outbox_recovery(
    private_state, monkeypatch, interaction, write_card, feishu_test_certs,
):
    episode_id = digest(["g2-episode"])
    episode = {"episode_id": episode_id, "group_id": digest(["g2-group"]),
               "symbol": "BTCUSDT", "expires_at_ms": NOW + 60_000}
    card = write_card(episode=episode, stamp=NOW - 1000)
    view = build_unified_opportunity_view(card)
    binder = bind_actions("candidate", card["card_id"], chat_id=HOME_CHAT, sender_open_id=SENDER,
                          signing_key=SIGNING_KEY, symbol=card["symbol"])
    rendered = render_opportunity(view, card, action=binder)
    # The gateway keeps supporting signed Hermes text events alongside native callback routing.
    payload = {"action": "track", "card_id": card["card_id"], "episode_id": episode_id}
    track = payload | {"action_id": review_action_id(
        payload, chat_id=HOME_CHAT, sender_open_id=SENDER, signing_key=SIGNING_KEY,
    )}
    projection = PrivateReadProjectionV1(
        authorized_recipient=SENDER, account_cache_path=private_state / "account.sqlite",
        exchange_history_path=private_state / "exchange.sqlite", manual_journal_path=private_state / "manual.sqlite",
        watchlist_path=interaction.watchlist.path, scorecard_path=private_state / "score.sqlite",
        trade_memory_path=interaction.memory.path,
    )
    interaction.private_projection = projection
    ingress = FeishuGatewayIngress(interaction, nonce_store=private_state / "nonces.sqlite",
                                   gateway_key=GATEWAY_KEY, action_key=SIGNING_KEY, clock_ms=lambda: NOW)
    cert, key = feishu_test_certs
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    client_tls = ssl.create_default_context(cafile=str(cert))

    def text_event(request, *, sender=SENDER, timestamp=NOW, message="om_text"):
        return {
            "schema": "2.0", "header": {"event_type": "im.message.receive_v1"},
            "event": {"sender": {"sender_type": "user", "sender_id": {"open_id": sender}},
                      "message": {"chat_id": HOME_CHAT, "message_id": message, "message_type": "text",
                                  "create_time": str(timestamp), "content": json.dumps({
                                      "text": "QUANT " + json.dumps(request),
                                  })}},
        }

    callback = {
        "schema": "2.0", "header": {"event_type": "card.action.trigger", "create_time": str(NOW - 10)},
        "event": {"operator": {"open_id": SENDER}, "action": {"value": track},
                  "context": {"open_chat_id": HOME_CHAT, "open_message_id": "om_card"}},
    }
    signature_headers = ("X-Quant-Timestamp", "X-Quant-Nonce", "X-Quant-Signature")

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            try:
                timestamp, nonce, signature = (self.headers[name] for name in signature_headers)
                body = self.rfile.read(int(self.headers["Content-Length"]))
                result = ingress.handle(body, timestamp=timestamp, nonce=nonce, signature=signature)
            except BridgeError as exc:
                status = 409 if exc.code == "FEISHU_GATEWAY_REPLAY" else 403
                result = {"error": exc.code}
            else:
                status = 200
            output = json.dumps(result).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(output)))
            self.end_headers()
            self.wfile.write(output)

    https = HTTPServer(("127.0.0.1", 0), Handler)
    https.socket = tls.wrap_socket(https.socket, server_side=True)
    with running(https) as server:
        def post(document, number, *, bad=False, timestamp=NOW):
            body = json.dumps(document).encode()
            nonce = f"synthetic-nonce-{number}"
            signed = f"QUANT_FEISHU_GATEWAY_V1\n{timestamp}\n{nonce}\n".encode() + body
            signature = "0" * 64 if bad else hmac.digest(GATEWAY_KEY, signed, "sha256").hex()
            headers = dict(zip(signature_headers, (str(timestamp), nonce, signature), strict=True))
            connection = http.client.HTTPSConnection("127.0.0.1", server.server_port, context=client_tls, timeout=3)
            try:
                connection.request("POST", "/callback", body, headers | {"Content-Type": "application/json"})
                with connection.getresponse() as reply:
                    return reply.status, json.loads(reply.read())
            finally:
                connection.close()

        assert post(callback, 1, bad=True)[0] == 403
        assert post(callback, 1, timestamp=NOW - 600_000)[0] == 403
        status, first = post(callback, 1)
        assert status == 200 and first["data"]["state"] == "WATCH"
        assert post(callback, 1)[0] == 409
        assert post(callback, 2) == (200, first)
        skip = text_event({"action": "skip", "episode_id": episode_id}, timestamp=NOW - 5)
        assert post(skip, 3)[1]["data"]["state"] == "SKIP"
        intend = text_event({"action": "intended_action", "episode_id": episode_id}, message="om_intend")
        assert post(intend, 4)[1]["data"]["state"] == "INTENDED_ACTION"
        journal = text_event({
            "action": "manual_journal", "event_kind": "TRADE_OPEN", "journal_entry_id": "g2_trade",
            "symbol": "BTCUSDT", "direction": "LONG", "values": {"entry_price": "97"},
        }, message="om_journal")
        status, receipt = post(journal, 7)
        assert status == 200 and receipt["data"]["exchange_fill_status"] == "UNVERIFIED"
        assert post(journal, 8) == (200, receipt)
        assert len(interaction.journal.list_events()) == 1
        private = {"action": "private_query", "episode_id": episode_id, "symbol": "BTCUSDT"}
        assert post(text_event(private, sender=OTHER), 5)[0] == 403
        status, result = post(text_event(private), 6)
        assert status == 200 and result["visibility"] == "PRIVATE_RECIPIENT_ONLY"
        assert result["recipient_open_id"] == SENDER and result["data"]["schema"] == "PRIVATE_READ_PROJECTION_V1"

    delivery = DeliveryKey(card["card_id"], "fixture-destination", digest(rendered))
    box = Outbox(private_state)
    assert box.delivery_state(delivery) == "NOT_SENT"
    assert box.mark_ready(delivery) is None and box.delivery_state(delivery) == "READY"
    assert box.claim(delivery) is None
    restarted = Outbox(private_state)
    assert restarted.delivery_state(delivery) == "AMBIGUOUS"
    assert restarted.claim(delivery)["status"] == "UNKNOWN_DELIVERY"
    assert restarted.acknowledge_reconciled(delivery, "om_fixture_ack")["status"] == "SENT"
    assert box.delivery_state(delivery) == "SENT"


@pytest.mark.parametrize("orders_granted", [True, False])
def test_guardian_independent_rest_cadence(private_state, pki, monkeypatch, orders_granted):
    runner = load_infra(monkeypatch, "run_guardian")
    assert runner.run_guardian() == {"status": "GUARDIAN_DEFAULT_OFF"}
    timer = (INFRA / "quant-s6-guardian.timer.in").read_text()
    assert f"OnCalendar={load_infra(monkeypatch, 'cadence_policy').GUARDIAN_CALENDAR}" in timer
    assert not list(private_state.iterdir())
    ca, leaves = pki
    clock = Clock()
    if runner.guardian_tick(clock.wall) is None:
        clock.wall = clock.wall // 60_000 * 60_000 + 5000
    account = {
        layer2.ACCOUNT: {"multiAssetsMargin": False, "totalMarginBalance": "10000",
                         "totalInitialMargin": "20", "availableBalance": "9980"},
        layer2.BALANCE: [{"asset": "USDT", "availableBalance": "9980"}],
        layer2.POSITION_RISK: [
            {"symbol": symbol, "positionSide": "BOTH", "positionAmt": "2", "notional": "200",
             "entryPrice": "100", "markPrice": "100", "liquidationPrice": "96", "unRealizedProfit": "0"}
            for symbol in ("HYPEUSDT", "LINKUSDT", "DOGEUSDT")
        ],
    }
    order_routes = layer2.OPEN_ORDER_FETCH_ORDER if orders_granted else ()
    alerts = []

    def sink(alert, *, authorized):
        assert authorized()
        alerts.append(alert)
        return {"alert_id": alert.alert_id, "status": "SENT", "delivery_status": "SENT"}

    with _open_orders_venue(leaves["good"], clock, normal_orders=[], account_responses=account) as (port, calls, _):
        policy = approval_policy(private_state, ca, port, clock, symbols=list(DAILY_USE_SYMBOLS),
                                 allowed_get_routes=[*layer2.FETCH_ORDER, *order_routes])
        options = {"enabled": True, "state": private_state, "policy": policy, "clock": clock, "authorize": lambda: True, "sink": sink}
        report = runner.run_guardian(**options)
        assert runner.run_guardian(**options)["status"] == "ALREADY_PROCESSED"
    assert report["status"] == "GUARDIAN_CHECKED"
    assert calls == [("GET", route, True) for route in (TIME, *layer2.FETCH_ORDER, *order_routes, TIME)]
    by_symbol = {item["symbol"]: item for item in report["guardian"]["evaluated_positions"]}
    assert {symbol for symbol, item in by_symbol.items() if item["is_off_universe"]} == {"DOGEUSDT"}
    assert {item["protection_status"] for item in by_symbol.values()} == {
        "UNPROTECTED" if orders_granted else "PROTECTION_UNKNOWN",
    }
    kinds = {alert.alert_type for alert in alerts}
    assert "LIQUIDATION_PROXIMITY" in kinds
    assert ("MISSING_PROTECTIVE_STOP" in kinds) is orders_granted
    assert all(alert.severity == "CRITICAL" for alert in alerts)


def test_static_ca_bundle_fails_closed(private_state, pki):
    ca, _ = pki
    bundle = private_state / "static-ca.pem"
    raw = ca.read_bytes()
    pin = hashlib.sha256(raw).hexdigest()
    with pytest.raises(ValueError, match="CA_BUNDLE_OPEN_FAILED"):
        pinned_context(bundle, pin, private_ca=True)
    bundle.write_bytes(raw)
    bundle.chmod(0o644)
    with pytest.raises(ValueError, match="CA_BUNDLE_PERMISSIONS"):
        pinned_context(bundle, pin, private_ca=True)
    bundle.chmod(0o600)
    assert pinned_context(bundle, pin, private_ca=True).verify_mode == ssl.CERT_REQUIRED
    with pytest.raises(ValueError, match="CA_BUNDLE_PIN_MISMATCH"):
        pinned_context(bundle, "0" * 64, private_ca=True)
    linked = private_state / "link.pem"
    linked.symlink_to(bundle)
    with pytest.raises(ValueError, match="CA_BUNDLE_OPEN_FAILED"):
        pinned_context(linked, pin, private_ca=True)
    with pytest.raises(ValueError, match="CA_BUNDLE_DEDICATED_PATH_REQUIRED"):
        pinned_context(Path("/etc/ssl/certs/ca-certificates.crt"), pin, private_ca=True)
