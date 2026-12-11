from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_v15_client05_sol import GATEWAY_KEY, _buttons, _text
from test_v15_v6_integrated_terminal import NOW, SENDER, SIGNING_KEY
from test_v15_v6_signed_gateway_route import _setup
from test_v15_v6_signed_gateway_route import interaction as signed_route_interaction
from test_w2_p0_daily_use_hardening import OTHER

from quant_agent_bridge._primitives import BridgeError
from quant_agent_bridge.feishu_environment import (
    bind_actions,
    overview_binding,
)
from quant_agent_bridge.feishu_interaction import (
    EnvironmentFeishuGatewayIngress,
    FeishuEnvironmentRouter,
)
from quant_agent_bridge.feishu_unified_ingress import validate_callback
from quant_agent_bridge.feishu_unified_ipc import json_bytes
from quant_agent_bridge.feishu_unified_pairing import SandboxPairing
from quant_agent_bridge.hermes_adapter import HOME_CHAT, FeishuOrigin

APP = "cli_u1_fixture"
MESSAGE = "om_fixture"
RELAY = Path(__file__).resolve().parents[2] / "infrastructure/feishu-relay"


@pytest.fixture
def interaction(private_state):
    return signed_route_interaction.__wrapped__(private_state)


@pytest.fixture
def callbacks(private_state, interaction):
    view, _, _, client, _, clock = _setup(private_state, interaction)
    client.environment_id = "sandbox"

    def card_allowed(origin, _value):
        return client._summary_anchor(origin)

    gateway = EnvironmentFeishuGatewayIngress(
        interaction, nonce_store=private_state / "unified_nonces.sqlite",
        gateway_key=GATEWAY_KEY, action_key=SIGNING_KEY, home_chat_id=HOME_CHAT,
        clock_ms=lambda: clock[0], client05=client,
        unified_audience=(APP, SENDER, card_allowed),
    )
    router = FeishuEnvironmentRouter(
        gateways={"sandbox": gateway}, gateway_keys={"sandbox": GATEWAY_KEY},
        enabled={"sandbox": True}, clock_ms=lambda: clock[0],
    )
    binder = bind_actions(
        "overview", overview_binding(view), chat_id=HOME_CHAT, sender_open_id=SENDER,
        signing_key=SIGNING_KEY, environment_id="sandbox", expected_chat_id=HOME_CHAT,
    )
    document = {
        "schema": "2.0",
        "header": {
            "app_id": APP, "event_type": "card.action.trigger", "event_id": "evt_u1_fixture",
            "create_time": str(NOW),
        },
        "event": {
            "operator": {"open_id": SENDER},
            "context": {"open_chat_id": HOME_CHAT, "open_message_id": MESSAGE},
            "action": {"value": binder("center")},
        },
    }
    return router, gateway, document, binder


def test_real_v6_inline_navigation_and_retry(callbacks):
    router, _, doc, _ = callbacks
    body = json_bytes(doc)
    assert validate_callback(body) == doc
    response = router.handle(body)
    assert set(response) == {"card"} and response["card"]["type"] == "raw"
    assert "机会中心" in _text(response["card"]["data"])
    with pytest.raises(BridgeError, match="FEISHU_GATEWAY_REPLAY"):
        router.handle(body)

    doc["header"]["event_id"] += "_journal"
    doc["event"]["action"]["value"] = _buttons(response["card"]["data"])["journal"]
    assert "决策日志" in _text(router.handle(json_bytes(doc))["card"]["data"])


@pytest.mark.parametrize(("subject", "key", "replacement", "code"), [
    ("header", "app_id", "cli_other", "FEISHU_UNIFIED_AUDIENCE"),
    ("header", "create_time", "1500000000000", "FEISHU_UNIFIED_EVENT_TIME_WINDOW"),
    ("operator", "open_id", OTHER, "FEISHU_UNIFIED_AUDIENCE"),
    ("context", "open_chat_id", "oc_wrong", "HERMES_ORIGIN_UNAUTHORIZED"),
    ("context", "open_message_id", "om_wrong", "FEISHU_UNIFIED_ORIGINAL_CARD"),
    ("value", "quant_environment", "production", "FEISHU_ENVIRONMENT_DEFAULT_OFF"),
    ("value", "quant_environment", "invalid", "FEISHU_ENVIRONMENT_REQUIRED"),
    ("value", "action_id", "b" * 64, "FEISHU_UNIFIED_ACTION"),
    ("value", "action", "track", "FEISHU_UNIFIED_ACTION"),
])
def test_rejected_audience_or_tamper_does_not_consume_nonce(callbacks, subject, key, replacement, code):
    router, _, doc, _ = callbacks
    mutated = copy.deepcopy(doc)
    fields = {"header": mutated["header"], **mutated["event"],
              "value": mutated["event"]["action"]["value"]}
    fields[subject][key] = replacement
    raw = json_bytes(mutated)
    validate_callback(raw)
    with pytest.raises(BridgeError, match=code):
        router.handle(raw)
    assert "card" in router.handle(json_bytes(doc))


