from __future__ import annotations

import hmac
import json
import time
from types import SimpleNamespace

import pytest
from test_v15_client05_sol import GATEWAY_KEY, _buttons, _text
from test_v15_v6_integrated_terminal import (
    NOW,
    SENDER,
    SIGNING_KEY,
    _fresh_account,
    _overview,
    _overview_cards,
    _pos,
    _qualified_candidate,
)
from test_w2_p0_daily_use_hardening import OTHER
from test_w2_p0_daily_use_hardening import interaction as _interaction_fixture

from quant_agent_bridge._primitives import BridgeError
from quant_agent_bridge.advisory_types import EventAdvisoryPolicy
from quant_agent_bridge.client05_interaction import Client05Interaction
from quant_agent_bridge.feishu_environment import (
    bind_actions,
    overview_binding,
)
from quant_agent_bridge.feishu_interaction import (
    EnvironmentFeishuGatewayIngress,
    FeishuEnvironmentRouter,
    FeishuGatewayIngress,
)
from quant_agent_bridge.guardian_incidents import (
    GuardianIncidentLedger,
    sanitized_account_scope_digest,
)
from quant_agent_bridge.hermes_adapter import HOME_CHAT
from quant_agent_bridge.market_capture import CapturedMarket
from quant_agent_bridge.outbox import SummaryDeliveryKey, SummaryDeliveryOutbox
from quant_core.account_context import OpenOrdersSnapshotV1
from quant_core.monitoring_contracts import utc_timestamp
from quant_core.portfolio_risk import OwnerRiskPolicy
from quant_core.position_guardian import PositionGuardian


@pytest.fixture
def interaction(private_state):
    return _interaction_fixture.__wrapped__(private_state)


def _event(payload, *, stamp, nonce, sender=SENDER, message="om_fixture", option=None):
    raw = json.dumps({
        "schema": "2.0",
        "header": {"event_type": "card.action.trigger", "create_time": str(stamp)},
        "event": {
            "operator": {"open_id": sender},
            "context": {"open_chat_id": HOME_CHAT, "open_message_id": message},
            "action": {"value": payload, "option": option},
        },
    }, ensure_ascii=False, separators=(",", ":")).encode()
    ts = str(stamp)
    signature = hmac.digest(
        GATEWAY_KEY,
        b"QUANT_FEISHU_GATEWAY_V1\n" + ts.encode() + b"\n" + nonce.encode() + b"\n" + raw,
        "sha256",
    ).hex()
    return raw, ts, nonce, signature


def _setup(private_state, interaction, *, enable_v6=True):
    card, context = _qualified_candidate()
    tick = NOW - NOW % 14_400_000
    rows = _overview_cards(synthetic=False, time=tick)
    rows[card["symbol"]] = card
    view = _overview(rows, time=tick, synthetic=False)
    interaction.facade = SimpleNamespace(
        state=private_state,
        latest_cards=lambda symbol=None: [c for c in rows.values() if symbol in (None, c["symbol"])],
        card_detail=lambda cid: next(c for c in rows.values() if c["card_id"] == cid),
        episode_history=lambda eid, *, limit: [card],
    )
    interaction.market_context = lambda card_id: context

    anchor = SummaryDeliveryKey(
        HOME_CHAT, tick, "1" * 64, view.source_publication_sha256,
        view.summary_id, view.universe_digest, "2" * 64,
    )
    outbox = SummaryDeliveryOutbox(private_state)
    outbox.claim(anchor)
    outbox.finish(anchor, "PROVIDER_ACK", "om_fixture")

    guardian = PositionGuardian(universe_symbols=view.configured_symbols)
    positions = (_pos("BTCUSDT", side="BOTH", qty="0.1", mark="50000", liq="45000"),)
    orders = OpenOrdersSnapshotV1(utc_timestamp(NOW), "OK", "OK", ())
    report = guardian.evaluate(
        now_ms=NOW,
        account=_fresh_account(NOW, open_positions=1),
        positions=positions,
        open_orders=orders,
    )
    incidents = GuardianIncidentLedger(private_state)
    incidents.ingest_report(report, account_scope_digest=sanitized_account_scope_digest("v6_gateway_route"), now_ms=NOW)

    clock = [NOW]
    client = Client05Interaction(
        interaction,
        clock_ms=lambda: clock[0],
        policy=EventAdvisoryPolicy(advisory_version="v2"),
        ledger=private_state / "v6_gateway_reviews.sqlite",
        authorized=lambda: True,
        capture=lambda: CapturedMarket(view, rows, {card["symbol"]: context}),
        enable_workspace=True,
        enable_v6_terminal=enable_v6,
        incident_ledger=incidents,
        risk_provider=lambda: {
            "account": _fresh_account(NOW, open_positions=1),
            "positions": positions,
            "open_orders": orders,
            "guardian_report": report,
            "owner_policy": OwnerRiskPolicy(),
        },
    )
    gateway = FeishuGatewayIngress(
        interaction,
        nonce_store=private_state / ("v6_gateway_nonces_on.sqlite" if enable_v6 else "v6_gateway_nonces_off.sqlite"),
        gateway_key=GATEWAY_KEY,
        action_key=SIGNING_KEY,
        clock_ms=lambda: clock[0],
        client05=client,
    )
    return view, rows, card, client, gateway, clock


