"""Offline qualification of the combined trade transport, planner and Feishu workflow."""

import json
from dataclasses import replace
from decimal import Decimal

import pytest
from test_v14_trade01c_feishu_ux import (
    ACTION_KEY,
    GATEWAY_KEY,
    NOW_MS,
    OTHER_OPEN_ID,
    OWNER_OPEN_ID,
    _collect_buttons,
    _gateway_sign,
    _make_genuine_card,
    _make_interaction,
    _make_origin,
    _setup_state_with_card,
    _write_policy,
)

from quant_agent_bridge._primitives import BridgeError
from quant_agent_bridge.feishu_interaction import FeishuGatewayIngress
from quant_agent_bridge.hermes_adapter import HOME_CHAT
from quant_agent_bridge.trade_contracts import (
    TradeConfirmationV1,
    TradeExecutionError,
    TradeIntentV1,
    TradeMode,
    TradeOrderState,
    TradeTransport,
)
from quant_agent_bridge.trade_coordinator import TradeCoordinator
from quant_agent_bridge.trade_drafting import (
    draft_trade_intent,
    link_execution_result_to_journal,
)
from quant_agent_bridge.trade_store import TradeExecutionStore
from quant_agent_bridge.trade_transport_adapter import CoordinatorTradeTransportAdapter
from quant_core.trade_planner import PositionContextV1, SymbolTradingRulesV1
from quant_transport.routes import SourceBlocked
from quant_transport.trade_fixture import FixtureExchange
from quant_transport.trade_transport import TradeTransportAdapter

SYMBOL = "BTCUSDT"
RULES = SymbolTradingRulesV1(SYMBOL, Decimal("1"), Decimal("0.01"), Decimal("0.01"), Decimal("10"))
CONTEXT = PositionContextV1(SYMBOL, Decimal(0), risk_unit_usdt=Decimal("100"))


def _draft(tmp_path, coordinator, mode):
    state, facade, _ = _setup_state_with_card(tmp_path, _make_genuine_card())
    policy = _write_policy(tmp_path, [OWNER_OPEN_ID, OTHER_OPEN_ID])
    interaction = _make_interaction(state, facade, policy, coordinator=coordinator, trade_mode=mode.value)
    draft = draft_trade_intent(
        _make_origin(),
        {"nl_text": "Buy 1 BTCUSDT limit 65000 sl 64900 tp 65200", "account_scope": "SIM_PRIMARY"},
        policy=policy,
        state_dir=state,
        planner=lambda intent: coordinator.preview_intent(intent, RULES, position=CONTEXT),
        trade_mode=mode.value,
        signing_key=ACTION_KEY,
    )
    intent = TradeIntentV1.from_dict(draft["intent"])
    plan = coordinator.store.get_plan(intent.intent_id, intent.revision)
    assert plan.valid and draft["order_plan"]["plan_sha256"] == plan.recompute_plan_sha256()
    assert coordinator.preview_intent(intent, RULES, position=CONTEXT) == plan
    assert [leg.role for leg in plan.legs] == ["ENTRY", "TP", "SL"]
    assert draft["execution_triggered"] is False
    assert draft["trade_api_key"] == "NOT_CONFIGURED"
    assert draft["live_trading"] is draft["autonomous_trading"] is False
    card = draft["confirmation_card"]
    assert card["schema"] == "2.0"
    rendered = json.dumps(card, ensure_ascii=False)
    assert "预计入场手续费" in rendered and "13.00000000 USDT" in rendered
    assert "止损价格风险 R（不含手续费、滑点和资金费）" in rendered
    assert plan.estimated_risk_r == Decimal(1)
    confirm = next(b["value"] for b in _collect_buttons(card) if b["value"]["action"] == "CONFIRM_TRADE_PLAN")
    ingress = FeishuGatewayIngress(
        interaction, nonce_store=tmp_path / "nonces.sqlite", gateway_key=GATEWAY_KEY,
        action_key=ACTION_KEY, clock_ms=lambda: NOW_MS, allow_trade_callbacks=True,
    )
    return intent, plan, confirm, ingress, interaction.journal


def _callback(ingress, payload, nonce, *, owner=OWNER_OPEN_ID):
    body = json.dumps({
        "schema": "2.0",
        "header": {"event_type": "card.action.trigger", "create_time": str(NOW_MS)},
        "event": {
            "operator": {"open_id": owner},
            "context": {"open_chat_id": HOME_CHAT, "open_message_id": "om_e2e_trade"},
            "action": {"value": payload},
        },
    }).encode()
    timestamp = str(NOW_MS)
    return ingress.handle(
        body, timestamp=timestamp, nonce=nonce,
        signature=_gateway_sign(body, timestamp=timestamp, nonce=nonce),
    )