@pytest.mark.parametrize("field", ["quant_environment", "action_id", "card_format"])
def test_missing_reservation_fields_are_invalid_at_local_endpoint(callbacks, field):
    _, _, doc, _ = callbacks
    del doc["event"]["action"]["value"][field]
    with pytest.raises(ValueError, match="FEISHU_UNIFIED_SCHEMA"):
        validate_callback(json_bytes(doc))


def test_reject_duplicate_fields_and_other_namespace(callbacks):
    router, _, doc, _ = callbacks
    raw = json_bytes(doc)
    with pytest.raises(ValueError, match="DUPLICATE_JSON_KEY"):
        validate_callback(raw.replace(b'"schema":', b'"schema":"2.0","schema":'))
    doc["event"]["action"]["value"]["card_format"] = "FOREIGN"
    with pytest.raises(BridgeError, match="FEISHU_ENVIRONMENT_REQUIRED"):
        router.handle(json_bytes(doc))


def test_gateway_envelope_requires_signature(callbacks):
    _, gateway, doc, _ = callbacks
    with pytest.raises(BridgeError, match="FEISHU_GATEWAY_SIGNATURE_INVALID"):
        gateway.handle(json_bytes(doc), timestamp=str(NOW), nonce="forged_gateway_nonce",
                       signature="0" * 64)


def test_no_executable_trade_route_or_model_backend(callbacks):
    router, gateway, doc, binder = callbacks
    client = gateway.client05
    assert client.candidate_backend is client.market_backend is client.update_transport is None
    assert gateway.allow_trade_callbacks is False
    doc["event"]["action"]["value"] = binder("market_ai")
    assert "card" in router.handle(json_bytes(doc))
    doc["header"]["event_id"] += "_trade"
    doc["event"]["action"]["value"] = {"card_type": "TRADE_CONFIRMATION_CARD"}
    with pytest.raises(ValueError, match="FEISHU_UNIFIED_SCHEMA"):
        validate_callback(json_bytes(doc))


@pytest.mark.parametrize("enabled, sandbox, production, expected", [
    (False, False, {"enabled": False}, 0),
    (True, False, None, 0),
    (True, True, {"enabled": True}, 2),
    (True, False, {"enabled": False, "credential": "unused"}, 2),
    (True, True, {"enabled": 0}, 2),
])
def test_runtime_default_off_or_no_production_credentials(
    monkeypatch, tmp_path, enabled, sandbox, production, expected
):
    monkeypatch.syspath_prepend(str(RELAY))
    from run_feishu_gateway import main

    envs = {"sandbox": {"enabled": sandbox}}
    if production is not None:
        envs["production"] = production
    config = tmp_path / "config.json"
    config.write_bytes(json_bytes({
        "schema": "QUANT_FEISHU_UNIFIED_INGRESS_V1", "enabled": enabled,
        "app_id": APP, "environments": envs,
    }))
    config.chmod(0o600)
    sock = tmp_path / "no-socket"
    assert main(["--profile", "production", "--transport", "ipc", "--config", str(config), "--socket", str(sock)]) == expected
    assert not sock.exists()