def test_v6_actions_route_through_signed_feishu_gateway(private_state, interaction):
    view, _, _, _, gateway, clock = _setup(private_state, interaction)
    index = 0

    def click(action, *, sender=SENDER, option=None):
        nonlocal index
        index += 1
        stamp = NOW + index
        clock[0] = stamp
        raw, ts, nonce, signature = _event(
            action, stamp=stamp, nonce=f"v6route_nonce_{index:06d}",
            sender=sender, option=option,
        )
        return gateway.handle(raw, timestamp=ts, nonce=nonce, signature=signature)

    binder = bind_actions(
        "overview", overview_binding(view), chat_id=HOME_CHAT,
        sender_open_id=SENDER, signing_key=SIGNING_KEY,
    )
    center = click(binder("center"))["card"]["data"]
    assert "机会中心" in _text(center)
    center_buttons = _buttons(center)
    assert {"detail", "journal", "risk", "filter_lifecycle", "filter_attention"} <= set(center_buttons)
    filtered_lifecycle = click(center_buttons["filter_lifecycle"], option="CONFIRMED")["card"]["data"]
    assert "行情确认" in _text(filtered_lifecycle)
    filtered_attention = click(center_buttons["filter_attention"], option="UNTRACKED")["card"]["data"]
    assert "ETHUSDT" in _text(filtered_attention)

    detail = click(center_buttons["detail"])["card"]["data"]
    detail_buttons = _buttons(detail)
    assert {"track", "skip", "mtf"} <= set(detail_buttons)
    skipped = click(detail_buttons["skip"])["card"]["data"]
    assert "已跳过" in _text(skipped)
    skipped_buttons = _buttons(skipped)
    assert "undo" in skipped_buttons
    unskipped = click(skipped_buttons["undo"])["card"]["data"]
    assert "已撤销关注状态" in _text(unskipped)

    followed = click(_buttons(unskipped)["track"])["card"]["data"]
    assert "已关注" in _text(followed)
    followed_buttons = _buttons(followed)
    assert "undo" in followed_buttons
    undone = click(followed_buttons["undo"])["card"]["data"]
    assert "已撤销关注状态" in _text(undone)

    mtf = click(_buttons(undone)["mtf"])["card"]["data"]
    assert "多周期结构梯" in _text(mtf)

    journal = click(center_buttons["journal"])["card"]["data"]
    assert "决策日志" in _text(journal)

    risk = click(center_buttons["risk"])["card"]["data"]
    assert "风控中心" in _text(risk)
    incident_button = _buttons(risk).get("incident_detail")
    assert incident_button is not None
    incident = click(incident_button)["card"]["data"]
    assert "守卫事件" in _text(incident)


def test_v6_gateway_rejects_bad_signature_replay_wrong_actor_and_trade(private_state, interaction):
    view, _, _, _, gateway, clock = _setup(private_state, interaction)
    action = bind_actions(
        "overview", overview_binding(view), chat_id=HOME_CHAT,
        sender_open_id=SENDER, signing_key=SIGNING_KEY,
    )("center")
    raw, ts, nonce, sig = _event(action, stamp=NOW, nonce="v6route_nonce_replay01")
    with pytest.raises(BridgeError, match="FEISHU_GATEWAY_SIGNATURE_INVALID"):
        gateway.handle(raw, timestamp=ts, nonce=nonce, signature="0" * 64)
    first = gateway.handle(raw, timestamp=ts, nonce=nonce, signature=sig)
    assert "机会中心" in _text(first["card"]["data"])
    with pytest.raises(BridgeError, match="FEISHU_GATEWAY_REPLAY"):
        gateway.handle(raw, timestamp=ts, nonce=nonce, signature=sig)

    clock[0] = NOW + 1
    wrong_actor_raw, wrong_ts, wrong_nonce, wrong_sig = _event(
        action, stamp=NOW + 1, nonce="v6route_nonce_wrongactor", sender=OTHER,
    )
    with pytest.raises(BridgeError, match="CLIENT05_ACTION_AUDIENCE"):
        gateway.handle(wrong_actor_raw, timestamp=wrong_ts, nonce=wrong_nonce, signature=wrong_sig)

    clock[0] = NOW + 2
    trade_raw, trade_ts, trade_nonce, trade_sig = _event(
        {"card_type": "TRADE_CONFIRMATION_CARD"}, stamp=NOW + 2, nonce="v6route_nonce_trade001",
    )
    with pytest.raises(BridgeError, match="FEISHU_TRADE_CALLBACK_DEFAULT_OFF"):
        gateway.handle(trade_raw, timestamp=trade_ts, nonce=trade_nonce, signature=trade_sig)