def test_default_disabled_blocks_before_execution_signing_or_fixture_dispatch(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("disabled trade path reached execution signing or order dispatch")

    monkeypatch.setattr(FixtureExchange, "submit", unexpected)
    monkeypatch.setattr("quant_agent_bridge.feishu_interaction.compute_confirmation_callback_hmac", unexpected)
    monkeypatch.setattr("quant_agent_bridge.trade_coordinator.verify_confirmation_callback_hmac", unexpected)
    adapter = CoordinatorTradeTransportAdapter(TradeTransportAdapter())
    assert isinstance(adapter, TradeTransport)
    store = TradeExecutionStore(tmp_path / "trade.sqlite")
    coordinator = TradeCoordinator(store, adapter, action_signing_key=ACTION_KEY, clock_ms=lambda: NOW_MS)
    assert coordinator.mode == adapter.mode == TradeMode.DISABLED
    intent, plan, callback, ingress, journal = _draft(tmp_path, coordinator, TradeMode.DISABLED)

    with pytest.raises(BridgeError, match="TRADE_MODE_DISABLED"):
        _callback(ingress, callback, "nonce_trade_disabled")
    with pytest.raises(TradeExecutionError, match="TRADE_MODE_DISABLED"):
        coordinator.confirm_and_execute(TradeConfirmationV1(
            "confirmation-disabled", intent.intent_id, intent.revision, plan.plan_sha256,
            "human:owner", NOW_MS, "callback-disabled",
        ))
    with pytest.raises(SourceBlocked, match="TRADE_DISABLED"):
        adapter.query_order(symbol=SYMBOL, client_order_id="offline-disabled")
    wrong_mode = TradeCoordinator(store, adapter, mode=TradeMode.SIMULATION)
    with pytest.raises(TradeExecutionError, match="TRADE_TRANSPORT_MODE_MISMATCH"):
        wrong_mode.recover_unresolved()
    assert store.get_confirmation(intent.intent_id, intent.revision) is None
    assert store.list_legs_for_intent(intent.intent_id, intent.revision) == []
    assert journal.list_events(missing_ok=True) == []


def test_simulation_owner_callback_fills_protection_restart_and_journal(tmp_path, monkeypatch):
    fixture = FixtureExchange()
    transport = TradeTransportAdapter(TradeMode.SIMULATION, fixture=fixture)
    adapter = CoordinatorTradeTransportAdapter(transport)
    assert isinstance(adapter, TradeTransport) and adapter.mode == fixture.mode == TradeMode.SIMULATION
    store = TradeExecutionStore(tmp_path / "trade.sqlite")
    coordinator = TradeCoordinator(
        store, adapter, mode=TradeMode.SIMULATION, action_signing_key=ACTION_KEY, clock_ms=lambda: NOW_MS,
    )
    intent, plan, callback, ingress, journal = _draft(tmp_path, coordinator, TradeMode.SIMULATION)
    key = (intent.intent_id, intent.revision)
    payload = intent.to_dict()
    for malformed in ("false", 0, 1, None):
        with pytest.raises(TradeExecutionError, match="TRADE_CONTRACT_INVALID_BOOL"):
            TradeIntentV1.from_dict(payload | {"reduce_only": malformed})
    assert TradeIntentV1.from_dict(payload | {"reduce_only": True}).reduce_only is True
    assert TradeIntentV1.from_dict(payload).reduce_only is False

    with pytest.raises(BridgeError, match="TRADE_CALLBACK_SIGNATURE_INVALID"):
        _callback(ingress, callback, "nonce_wrong_owner", owner=OTHER_OPEN_ID)
    with pytest.raises(BridgeError, match="TRADE_CALLBACK_SIGNATURE_INVALID"):
        _callback(ingress, callback | {"plan_sha256": "0" * 64}, "nonce_wrong_plan")
    assert store.list_legs_for_intent(*key) == []

    confirmed = _callback(ingress, callback, "nonce_confirm_valid")
    assert confirmed["execution_result"]["state"] == TradeOrderState.ACKNOWLEDGED
    assert confirmed["confirmation"]["callback_hmac"]
    with pytest.raises(BridgeError, match="FEISHU_GATEWAY_REPLAY"):
        _callback(ingress, callback, "nonce_confirm_valid")
    assert _callback(ingress, callback, "nonce_confirm_duplicate")["duplicate_callback"]
    entry, = store.list_legs_for_intent(*key)
    assert entry["role"] == "ENTRY"
    client_id, exchange_id = entry["client_order_id"], entry["exchange_order_id"]
    assert adapter.query_order(symbol=SYMBOL, exchange_order_id=exchange_id).client_order_id == client_id
    assert adapter.query_order(symbol=SYMBOL, client_order_id="wrong", exchange_order_id=exchange_id).error_code == "ORDER_NOT_FOUND"
    assert adapter.amend_order(
        symbol=SYMBOL, exchange_order_id=exchange_id, side="SELL", quantity="1", price="65000",
    ).error_code == "AMEND_FIELDS_FORBIDDEN"
    assert adapter.amend_order(
        symbol=SYMBOL, exchange_order_id=exchange_id, side="BUY", quantity="1", price="65000",
    ).status == TradeOrderState.ACKNOWLEDGED

    assert fixture.fill(SYMBOL, client_id, "0.4", "65000").status == TradeOrderState.PARTIALLY_FILLED
    partial = coordinator.reconcile_intent(*key, submit_deferred_protection=True)
    assert partial.state == TradeOrderState.PARTIALLY_FILLED and partial.reconcile_required
    assert len(partial.leg_results) == 1 and fixture.position(SYMBOL) == Decimal("0.4")
    assert fixture.fill(SYMBOL, client_id, "0.6", "65000").status == TradeOrderState.FILLED

    class SimulatedProcessExit(BaseException):
        pass

    real_submit = transport.submit

    def accept_then_interrupt(request):
        assert request.is_algo and real_submit(request).status == TradeOrderState.ACKNOWLEDGED
        raise SimulatedProcessExit

    with monkeypatch.context() as patch:
        patch.setattr(transport, "submit", accept_then_interrupt)
        with pytest.raises(SimulatedProcessExit):
            coordinator.reconcile_intent(*key, submit_deferred_protection=True)

    restarted = TradeCoordinator(
        TradeExecutionStore(store.path), adapter, mode=TradeMode.SIMULATION,
        action_signing_key=ACTION_KEY, clock_ms=lambda: NOW_MS,
    )
    recovered, = restarted.recover_unresolved()
    assert recovered.state == TradeOrderState.FILLED and recovered.reconcile_required
    assert [leg.role for leg in recovered.leg_results] == ["ENTRY", "TP"]
    recovered_tp = recovered.leg_results[1]
    assert recovered_tp.state == TradeOrderState.ACKNOWLEDGED
    assert restarted.recover_unresolved() == []
    protected = restarted.reconcile_intent(*key, submit_deferred_protection=True)
    _, tp, sl = protected.leg_results
    assert (tp.role, sl.role) == ("TP", "SL") and tp == replace(recovered_tp, message=tp.message)
    assert all(leg.is_algo and leg.reduce_only and leg.requested_qty == "1" for leg in (tp, sl))
    assert not protected.reconcile_required

    fixture.trigger(SYMBOL, tp.client_order_id, "65200")
    assert fixture.fill(SYMBOL, tp.client_order_id, "0.5", "65200", is_algo=True).status == TradeOrderState.PARTIALLY_FILLED
    assert adapter.cancel_order(
        symbol=SYMBOL, exchange_order_id=tp.exchange_order_id, is_algo=True,
    ).status == TradeOrderState.CANCELED
    fixture.trigger(SYMBOL, sl.client_order_id, "64900")
    sl_ack = fixture.fill(SYMBOL, sl.client_order_id, "1", "64900", is_algo=True)
    assert sl_ack.executed_qty == Decimal("0.5") and sl_ack.error_code == "REDUCE_ONLY_REMAINDER_CANCELED"
    assert fixture.position(SYMBOL) == Decimal(0)

    result = restarted.reconcile_intent(*key)
    assert not result.reconcile_required and result.journal_link_id
    link = {"intent": intent, "journal": journal, "operator_id": OWNER_OPEN_ID, "reported_venue_ms": NOW_MS, "order_plan": plan}
    too_much = replace(result, leg_results=(*result.leg_results[:2], replace(result.leg_results[2], executed_qty="0.6")))
    with pytest.raises(BridgeError, match="TRADE_JOURNAL_OVER_CLOSE"):
        link_execution_result_to_journal(too_much, **link)
    assert journal.list_events(missing_ok=True) == []

    linked = link_execution_result_to_journal(result, **link)
    assert [ev["exchange_order_id"] for ev in linked["protective_exit_fills"]] == [tp.exchange_order_id, sl.exchange_order_id]
    events = journal.list_events()
    assert [(ev["event_kind"], ev["quantity_base"]) for ev in events] == [
        ("TRADE_OPEN", "1"), ("TRADE_PARTIAL_CLOSE", "0.5"), ("TRADE_CLOSE", "0.5"),
    ]
    assert all(ev["trade_id"] == linked["trade_id"] for ev in events)
    link_execution_result_to_journal(result, **link)
    assert journal.list_events() == events

    reduce_intent = replace(intent, intent_id="ti_over_close", action="REDUCE_POSITION", side="SELL")
    extra_exit = replace(result.leg_results[2], role="REDUCE", exchange_order_id="SIM-extra")
    with pytest.raises(BridgeError, match="TRADE_JOURNAL_OVER_CLOSE"):
        link_execution_result_to_journal(
            replace(result, intent_id=reduce_intent.intent_id, leg_results=(extra_exit,)),
            **(link | {"intent": reduce_intent, "trade_id": linked["trade_id"]}),
        )
    assert journal.list_events() == events
