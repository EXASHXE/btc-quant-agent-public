"""G2 regressions using synthetic accounts and loopback gateways."""

from dataclasses import replace
import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import json
from pathlib import Path
import ssl
import sys
from threading import Event

import pytest

from quant_agent_bridge.context_reader import read_card_context
from quant_agent_bridge.event_advisory import (
    DELIVERY_LABEL_FALLBACK, EvidenceReferenceV2, FixtureAdvisoryV2Backend, validate_event_advisory_v2,
)
from quant_agent_bridge.event_llm_gate import EventAdvisoryGate
from quant_agent_bridge.facade import AgentFacade
from quant_agent_bridge.feishu_card import render_card, with_review_buttons
from quant_agent_bridge.feishu_interaction import FeishuGatewayIngress
from quant_agent_bridge.hermes_adapter import HOME_CHAT, native_advisory_backend
from quant_agent_bridge.hermes_runs_client import ADVISORY_SESSION, CREDENTIAL_NAME
from quant_agent_bridge.outbox import DeliveryKey, Outbox
from quant_agent_bridge.read_projection import PrivateReadProjectionV1
from quant_core import cli
from quant_core.market_context.contracts import SYMBOL_BASE_ASSET
from quant_core.model import digest
from quant_core.position_guardian import PositionGuardian
from quant_core.regime_router import RegimeRouter
from quant_core.strategy_catalog import DEFAULT_STRATEGY_CATALOG
from quant_core.radar_runtime import radar_state_path
from quant_core.reader import CoreJournalReader
from quant_core.strategy_b2_adapter import B2_STRATEGY_SPEC, B2_SYMBOLS
from quant_transport import layer2
from quant_transport.routes import DAILY_USE_SYMBOLS, MAX_SYMBOLS, PLAN_REQUEST_LIMIT, SYMBOLS, TIME
from quant_transport.scope import default_personal_config
from quant_transport.transport_v3 import pinned_context

from loopback import running
from test_i3_layer2_readonly_account import Clock, approval_policy, private_json
from test_runtime import pki  # noqa: F401
from test_w2_fix_b1_integration import NOW, POLICY, _assessment, _candidate, _publish
from test_w2_p0_daily_use_hardening import OTHER, SENDER, SIGNING_KEY, interaction  # noqa: F401
from test_w2b1_triage_sizing_llm_guardian import _open_orders_venue
from test_w2c_multi_strategy_shadow import _trend_inputs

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