def test_v6_gateway_default_off_routes_fail_closed(private_state, interaction):
    view, _, _, _, gateway_off, clock = _setup(private_state, interaction, enable_v6=False)
    action = bind_actions(
        "overview", overview_binding(view), chat_id=HOME_CHAT,
        sender_open_id=SENDER, signing_key=SIGNING_KEY,
    )("center")
    gateway = FeishuGatewayIngress(
        interaction,
        nonce_store=private_state / "v6_gateway_default_off.sqlite",
        gateway_key=GATEWAY_KEY,
        action_key=SIGNING_KEY,
        clock_ms=lambda: NOW + 1000,
        client05=None,
    )
    raw, ts, nonce, sig = _event(action, stamp=NOW, nonce="v6route_nonce_noclient")
    with pytest.raises(BridgeError, match="FEISHU_CLIENT05_DEFAULT_OFF"):
        gateway.handle(raw, timestamp=ts, nonce=nonce, signature=sig)

    clock[0] = NOW
    raw2, ts2, nonce2, sig2 = _event(action, stamp=NOW, nonce="v6route_nonce_v6off001")
    base_center = gateway_off.handle(raw2, timestamp=ts2, nonce=nonce2, signature=sig2)["card"]["data"]
    assert "机会中心" in _text(base_center)
    base_buttons = _buttons(base_center)
    assert not ({"journal", "risk", "mtf", "track", "skip", "undo",
                  "filter_lifecycle", "filter_attention"} & set(base_buttons))

    v6_risk = bind_actions(
        "risk", "a" * 64, chat_id=HOME_CHAT,
        sender_open_id=SENDER, signing_key=SIGNING_KEY,
    )("refresh")
    clock[0] = NOW + 1
    raw3, ts3, nonce3, sig3 = _event(v6_risk, stamp=NOW + 1, nonce="v6route_nonce_v6risk001")
    with pytest.raises(BridgeError, match="CLIENT07_CENTER_UNAVAILABLE"):
        gateway_off.handle(raw3, timestamp=ts3, nonce=nonce3, signature=sig3)



def test_dual_environment_router_uses_real_v6_gateway_and_stable_feishu_event_nonce(private_state, interaction):
    view, _, _, client, _, clock = _setup(private_state, interaction)
    sandbox_chat = "oc_sandbox_route_chat"
    interaction.home_chat_id = sandbox_chat
    interaction.environment_id = "sandbox"
    client.home_chat_id = sandbox_chat
    client.environment_id = "sandbox"
    action = bind_actions(
        "overview", overview_binding(view), chat_id=sandbox_chat,
        sender_open_id=SENDER, signing_key=SIGNING_KEY,
        environment_id="sandbox", expected_chat_id=sandbox_chat,
    )("select")
    gateway = EnvironmentFeishuGatewayIngress(
        interaction,
        home_chat_id=sandbox_chat,
        nonce_store=private_state / "v6_dual_environment_nonces.sqlite",
        gateway_key=GATEWAY_KEY,
        action_key=SIGNING_KEY,
        clock_ms=lambda: clock[0],
        allow_unified_callbacks=False,
        allow_trade_callbacks=False,
        client05=client,
    )
    router = FeishuEnvironmentRouter(
        gateways={"sandbox": gateway},
        gateway_keys={"sandbox": GATEWAY_KEY},
        enabled={"sandbox": True},
        clock_ms=lambda: clock[0],
    )

    def body(*, event_id, chat_id=sandbox_chat, sender=SENDER, value=action):
        return json.dumps({
            "schema": "2.0",
            "header": {
                "event_type": "card.action.trigger",
                "create_time": str(clock[0]),
                "event_id": event_id,
            },
            "event": {
                "operator": {"open_id": sender},
                "context": {"open_chat_id": chat_id, "open_message_id": "om_fixture"},
                "action": {"value": value, "option": "ETHUSDT"},
            },
        }, separators=(",", ":")).encode()

    event = body(event_id="evt_dual_env_sandbox_001")
    started = time.perf_counter()
    result = router.handle(event)
    elapsed = time.perf_counter() - started
    assert elapsed < 2.5, f"callback processing exceeded 2.5s: {elapsed:.3f}s"
    assert "ETHUSDT" in _text(result["card"]["data"])
    with pytest.raises(BridgeError, match="FEISHU_GATEWAY_REPLAY"):
        router.handle(event)

    wrong_chat = body(event_id="evt_dual_env_wrong_chat", chat_id="oc_not_the_owner_chat")
    with pytest.raises(BridgeError, match="HERMES_ORIGIN_UNAUTHORIZED"):
        router.handle(wrong_chat)

    production_value = dict(action, quant_environment="production")
    production_event = body(event_id="evt_dual_env_production_001", value=production_value)
    with pytest.raises(BridgeError, match="FEISHU_ENVIRONMENT_DEFAULT_OFF"):
        router.handle(production_event)