def test_sandbox_wiring_signed_keys_state_and_revocation(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(RELAY))
    import run_feishu_gateway

    config = json.loads((RELAY / "unified.example.json").read_bytes())
    config.update(enabled=True, app_id=APP)
    state, source = tmp_path / "sandbox", tmp_path / "snapshot"
    source.mkdir()
    policy = tmp_path / "policy"
    policy.write_bytes(json_bytes({SENDER: {"role": "OWNER"}}))
    policy.chmod(0o600)
    config["environments"]["sandbox"].update(
        enabled=True, state=str(state), source_market_state=str(source), pairing_policy=str(policy),
        recipient_open_id=SENDER, home_chat_id=HOME_CHAT,
    )
    config_path = tmp_path / "config.json"
    config_path.write_bytes(json_bytes(config))
    config_path.chmod(0o600)
    key_dir = tmp_path / "credentials"
    key_dir.mkdir(mode=0o700)
    calls = []
    real_read = run_feishu_gateway._read_credential

    def read_key(directory, name):
        calls.append(name)
        return real_read(directory, name)

    monkeypatch.setattr(run_feishu_gateway, "_read_credential", read_key)
    real_product_facade = run_feishu_gateway.product_facade
    product_facade_spy = Mock(wraps=real_product_facade)
    monkeypatch.setattr(run_feishu_gateway, "product_facade", product_facade_spy)
    for name, key in (("gateway", GATEWAY_KEY), ("action", SIGNING_KEY)):
        path = key_dir / f"quant-feishu-sandbox-{name}-key"
        path.write_bytes(key)
        path.chmod(0o400)

    def serve(path, router):
        assert path == tmp_path / "sandbox.sock"
        assert router._enabled == {"sandbox": True}
        gateway = router._gateways["sandbox"]
        assert gateway.nonce_store.parent == state
        assert gateway.interaction.facade.state == state
        assert gateway._gateway_key != gateway._action_key
        assert gateway._unified_audience[:2] == (APP, SENDER)
        assert gateway.client05.authorized()
        config_path.write_bytes(json_bytes(config | {"enabled": False}))
        assert not gateway.client05.authorized()

    monkeypatch.setattr(run_feishu_gateway, "serve", serve)
    assert run_feishu_gateway.main([
        "--profile", "sandbox", "--transport", "ipc", "--config", str(config_path), "--socket", str(tmp_path / "sandbox.sock"),
        "--credentials-dir", str(key_dir),
    ]) == 0
    assert calls == ["quant-feishu-sandbox-gateway-key", "quant-feishu-sandbox-action-key"]
    product_facade_spy.assert_called_once_with(source)
    assert list(source.iterdir()) == []
    alias = tmp_path / "alias"
    alias.symlink_to(source, target_is_directory=True)
    config["environments"]["sandbox"]["state"] = str(alias / "nested")
    config_path.write_bytes(json_bytes(config))
    assert run_feishu_gateway.main([
        "--profile", "sandbox", "--transport", "ipc", "--config", str(config_path), "--socket", str(tmp_path / "sandbox.sock"),
        "--credentials-dir", str(key_dir),
    ]) == 2
    assert not (source / "nested").exists()
    assert len(calls) == 2


def _pairing(**changes):
    return SandboxPairing(**({
        "app_id": APP, "chat_id": HOME_CHAT, "operator_open_id": SENDER,
        "verified_chat_type": "p2p",
    } | changes))


def test_pairing_requires_provider_anchor_and_consumes_once():
    pairing = _pairing()
    origin = FeishuOrigin(SENDER, HOME_CHAT, MESSAGE, NOW)
    value = pairing.challenge()
    with pytest.raises(BridgeError, match="FEISHU_UNIFIED_PAIRING_REJECTED"):
        pairing.consume(app_id=APP, origin=origin, value=value)
    pairing.bind_acknowledged_message(MESSAGE)
    assert pairing.consume(app_id=APP, origin=origin, value=value) == SENDER
    with pytest.raises(BridgeError, match="FEISHU_UNIFIED_PAIRING_REJECTED"):
        pairing.consume(app_id=APP, origin=origin, value=value)


@pytest.mark.parametrize("kind", ["group", "unknown", None])
def test_pairing_requires_verified_p2p(kind):
    with pytest.raises(BridgeError, match="FEISHU_UNIFIED_PAIRING_TARGET"):
        _pairing(verified_chat_type=kind)


@pytest.mark.parametrize(("app", "origin", "updates"), [
    ("cli_wrong", FeishuOrigin(SENDER, HOME_CHAT, MESSAGE, NOW), {}),
    (APP, FeishuOrigin(SENDER, "oc_other", MESSAGE, NOW), {}),
    (APP, FeishuOrigin(OTHER, HOME_CHAT, MESSAGE, NOW), {}),
    (APP, FeishuOrigin(SENDER, HOME_CHAT, "om_unconfirmed", NOW), {}),
    (APP, FeishuOrigin(SENDER, HOME_CHAT, MESSAGE, NOW), {"quant_environment": "production"}),
    (APP, FeishuOrigin(SENDER, HOME_CHAT, MESSAGE, NOW), {"quant_pairing": "wrong"}),
])
def test_pairing_negative_does_not_consume_challenge(app, origin, updates):
    pairing = _pairing()
    pairing.bind_acknowledged_message(MESSAGE)
    value = pairing.challenge()
    with pytest.raises(BridgeError, match="FEISHU_UNIFIED_PAIRING_REJECTED"):
        pairing.consume(app_id=app, origin=origin, value=value | updates)
    assert pairing.consume(app_id=APP, origin=FeishuOrigin(SENDER, HOME_CHAT, MESSAGE, NOW),
                           value=value) == SENDER