@pytest.mark.parametrize("case", ["verified", "failure", "budget", "timeout", "critical"])
def test_native_hermes_v2_single_loopback_path(private_state, monkeypatch, case):
    calls = []
    stopped = Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, status, document, headers=()):
            raw = json.dumps(document).encode()
            self.send_response(status)
            for key, value in headers:
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            assert self.headers["Authorization"] == "Bearer synthetic-native-token"
            if self.path.endswith("/stop"):
                stopped.set()
                return self.reply(200, {"run_id": RUN_ID})
            assert self.path == "/v1/runs"
            assert self.headers["X-Hermes-Session-Key"] == ADVISORY_SESSION
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert (data["provider"], data["model"]) == ("local-test", "gpt-fixture")
            calls.append(data)
            self.reply(202, {"run_id": RUN_ID, "status": "started", "replayed": False},
                       (("X-Hermes-Session-Key", ADVISORY_SESSION),))

        def do_GET(self):
            assert self.path == "/v1/runs/" + RUN_ID
            state = {"failure": "failed", "timeout": "running"}.get(case, "completed")
            response = {"run_id": RUN_ID, "object": "hermes.run", "status": state}
            if state == "completed":
                prompt = calls[-1]["input"].encode()
                output = FixtureAdvisoryV2Backend().generate(
                    prompt, model_requested="gpt-fixture", max_input_tokens=8192,
                    max_output_tokens=2048, timeout_ms=500,
                ).output.decode()
                response["output"] = output
            self.reply(200, response)

    card, context = _candidate(symbol="HYPEUSDT")
    bus, event = _publish(private_state, "native-g2", card, context)
    key = private_state / CREDENTIAL_NAME
    key.write_text("synthetic-native-token")
    key.chmod(0o600)
    policy = replace(POLICY, model_requested="gpt-fixture", native_provider="local-test",
                     max_input_tokens=128 if case == "budget" else POLICY.max_input_tokens,
                     timeout_ms=300 if case == "timeout" else POLICY.timeout_ms)
    with running(HTTPServer(("127.0.0.1", 0), Handler)) as server:
        monkeypatch.setattr("quant_agent_bridge.hermes_runs_client.PORT", server.server_port)
        gate = EventAdvisoryGate(bus, policy, native_advisory_backend(private_state, policy.native_provider))
        if case == "critical":
            report = PositionGuardian().evaluate(now_ms=NOW, account=None, positions=())
            alert = next(alert for alert in report.alerts if alert.severity == "CRITICAL")
            outcome = gate.run_one_v2(
                clock_ms=lambda: NOW, load_card=lambda _: pytest.fail("Unexpected advisory work"),
                delivery_authorized=True, critical_alert=alert,
            )
            assert outcome["bypass_llm"] and not calls
            return
        outcome = gate.run_one_v2(
            clock_ms=lambda: NOW, load_card=lambda _: (card, context),
            load_context=lambda *_: _assessment(card, context) | {
                "journal_notes": ["uid=private-owner api_secret=synthetic-only hmac=hidden-value"],
            },
        )
        if case == "timeout":
            assert stopped.wait(1)
    assert len(calls) == (0 if case == "budget" else 1)
    if calls:
        prompt = calls[0]["input"]
        for marker in ("private-owner", "synthetic-only", "hidden-value", "available_margin_usdt"):
            assert marker not in prompt
        assert json.loads(prompt)["positions"] == []
    if case == "verified":
        advisory = validate_event_advisory_v2(outcome["advisory"])
        assert advisory.evidence_refs == (EvidenceReferenceV2("CANDIDATE_EVENT", event.event_id),)
        assert advisory.model_executed == "UNKNOWN" and outcome["card_b"]
        assert outcome["provider_usage"]["input_tokens"] == outcome["provider_usage"]["physical_calls"] == "UNKNOWN"
    else:
        assert outcome["reason"] == {
            "failure": "BACKEND_ERROR", "budget": "INPUT_BUDGET", "timeout": "BACKEND_TIMEOUT",
        }[case]
        assert outcome["delivery_label"] == DELIVERY_LABEL_FALLBACK
        assert outcome["card_a"] and outcome["card_b"] is None


def test_signed_feishu_gateway_over_https_and_outbox_recovery(
    private_state, monkeypatch, interaction, write_card, feishu_test_certs,
):
    receiver = load_infra(monkeypatch, "run_feishu_ingress")
    episode_id = digest(["g2-episode"])
    episode = {"episode_id": episode_id, "group_id": digest(["g2-group"]),
               "symbol": "BTCUSDT", "expires_at_ms": NOW + 60_000}
    card = write_card(episode=episode, stamp=NOW - 1000)
    rendered = with_review_buttons(render_card(card), card, chat_id=HOME_CHAT,
                                   sender_open_id=SENDER, signing_key=SIGNING_KEY)
    track = next(button["value"] for button in rendered["elements"][-1]["actions"]
                 if button["value"]["action"] == "track")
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
    with running(receiver.IngressServer(0, ingress=ingress, tls=tls, authorized=lambda: True)) as server:
        def post(document, number, *, bad=False, timestamp=NOW):
            body = json.dumps(document).encode()
            nonce = f"synthetic-nonce-{number}"
            signed = f"QUANT_FEISHU_GATEWAY_V1\n{timestamp}\n{nonce}\n".encode() + body
            signature = "0" * 64 if bad else hmac.digest(GATEWAY_KEY, signed, "sha256").hex()
            headers = dict(zip(receiver.SIG_HEADERS, (str(timestamp), nonce, signature), strict=True))
            connection = http.client.HTTPSConnection("127.0.0.1", server.server_port, context=client_tls, timeout=3)
            try:
                connection.request("POST", receiver.INGRESS_PATH, body, headers | {"Content-Type": "application/json"})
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
        options = dict(enabled=True, state=private_state, policy=policy, clock=clock, authorize=lambda: True, sink=sink)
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