def test_pairing_expired_challenge(monkeypatch):
    module = sys.modules[SandboxPairing.__module__]
    clock = [10]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    pairing = _pairing(ttl_seconds=1)
    pairing.bind_acknowledged_message(MESSAGE)
    clock[0] += 1
    with pytest.raises(BridgeError, match="FEISHU_UNIFIED_PAIRING_REJECTED"):
        pairing.consume(app_id=APP, origin=FeishuOrigin(SENDER, HOME_CHAT, MESSAGE, NOW),
                        value=pairing.challenge())


@pytest.mark.parametrize("stamp", [
    str(NOW), NOW, str(NOW // 1000), NOW // 1000,
    str(NOW * 1000 + 987), NOW * 1000 + 123,
    str((NOW + 5000) * 1000), str((NOW - 300000) * 1000),
    str(NOW + 5000), str(NOW - 300000),
])
def test_sdk_timestamp_encodings_and_bounded_clock_skew(callbacks, stamp):
    router, _, doc, _ = callbacks
    doc["header"]["create_time"] = stamp
    raw = json_bytes(doc)
    validate_callback(raw)
    assert "card" in router.handle(raw)
    with pytest.raises(BridgeError, match="FEISHU_GATEWAY_REPLAY"):
        router.handle(raw)


@pytest.mark.parametrize(("stamp", "reason"), [
    (None, "FORMAT"), (True, "FORMAT"), (1.5, "FORMAT"),
    ("+1796710000000", "FORMAT"), ("17967100000", "FORMAT"),
    (str(NOW + 5001), "WINDOW"), (str(NOW - 300001), "WINDOW"),
    (str((NOW + 5001) * 1000), "WINDOW"),
    (str((NOW - 300001) * 1000), "WINDOW"),
    (str(NOW * 1000000), "FORMAT"),
])
def test_sdk_timestamp_rejects_invalid_or_outside_window(callbacks, stamp, reason):
    router, _, doc, _ = callbacks
    original = doc["header"]["create_time"]
    doc["header"]["create_time"] = stamp
    with pytest.raises(BridgeError, match="FEISHU_UNIFIED_EVENT_TIME_" + reason):
        router.handle(json_bytes(doc))
    doc["header"]["create_time"] = original
    assert "card" in router.handle(json_bytes(doc))

def test_inspection_returns_to_market_overview(callbacks):
    router, _, doc, binder = callbacks
    doc["event"]["action"]["value"] = binder("inspect", symbol="BTCUSDT")
    inspection = router.handle(json_bytes(doc))["card"]["data"]
    assert "单币检视" in _text(inspection)
    assert "返回市场全景" in _text(inspection)
    doc["header"]["event_id"] += "_return"
    doc["event"]["action"]["value"] = _buttons(inspection)["overview"]
    overview = router.handle(json_bytes(doc))["card"]["data"]
    assert "市场全景" in _text(overview)
    assert {"select", "inspect", "refresh", "center"} <= set(_buttons(overview))


def test_v61_market_module_navigation_and_selection(callbacks):
    router, gateway, doc, binder = callbacks
    def click(value, suffix):
        doc['header']['event_id'] += suffix
        doc['event']['action']['value'] = value
        raw = json_bytes(doc)
        validate_callback(raw)
        return router.handle(raw)['card']['data']
    overview = click(binder('refresh', symbol='HYPEUSDT'), '_overview')
    buttons = _buttons(overview)
    assert {'risk', 'center', 'inspect', 'refresh', 'market_ai'} <= buttons.keys()
    risk = click(buttons['risk'], '_risk')
    assert '风控中心' in _text(risk)
    assert _buttons(risk)['overview']['market_symbol'] == 'HYPEUSDT'
    overview = click(_buttons(risk)['overview'], '_risk_back')
    assert _buttons(overview)['inspect']['symbol'] == 'HYPEUSDT'
    center = click(_buttons(overview)['center'], '_center')
    overview = click(_buttons(center)['overview'], '_center_back')
    assert _buttons(overview)['inspect']['symbol'] == 'HYPEUSDT'
    gateway.client05.enable_v6_terminal = False
    with pytest.raises(BridgeError, match='CLIENT07_CENTER_UNAVAILABLE'):
        click(_buttons(overview)['risk'], '_off')


def test_v62_signed_history_switch_stays_in_inspection(callbacks):
    from dataclasses import replace
    from decimal import Decimal

    from test_v15_client05_sol import _overview, _overview_cards, _payloads

    from quant_agent_bridge.market_summary_view import ClosedPriceHistory

    router, gateway, doc, binder = callbacks
    client = gateway.client05
    captured = client.capture()
    tick = captured.view.tick_ms
    rows = _overview_cards(synthetic=False, time=tick)
    captured = replace(captured, view=_overview(rows, time=tick, synthetic=False), cards=rows, contexts={})
    symbol = "ETHUSDT"
    assert next(r for r in captured.view.rows if r.symbol == symbol).valid_fact
    receipt = captured.cards[symbol]["evaluation_receipt"]
    cut = receipt["bar_cutoff_venue_ms"]
    pub = receipt["source_published_venue_ms"]
    histories = {}
    for frame, width in (("4h", 14400000), ("1h", 3600000), ("15m", 900000)):
        end = cut - cut % width
        histories[frame] = ClosedPriceHistory(cut, pub, tuple(
            (end - width * (31 - i), Decimal(100 + i)) for i in range(32)))
    client.capture = lambda: replace(captured, history_by_symbol={symbol: histories["4h"]},
                                     history_frames_by_symbol={symbol: histories})
    def click(value, suffix):
        doc["header"]["event_id"] += suffix
        doc["event"]["action"]["value"] = value
        raw = json_bytes(doc)
        validate_callback(raw)
        return router.handle(raw)["card"]["data"]

    card = click(binder("inspect", symbol=symbol), "_inspect")
    for frame in ("4h", "1h", "15m", "4h"):
        panel = next(x for x in card["body"]["elements"] if x.get("element_id") == "price_history")
        buttons = [x for x in _payloads(panel) if x.get("tag") == "button"]
        assert len(buttons) == 3
        assert all(b["size"] == "tiny" and b["width"] == "fill" for b in buttons)
        assert sum(b["type"] == "primary_filled" for b in buttons) == 1
        value = next(b["behaviors"][0]["value"] for b in buttons
                     if b["behaviors"][0]["value"]["history_tf"] == frame)
        assert value["symbol"] == symbol and value["surface"] == "inspection"
        card = click(value, "_" + frame)
        assert symbol in card["header"]["title"]["content"]
        panel = next(x for x in card["body"]["elements"] if x.get("element_id") == "price_history")
        assert panel["expanded"]
        assert ("15m" if frame == "15m" else frame.upper()) + " 收盘价走势" in str(panel)
        assert len(next(x["chart_spec"]["data"]["values"] for x in _payloads(panel)
                        if x.get("tag") == "chart")) == 32
    bad = dict(value, history_tf="1d")
    with pytest.raises(BridgeError):
        click(bad, "_bad")


def test_v63_semantic_navigation_brain_and_center_aligned_controls(callbacks, monkeypatch):
    from test_v15_client05_premium import _assert_native
    from test_v15_client05_sol import _payloads

    from quant_agent_bridge import v6_ui as ui

    brain = "img_v2_00000000-0000-4000-8000-000000000003"
    monkeypatch.setenv("QUANT_FEISHU_BRAIN_IMAGE_KEY", brain)
    white_brain = "img_v2_00000000-0000-4000-8000-000000000006"
    monkeypatch.setenv("QUANT_FEISHU_BRAIN_WHITE_IMAGE_KEY", white_brain)
    router, _, doc, binder = callbacks

    def click(value, suffix):
        doc["header"]["event_id"] += suffix
        doc["event"]["action"]["value"] = value
        result = router.handle(json_bytes(doc))["card"]["data"]
        _assert_native(result)
        return result

    def controls(card):
        return {n["behaviors"][0]["value"]["action"]: n for n in _payloads(card)
                if n.get("tag") == "button" and n.get("behaviors")}

    overview = click(binder("refresh", symbol="BTCUSDT"), "_nav")
    btn = controls(overview)
    assert btn["inspect"]["size"] == btn["refresh"]["size"] == "small"
    assert btn["inspect"]["icon"]["token"] == ui.semantic_icon("inspect")["token"]
    assert btn["market_ai"]["icon"] == {"tag": "custom_icon", "img_key": brain}
    assert btn["center"]["icon"]["color"] == ui.color_token("primary")
    assert btn["risk"]["icon"]["color"] == ui.color_token("warn")
    picker_row = next(row for row in overview["body"]["elements"] if row.get("tag") == "column_set"
                      and any(c["elements"][0].get("tag") == "select_static" for c in row["columns"]))
    assert [c["weight"] for c in picker_row["columns"]] == [1, 1]
    assert all(c["vertical_align"] == "center" for c in picker_row["columns"])
    inspection = click(_buttons(overview)["inspect"], "_inspection")
    btn = controls(inspection)
    assert btn["inspection_ai"]["icon"] == {"tag": "custom_icon", "img_key": white_brain}
    assert btn["inspection_ai"]["type"] == "primary_filled"
    assert btn["overview"]["icon"]["color"] == ui.color_token("secondary")
    overview = click(_buttons(inspection)["overview"], "_return")
    risk = click(_buttons(overview)["risk"], "_risk")
    assert controls(risk)["center"]["icon"]["color"] == ui.color_token("primary")
    assert controls(risk)["overview"]["icon"]["color"] == ui.color_token("secondary")


def test_v64_refresh_and_switch_share_public_capture(callbacks):
    from quant_agent_bridge.market_capture import MarketSnapshotCache

    router, gateway, doc, binder = callbacks
    client = gateway.client05
    load = client.capture
    calls = []
    def counted():
        calls.append(True)
        return load()
    client.capture = MarketSnapshotCache(counted, lambda: "fixture-publication")

    def click(value, suffix, option=None):
        doc["header"]["event_id"] += suffix
        doc["event"]["action"] = {"value": value}
        if option is not None:
            doc["event"]["action"]["option"] = option
        return router.handle(json_bytes(doc))["card"]["data"]

    overview = click(binder("refresh", symbol="BTCUSDT"), "_refresh")
    assert len(calls) == 1
    overview = click(_buttons(overview)["select"], "_select", option="ETHUSDT")
    inspection = click(_buttons(overview)["inspect"], "_inspect")
    assert "ETHUSDT" in inspection["header"]["title"]["content"]
    assert len(calls) == 1
    inspection = click(_buttons(inspection)["refresh"], "_refresh_again")
    assert len(calls) == 2
    overview = click(_buttons(inspection)["overview"], "_return")
    assert len(calls) == 2


def test_v66_event_age_telemetry_normalizes_units():
    from quant_agent_bridge.feishu_unified_ingress import _event_age_ms

    for stamp in (str(NOW), NOW, str(NOW * 1000 + 987), NOW * 1000 + 123):
        assert _event_age_ms(stamp, NOW + 123) == 123
    for stamp in (str(NOW // 1000), NOW // 1000):
        assert _event_age_ms(stamp, NOW + 123) == NOW % 1000 + 123
    assert _event_age_ms("invalid", NOW) is None
    assert _event_age_ms(True, NOW) is None


@pytest.mark.parametrize(("code", "logged_code"), [
    ("SCOPE_INSIDE_GIT_CHECKOUT", "SCOPE_INSIDE_GIT_CHECKOUT"),
    ("unsafe\ncredential=fixture-secret", "INVALID_CODE"),
])
def test_ingress_logs_only_sanitized_source_blocked_code(monkeypatch, caplog, code, logged_code):
    from quant_agent_bridge import feishu_unified_ingress as ingress
    from quant_agent_bridge.feishu_unified_ipc import EXPIRY, failure_response, response_bytes
    from quant_transport.routes import SourceBlocked

    connection = object()
    body = b"fixture-payload-that-must-stay-out-of-logs"
    packet = EXPIRY.pack((1 << 63) - 1) + body
    router = Mock()
    router.handle.side_effect = SourceBlocked(code, "fixture-detail-that-must-stay-out-of-logs")
    monkeypatch.setattr(ingress, "receive_packet", Mock(return_value=packet))
    monkeypatch.setattr(ingress, "validate_callback", Mock())
    monkeypatch.setattr(ingress, "check_peer", Mock())
    monkeypatch.setattr(ingress, "set_deadline", Mock())
    send = Mock()
    monkeypatch.setattr(ingress, "send_packet", send)

    ingress.serve_connection(connection, router)

    assert caplog.messages == [f"callback_rejected reason=SourceBlocked code={logged_code}"]
    router.handle.assert_called_once_with(body)
    send.assert_called_once_with(connection, response_bytes(failure_response()))
