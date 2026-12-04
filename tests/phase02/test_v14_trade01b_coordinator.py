"""Offline verification suite for TRADE-01B deterministic planner, contracts, store, and coordinator.

Covers TRADE_EXECUTION_CONTRACT.md (§2, §3, §4, §6):
- Frozen shared interface lock & default DISABLED fail-closed guarantees
- Deterministic tick/lot normalization and plan_sha256 integrity
- Durable 0600 SQLite store (bridge_trade_execution.sqlite)
- All 10 reliability invariants including partial-fill TP/SL sizing, REPLACE_TP_SL ordering,
  and restart recovery.

Pure offline tests: zero real API keys, zero live exchange calls, zero network I/O.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import fields
from decimal import Decimal
import os
from pathlib import Path
import sqlite3
import stat
from typing import Any

import pytest

from quant_agent_bridge.trade_contracts import (
    AUTONOMOUS_TRADING_DEFAULT,
    DEFAULT_TRADE_MODE,
    LIVE_TRADING_DEFAULT,
    TRADE_API_KEY_DEFAULT,
    TRADE_MODE_DEFAULT,
    ExecutionResultV1,
    TradeAction,
    TradeConfirmationV1,
    TradeExecutionError,
    TradeIntentV1,
    TradeMode,
    TradeOrderAckV1,
    TradeOrderRequestV1,
    TradeOrderState,
    TradeTransport,
    compute_confirmation_callback_hmac,
)
from quant_agent_bridge.trade_coordinator import TradeCoordinator, make_client_order_id
from quant_agent_bridge.trade_store import BRIDGE_TRADE_DB_NAME, TradeExecutionStore
from quant_core.trade_planner import (
    OrderLegV1,
    OrderPlanV1,
    OrderPlanValidationV1,
    PositionContextV1,
    SymbolTradingRulesV1,
    normalize_price,
    normalize_quantity,
    plan_trade,
    size_protective_legs_for_filled_qty,
)

BTC_RULES = SymbolTradingRulesV1(
    symbol="BTCUSDT",
    tick_size=Decimal("0.1"),
    step_size=Decimal("0.001"),
    min_qty=Decimal("0.001"),
    max_qty=Decimal("100"),
    min_notional=Decimal("5"),
    min_price=Decimal("1"),
    max_price=Decimal("1000000"),
)

SIGNING_KEY = b"k" * 32


class FakeClock:
    def __init__(self, start_ms: int = 1_760_000_000_000) -> None:
        self._now = start_ms

    def __call__(self) -> int:
        self._now += 100
        return self._now


class StubTransport:
    """Deterministic offline TradeTransport stub recording exact call order and payloads."""

    mode = TradeMode.SIMULATION

    def __init__(
        self,
        *,
        on_submit: Callable[[TradeOrderRequestV1], TradeOrderAckV1] | None = None,
        on_query: Callable[[str, str | None, str | None, bool], TradeOrderAckV1] | None = None,
        on_cancel: Callable[[str, str | None, str | None, bool], TradeOrderAckV1] | None = None,
        on_amend: Callable[[str, str | None, str | None, str, str, str], TradeOrderAckV1] | None = None,
    ) -> None:
        self.on_submit = on_submit
        self.on_query = on_query
        self.on_cancel = on_cancel
        self.on_amend = on_amend
        self.events: list[tuple[str, Any]] = []
        self.submit_requests: list[TradeOrderRequestV1] = []
        self.query_calls: list[dict[str, Any]] = []
        self.cancel_calls: list[dict[str, Any]] = []
        self.amend_calls: list[dict[str, Any]] = []
        self._seq = 0

    def _next_exch_id(self) -> str:
        self._seq += 1
        return f"EXCH-{self._seq:04d}"

    def submit_order(self, request: TradeOrderRequestV1) -> TradeOrderAckV1:
        self.events.append(("submit", request))
        self.submit_requests.append(request)
        if self.on_submit is not None:
            return self.on_submit(request)
        if request.is_algo:
            return TradeOrderAckV1(
                status="NEW",
                exchange_order_id=self._next_exch_id(),
                client_order_id=request.client_order_id,
                executed_qty="0",
            )
        return TradeOrderAckV1(
            status="FILLED",
            exchange_order_id=self._next_exch_id(),
            client_order_id=request.client_order_id,
            executed_qty=request.quantity,
            avg_price=request.price or "60000",
        )

    def query_order(
        self,
        *,
        symbol: str,
        client_order_id: str | None = None,
        exchange_order_id: str | None = None,
        is_algo: bool = False,
    ) -> TradeOrderAckV1:
        call = {
            "symbol": symbol,
            "client_order_id": client_order_id,
            "exchange_order_id": exchange_order_id,
            "is_algo": is_algo,
        }
        self.events.append(("query", call))
        self.query_calls.append(call)
        if self.on_query is not None:
            return self.on_query(symbol, client_order_id, exchange_order_id, is_algo)
        return TradeOrderAckV1(
            status="FILLED",
            exchange_order_id=exchange_order_id or self._next_exch_id(),
            client_order_id=client_order_id or "",
            executed_qty="1",
            avg_price="60000",
        )

    def cancel_order(
        self,
        *,
        symbol: str,
        client_order_id: str | None = None,
        exchange_order_id: str | None = None,
        is_algo: bool = False,
    ) -> TradeOrderAckV1:
        call = {
            "symbol": symbol,
            "client_order_id": client_order_id,
            "exchange_order_id": exchange_order_id,
            "is_algo": is_algo,
        }
        self.events.append(("cancel", call))
        self.cancel_calls.append(call)
        if self.on_cancel is not None:
            return self.on_cancel(symbol, client_order_id, exchange_order_id, is_algo)
        return TradeOrderAckV1(
            status="CANCELED",
            exchange_order_id=exchange_order_id or self._next_exch_id(),
            client_order_id=client_order_id or "",
            executed_qty="0",
        )

    def amend_order(
        self,
        *,
        symbol: str,
        client_order_id: str | None = None,
        exchange_order_id: str | None = None,
        side: str,
        quantity: str,
        price: str,
    ) -> TradeOrderAckV1:
        call = {
            "symbol": symbol,
            "client_order_id": client_order_id,
            "exchange_order_id": exchange_order_id,
            "side": side,
            "quantity": quantity,
            "price": price,
        }
        self.events.append(("amend", call))
        self.amend_calls.append(call)
        if self.on_amend is not None:
            return self.on_amend(symbol, client_order_id, exchange_order_id, side, quantity, price)
        return TradeOrderAckV1(
            status="NEW",
            exchange_order_id=exchange_order_id or self._next_exch_id(),
            client_order_id=client_order_id or "",
            executed_qty="0",
            avg_price=price,
        )


def _make_open_intent(
    *,
    intent_id: str = "intent-btc-001",
    revision: int = 1,
    action: TradeAction = TradeAction.OPEN_POSITION,
    side: str = "BUY",
    order_type: str = "MARKET",
    quantity: str = "1.0",
    price: str | None = None,
    tp_targets: tuple[dict[str, Any], ...] = (
        {"price": "63000", "fraction": "0.5", "label": "TP1"},
        {"price": "66000", "fraction": "0.5", "label": "TP2"},
    ),
    sl_price: str | None = "58000",
    account_scope: str = "owner-sim-usdm",
    **extra: Any,
) -> TradeIntentV1:
    return TradeIntentV1(
        intent_id=intent_id,
        revision=revision,
        source="OPPORTUNITY_CARD",
        episode_id="ep-20261203-001",
        symbol="BTCUSDT",
        action=action,
        side=side,
        order_type=order_type,
        quantity=quantity,
        price=price,
        tp_targets=tp_targets,
        sl_price=sl_price,
        account_scope=account_scope,
        created_at_ms=1_760_000_000_000,
        **extra,
    )


def _make_confirmation(
    plan: OrderPlanV1,
    *,
    confirmation_id: str = "conf-001",
    callback_token_id: str = "cb-tok-001",
    owner_principal: str = "owner:primary",
    signing_key: bytes | None = None,
    plan_sha256: str | None = None,
    include_explicit_binding: bool = True,
    **overrides: Any,
) -> TradeConfirmationV1:
    sha = plan_sha256 if plan_sha256 is not None else plan.plan_sha256
    hmac_hex = None
    if signing_key is not None:
        hmac_hex = compute_confirmation_callback_hmac(
            signing_key,
            confirmation_id=confirmation_id,
            intent_id=overrides.get("intent_id", plan.intent_id),
            revision=overrides.get("revision", plan.revision),
            plan_sha256=sha,
            owner_principal=owner_principal,
            callback_token_id=callback_token_id,
        )
    kwargs: dict[str, Any] = {
        "confirmation_id": confirmation_id,
        "intent_id": plan.intent_id,
        "revision": plan.revision,
        "plan_sha256": sha,
        "owner_principal": owner_principal,
        "confirmed_at_ms": 1_760_000_000_500,
        "callback_token_id": callback_token_id,
        "callback_hmac": hmac_hex,
    }
    if include_explicit_binding:
        kwargs.update(
            {
                "account_scope": plan.account_scope,
                "symbol": plan.symbol,
                "action": TradeAction(plan.action),
                "legs_sha256": plan.legs_sha256,
            }
        )
    kwargs.update(overrides)
    return TradeConfirmationV1(**kwargs)


# ---------------------------------------------------------------------------
# Frozen Interface Lock & Safety Defaults
# ---------------------------------------------------------------------------


def test_frozen_interface_enums_fields_and_safety_defaults() -> None:
    assert TRADE_MODE_DEFAULT == "DISABLED"
    assert DEFAULT_TRADE_MODE == TradeMode.DISABLED
    assert TRADE_API_KEY_DEFAULT == "NOT_CONFIGURED"
    assert LIVE_TRADING_DEFAULT is False
    assert AUTONOMOUS_TRADING_DEFAULT is False

    assert [m.value for m in TradeMode] == ["DISABLED", "SIMULATION", "LIVE_OWNER_CONFIRMED"]
    assert [a.value for a in TradeAction] == [
        "OPEN_POSITION",
        "ADD_POSITION",
        "REDUCE_POSITION",
        "CLOSE_POSITION",
        "AMEND_ORDER",
        "CANCEL_ORDER",
        "SET_TP_SL",
        "REPLACE_TP_SL",
    ]
    assert [s.value for s in TradeOrderState] == [
        "DRAFT",
        "PREVIEWED",
        "CONFIRMED",
        "SUBMITTING",
        "ACKNOWLEDGED",
        "PARTIALLY_FILLED",
        "FILLED",
        "CANCELED",
        "EXPIRED",
        "UNKNOWN",
        "REJECTED",
    ]

    # Verify locked contract fields
    assert {f.name for f in fields(TradeOrderRequestV1)} >= {
        "client_order_id",
        "symbol",
        "side",
        "position_side",
        "order_type",
        "quantity",
        "price",
        "stop_price",
        "reduce_only",
        "time_in_force",
        "is_algo",
    }
    assert {f.name for f in fields(TradeOrderAckV1)} >= {
        "status",
        "exchange_order_id",
        "client_order_id",
        "executed_qty",
        "avg_price",
        "error_code",
        "ambiguous",
    }
    assert {f.name for f in fields(TradeIntentV1)} >= {
        "intent_id",
        "revision",
        "source",
        "episode_id",
        "symbol",
        "action",
        "side",
        "order_type",
        "quantity",
        "price",
        "tp_targets",
        "sl_price",
        "account_scope",
        "created_at_ms",
    }
    assert {f.name for f in fields(TradeConfirmationV1)} >= {
        "confirmation_id",
        "intent_id",
        "revision",
        "plan_sha256",
        "owner_principal",
        "confirmed_at_ms",
        "callback_token_id",
    }
    assert {f.name for f in fields(ExecutionResultV1)} >= {
        "intent_id",
        "revision",
        "state",
        "mode",
        "leg_results",
        "partial_failure",
        "reconcile_required",
        "journal_link_id",
        "message",
    }
    assert {f.name for f in fields(OrderPlanV1)} >= {
        "legs",
        "risk_direction",
        "estimated_fee",
        "estimated_risk_r",
        "account_mode",
        "position_mode",
        "plan_sha256",
        "valid",
        "rejection_reasons",
    }
    assert {f.name for f in fields(OrderLegV1)} >= {"leg_index", "role", "symbol", "side", "quantity", "reduce_only", "is_algo"}
    assert {f.name for f in fields(OrderPlanValidationV1)} >= {"valid", "rejection_reasons", "risk_direction"}
    assert isinstance(StubTransport(), TradeTransport)


def test_disabled_mode_default_fails_closed_before_signing_or_transport(tmp_path: Path) -> None:
    store = TradeExecutionStore(tmp_path)
    transport = StubTransport()
    # Default mode is TradeMode.DISABLED
    coordinator = TradeCoordinator(store, transport, clock_ms=FakeClock())
    assert coordinator.mode == TradeMode.DISABLED

    intent = _make_open_intent()
    # Offline preview is allowed in DISABLED mode with zero transport I/O
    plan = coordinator.preview_intent(intent, BTC_RULES, reference_price="60000")
    assert plan.valid is True
    assert transport.events == []

    # Execution fails closed BEFORE confirmation persistence, signing, or transport I/O
    conf = _make_confirmation(plan)
    with pytest.raises(TradeExecutionError) as exc_info:
        coordinator.confirm_and_execute(conf, rules=BTC_RULES)
    assert exc_info.value.code == "TRADE_MODE_DISABLED"
    assert transport.events == []
    assert store.get_confirmation(intent.intent_id, intent.revision) is None

    # Reconcile and recovery also fail closed in DISABLED mode
    with pytest.raises(TradeExecutionError) as rec_exc:
        coordinator.reconcile_intent(intent.intent_id, intent.revision)
    assert rec_exc.value.code == "TRADE_MODE_DISABLED"

    with pytest.raises(TradeExecutionError) as rcv_exc:
        coordinator.recover_unresolved()
    assert rcv_exc.value.code == "TRADE_MODE_DISABLED"
    assert transport.events == []


def test_live_owner_confirmed_fails_closed_without_explicit_authorization(tmp_path: Path) -> None:
    store = TradeExecutionStore(tmp_path)
    transport = StubTransport()
    coordinator = TradeCoordinator(
        store,
        transport,
        mode=TradeMode.LIVE_OWNER_CONFIRMED,
        trade_api_key_configured=False,
        live_trading_authorized=False,
        clock_ms=FakeClock(),
    )
    intent = _make_open_intent()
    plan = coordinator.preview_intent(intent, BTC_RULES, reference_price="60000")
    conf = _make_confirmation(plan)
    with pytest.raises(TradeExecutionError) as exc_info:
        coordinator.confirm_and_execute(conf, rules=BTC_RULES)
    assert exc_info.value.code == "TRADE_LIVE_NOT_AUTHORIZED"
    assert transport.events == []


# ---------------------------------------------------------------------------
# Deterministic Planner & 0600 SQLite Store
# ---------------------------------------------------------------------------


def test_planner_tick_lot_normalization_and_deterministic_plan_sha256() -> None:
    assert normalize_price(Decimal("60000.14"), Decimal("0.1")) == Decimal("60000.1")
    assert normalize_price(Decimal("60000.16"), Decimal("0.1")) == Decimal("60000.2")
    # Quantity strictly floors (never rounds up)
    assert normalize_quantity(Decimal("0.1239"), Decimal("0.001")) == Decimal("0.123")

    rules_from_filters = SymbolTradingRulesV1.from_exchange_filters(
        "BTCUSDT",
        {
            "PRICE_FILTER": {"tickSize": "0.1", "minPrice": "1", "maxPrice": "1000000"},
            "LOT_SIZE": {"stepSize": "0.001", "minQty": "0.001", "maxQty": "100"},
            "MIN_NOTIONAL": {"notional": "5"},
        },
    )
    pos = PositionContextV1(
        symbol="BTCUSDT",
        account_equity_usdt=Decimal("100000"),
        account_mode="SINGLE_ASSET",
        position_mode="ONE_WAY",
    )
    p1 = plan_trade(
        intent_id="plan-det-1",
        revision=1,
        account_scope="acct-1",
        symbol="BTCUSDT",
        action="OPEN_POSITION",
        side="BUY",
        order_type="LIMIT",
        quantity="0.5009",
        price="60000.14",
        tp_targets=({"price": "63000.06", "fraction": "0.5"}, {"price": "66000.04", "fraction": "0.5"}),
        sl_price="58000.06",
        rules=rules_from_filters,
        position=pos,
    )
    p2 = plan_trade(
        intent_id="plan-det-1",
        revision=1,
        account_scope="acct-1",
        symbol="BTCUSDT",
        action="OPEN_POSITION",
        side="BUY",
        order_type="LIMIT",
        quantity="0.5009",
        price="60000.14",
        tp_targets=({"price": "63000.06", "fraction": "0.5"}, {"price": "66000.04", "fraction": "0.5"}),
        sl_price="58000.06",
        rules=rules_from_filters,
        position=pos,
    )
    assert p1.valid is True
    assert p1.plan_sha256 == p2.plan_sha256
    assert p1.risk_direction == "INCREASING"
    assert p1.account_mode == "SINGLE_ASSET"
    assert p1.position_mode == "ONE_WAY"
    assert p1.estimated_fee > Decimal("0")
    assert p1.estimated_risk_r is not None and p1.estimated_risk_r > Decimal("0")
    assert p1.legs[0].quantity == Decimal("0.5")
    assert p1.legs[0].price == Decimal("60000.1")
    assert p1.legs[1].stop_price == Decimal("63000.1")
    assert p1.legs[2].stop_price == Decimal("66000")
    assert p1.legs[3].stop_price == Decimal("58000.1")
    assert OrderPlanV1.from_dict(p1.to_dict()).plan_sha256 == p1.plan_sha256

    # Changing SL alters plan_sha256
    p3 = plan_trade(
        intent_id="plan-det-1",
        revision=1,
        account_scope="acct-1",
        symbol="BTCUSDT",
        action="OPEN_POSITION",
        side="BUY",
        order_type="LIMIT",
        quantity="0.5009",
        price="60000.14",
        tp_targets=({"price": "63000.06", "fraction": "0.5"}, {"price": "66000.04", "fraction": "0.5"}),
        sl_price="57500.0",
        rules=rules_from_filters,
        position=pos,
    )
    assert p3.plan_sha256 != p1.plan_sha256

    # Invalid SL above entry for LONG fails validation
    bad = plan_trade(
        intent_id="plan-bad-1",
        revision=1,
        account_scope="acct-1",
        symbol="BTCUSDT",
        action="OPEN_POSITION",
        side="BUY",
        order_type="LIMIT",
        quantity="0.1",
        price="60000",
        sl_price="61000",
        rules=BTC_RULES,
    )
    assert bad.valid is False
    assert "SL_NOT_BELOW_REFERENCE" in bad.rejection_reasons


def test_store_creates_0600_sqlite_and_rejects_insecure_permissions(tmp_path: Path) -> None:
    store = TradeExecutionStore(tmp_path)
    assert store.path.name == BRIDGE_TRADE_DB_NAME
    mode = stat.S_IMODE(store.path.stat().st_mode)
    assert mode == 0o600

    # Round-trip confirmation serialization
    intent = _make_open_intent()
    plan = plan_trade(
        intent_id=intent.intent_id,
        revision=intent.revision,
        account_scope=intent.account_scope,
        symbol=intent.symbol,
        action=intent.action.value,
        side=intent.side,
        order_type=intent.order_type,
        quantity=intent.quantity,
        tp_targets=intent.tp_targets,
        sl_price=intent.sl_price,
        rules=BTC_RULES,
        reference_price="60000",
    )
    conf = _make_confirmation(plan, signing_key=SIGNING_KEY)
    assert TradeConfirmationV1.from_dict(conf.to_dict()) == conf

    # Loosening permissions causes fail-closed error
    os.chmod(store.path, 0o644)
    try:
        with pytest.raises(TradeExecutionError) as exc_info:
            store.list_unresolved_legs()
        assert exc_info.value.code == "TRADE_STORE_PERMISSIONS"
    finally:
        os.chmod(store.path, 0o600)


# ---------------------------------------------------------------------------
# Invariant 1: Exact Confirmation Binding & Tampering Rejection
# ---------------------------------------------------------------------------


def test_invariant1_confirmation_binding_and_plan_sha256_tampering_rejected(tmp_path: Path) -> None:
    store = TradeExecutionStore(tmp_path)
    transport = StubTransport()
    coordinator = TradeCoordinator(
        store,
        transport,
        mode=TradeMode.SIMULATION,
        action_signing_key=SIGNING_KEY,
        clock_ms=FakeClock(),
    )
    intent = _make_open_intent()
    plan = coordinator.preview_intent(intent, BTC_RULES, reference_price="60000")

    # 1a. Missing / invalid HMAC fails closed
    no_hmac = _make_confirmation(plan, signing_key=None)
    with pytest.raises(TradeExecutionError) as e_hmac:
        coordinator.confirm_and_execute(no_hmac, rules=BTC_RULES)
    assert e_hmac.value.code == "CONFIRMATION_HMAC_INVALID"
    assert transport.events == []

    # 1b. Wrong plan_sha256 fails closed
    bad_sha = "0" * 64
    wrong_sha_conf = _make_confirmation(plan, plan_sha256=bad_sha, signing_key=SIGNING_KEY)
    with pytest.raises(TradeExecutionError) as e_sha:
        coordinator.confirm_and_execute(wrong_sha_conf, rules=BTC_RULES)
    assert e_sha.value.code == "CONFIRMATION_PLAN_SHA256_MISMATCH"
    assert transport.events == []

    # 1c. Wrong account_scope / symbol / action / legs_sha256 fails closed
    for field_name, bad_val in (
        ("account_scope", "other-account"),
        ("symbol", "ETHUSDT"),
        ("action", TradeAction.CLOSE_POSITION),
        ("legs_sha256", "f" * 64),
    ):
        bad_conf = _make_confirmation(plan, signing_key=SIGNING_KEY, **{field_name: bad_val})
        with pytest.raises(TradeExecutionError) as e_bind:
            coordinator.confirm_and_execute(bad_conf, rules=BTC_RULES)
        assert e_bind.value.code == "CONFIRMATION_BINDING_MISMATCH"
        assert transport.events == []

    # 1d. Direct SQLite tampering of persisted plan_json legs is detected and rejected
    valid_conf = _make_confirmation(plan, signing_key=SIGNING_KEY)
    db = sqlite3.connect(store.path)
    try:
        row = db.execute("SELECT plan_json FROM trade_plans WHERE intent_id=?", (intent.intent_id,)).fetchone()
        assert row is not None
        tampered_plan_json = row[0].replace('"quantity":"1"', '"quantity":"99"', 1)
        db.execute("UPDATE trade_plans SET plan_json=? WHERE intent_id=?", (tampered_plan_json, intent.intent_id))
        db.commit()
    finally:
        db.close()

    with pytest.raises(TradeExecutionError) as e_tamper:
        coordinator.confirm_and_execute(valid_conf, rules=BTC_RULES)
    assert e_tamper.value.code == "TRADE_PLAN_TAMPERED"
    assert transport.events == []


# ---------------------------------------------------------------------------
# Invariant 2: Duplicate Callback Token & Repeated Confirmations Idempotency
# ---------------------------------------------------------------------------


def test_invariant2_duplicate_callback_token_and_repeated_confirmations_are_idempotent(tmp_path: Path) -> None:
    store = TradeExecutionStore(tmp_path)
    transport = StubTransport()
    coordinator = TradeCoordinator(
        store,
        transport,
        mode=TradeMode.SIMULATION,
        action_signing_key=SIGNING_KEY,
        clock_ms=FakeClock(),
    )
    intent = _make_open_intent(tp_targets=(), sl_price=None)
    plan = coordinator.preview_intent(intent, BTC_RULES, reference_price="60000")
    conf1 = _make_confirmation(plan, confirmation_id="conf-dup-1", callback_token_id="tok-dup-1", signing_key=SIGNING_KEY)

    res1 = coordinator.confirm_and_execute(conf1, rules=BTC_RULES)
    assert res1.state == TradeOrderState.FILLED
    assert res1.duplicate_confirmation is False
    assert len(transport.submit_requests) == 1

    # Replay exact same confirmation / callback_token_id
    res2 = coordinator.confirm_and_execute(conf1, rules=BTC_RULES)
    assert res2.duplicate_confirmation is True
    assert res2.state == TradeOrderState.FILLED
    assert res2.journal_link_id == res1.journal_link_id
    assert len(transport.submit_requests) == 1

    # Repeated confirmation with a brand-new callback_token_id for the same (intent_id, revision, plan_sha256)
    conf2 = _make_confirmation(plan, confirmation_id="conf-dup-2", callback_token_id="tok-dup-2", signing_key=SIGNING_KEY)
    res3 = coordinator.confirm_and_execute(conf2, rules=BTC_RULES)
    assert res3.duplicate_confirmation is True
    assert len(transport.submit_requests) == 1

    # Reusing tok-dup-1 against a DIFFERENT intent fails closed with CONFIRMATION_TOKEN_CONFLICT
    intent2 = _make_open_intent(intent_id="intent-btc-002", tp_targets=(), sl_price=None)
    plan2 = coordinator.preview_intent(intent2, BTC_RULES, reference_price="60000")
    stolen_tok = _make_confirmation(
        plan2,
        confirmation_id="conf-stolen",
        callback_token_id="tok-dup-1",
        signing_key=SIGNING_KEY,
    )
    with pytest.raises(TradeExecutionError) as exc_info:
        coordinator.confirm_and_execute(stolen_tok, rules=BTC_RULES)
    assert exc_info.value.code == "CONFIRMATION_TOKEN_CONFLICT"
    assert len(transport.submit_requests) == 1


# ---------------------------------------------------------------------------
# Invariant 3: Persist SUBMITTING Before Calling Transport
# ---------------------------------------------------------------------------


def test_invariant3_persists_submitting_state_before_calling_transport(tmp_path: Path) -> None:
    store = TradeExecutionStore(tmp_path)
    observed_before_transport: list[tuple[str, str, str, int]] = []

    def inspect_during_submit(req: TradeOrderRequestV1) -> TradeOrderAckV1:
        leg_row = store.get_leg(req.client_order_id)
        assert leg_row is not None, "Leg MUST be persisted before transport.submit_order is called"
        intent_rec = store.get_intent_record(leg_row["intent_id"], leg_row["revision"])
        assert intent_rec is not None
        observed_before_transport.append(
            (leg_row["state"], intent_rec[1].value, leg_row["client_order_id"], leg_row["revision"])
        )
        return TradeOrderAckV1(
            status="FILLED",
            exchange_order_id="EXCH-PRE-001",
            client_order_id=req.client_order_id,
            executed_qty=req.quantity,
            avg_price="60000",
        )

    transport = StubTransport(on_submit=inspect_during_submit)
    coordinator = TradeCoordinator(store, transport, mode=TradeMode.SIMULATION, clock_ms=FakeClock())
    intent = _make_open_intent(tp_targets=(), sl_price=None)
    plan = coordinator.preview_intent(intent, BTC_RULES, reference_price="60000")
    conf = _make_confirmation(plan)

    res = coordinator.confirm_and_execute(conf, rules=BTC_RULES)
    assert res.state == TradeOrderState.FILLED
    expected_cid = make_client_order_id(intent.intent_id, intent.revision, 0, "ENTRY")
    assert observed_before_transport == [("SUBMITTING", "SUBMITTING", expected_cid, 1)]

    # Verify full persisted transition audit trail
    transitions = store.list_transitions(intent.intent_id, intent.revision)
    intent_states = [t["to_state"] for t in transitions if t["client_order_id"] is None]
    assert intent_states == ["DRAFT", "PREVIEWED", "CONFIRMED", "SUBMITTING", "FILLED"]
    leg_states = [t["to_state"] for t in transitions if t["client_order_id"] == expected_cid]
    assert leg_states == ["SUBMITTING", "FILLED"]


# ---------------------------------------------------------------------------
# Invariant 4: Timeout / UNKNOWN Reconciles via Query, Never Blindly Resubmits
# ---------------------------------------------------------------------------


def test_invariant4_timeout_and_unknown_reconcile_via_query_without_resubmit(tmp_path: Path) -> None:
    store = TradeExecutionStore(tmp_path)

    # 4a. Timeout exception on submit -> query resolves to FILLED (submit called ONCE)
    def timeout_submit(_req: TradeOrderRequestV1) -> TradeOrderAckV1:
        raise TimeoutError("simulated exchange timeout")

    def resolve_filled(_sym: str, cid: str | None, _eid: str | None, _algo: bool) -> TradeOrderAckV1:
        return TradeOrderAckV1(
            status="FILLED",
            exchange_order_id="EXCH-REC-1",
            client_order_id=cid or "",
            executed_qty="1",
            avg_price="60100",
        )

    transport = StubTransport(on_submit=timeout_submit, on_query=resolve_filled)
    coordinator = TradeCoordinator(store, transport, mode=TradeMode.SIMULATION, clock_ms=FakeClock())
    intent = _make_open_intent(intent_id="intent-timeout-1", tp_targets=(), sl_price=None)
    plan = coordinator.preview_intent(intent, BTC_RULES, reference_price="60000")
    res = coordinator.confirm_and_execute(_make_confirmation(plan, confirmation_id="c-t1", callback_token_id="tok-t1"), rules=BTC_RULES)

    assert res.state == TradeOrderState.FILLED
    assert res.reconcile_required is False
    assert res.journal_link_id is not None
    assert len(transport.submit_requests) == 1
    assert len(transport.query_calls) == 1
    assert transport.query_calls[0]["client_order_id"] == make_client_order_id("intent-timeout-1", 1, 0, "ENTRY")

    # 4b. Ambiguous ack where query ALSO times out -> remains UNKNOWN + reconcile_required=True;
    #     later reconcile_intent resolves via query only (never resubmits).
    query_attempts = {"n": 0}

    def ambiguous_submit(req: TradeOrderRequestV1) -> TradeOrderAckV1:
        return TradeOrderAckV1(status="UNKNOWN", client_order_id=req.client_order_id, ambiguous=True)

    def flaky_query(_sym: str, cid: str | None, _eid: str | None, _algo: bool) -> TradeOrderAckV1:
        query_attempts["n"] += 1
        if query_attempts["n"] == 1:
            raise TimeoutError("query timeout")
        return TradeOrderAckV1(
            status="NOT_FOUND",
            client_order_id=cid or "",
            error_code="ORDER_DOES_NOT_EXIST",
        )

    transport2 = StubTransport(on_submit=ambiguous_submit, on_query=flaky_query)
    coord2 = TradeCoordinator(store, transport2, mode=TradeMode.SIMULATION, clock_ms=FakeClock())
    intent2 = _make_open_intent(intent_id="intent-ambig-2", tp_targets=(), sl_price=None)
    plan2 = coord2.preview_intent(intent2, BTC_RULES, reference_price="60000")
    res2 = coord2.confirm_and_execute(_make_confirmation(plan2, confirmation_id="c-t2", callback_token_id="tok-t2"), rules=BTC_RULES)
    assert res2.state == TradeOrderState.UNKNOWN
    assert res2.reconcile_required is True
    assert len(transport2.submit_requests) == 1
    assert len(transport2.query_calls) == 1

    # Reconcile later: resolves NOT_FOUND -> REJECTED without ever resubmitting
    rec2 = coord2.reconcile_intent(intent2.intent_id, intent2.revision)
    assert rec2.state == TradeOrderState.REJECTED
    assert rec2.reconcile_required is False
    assert len(transport2.submit_requests) == 1
    assert len(transport2.query_calls) == 2

    # 4c. AMEND_ORDER timeout queries by target_client_order_id / target_order_id
    def timeout_amend(*_args: Any) -> TradeOrderAckV1:
        raise TimeoutError("amend timeout")

    def query_amended(_sym: str, cid: str | None, eid: str | None, _algo: bool) -> TradeOrderAckV1:
        return TradeOrderAckV1(
            status="NEW",
            exchange_order_id=eid or "EXCH-ORIG-99",
            client_order_id=cid or "",
            executed_qty="0",
            avg_price="59500",
        )

    transport3 = StubTransport(on_amend=timeout_amend, on_query=query_amended)
    coord3 = TradeCoordinator(store, transport3, mode=TradeMode.SIMULATION, clock_ms=FakeClock())
    amend_intent = _make_open_intent(
        intent_id="intent-amend-1",
        action=TradeAction.AMEND_ORDER,
        order_type="LIMIT",
        quantity="0.5",
        price="59500",
        tp_targets=(),
        sl_price=None,
        target_order_id="EXCH-ORIG-99",
        target_client_order_id="orig-cid-99",
    )
    amend_plan = coord3.preview_intent(amend_intent, BTC_RULES)
    assert amend_plan.valid is True
    amend_res = coord3.confirm_and_execute(
        _make_confirmation(amend_plan, confirmation_id="c-am1", callback_token_id="tok-am1"),
        rules=BTC_RULES,
    )
    assert amend_res.state == TradeOrderState.ACKNOWLEDGED
    assert len(transport3.amend_calls) == 1
    assert len(transport3.query_calls) == 1
    assert transport3.query_calls[0]["client_order_id"] == "orig-cid-99"
    assert transport3.query_calls[0]["exchange_order_id"] == "EXCH-ORIG-99"


# ---------------------------------------------------------------------------
# Invariant 5: ACKNOWLEDGED Strictly Distinct From FILLED
# ---------------------------------------------------------------------------


def test_invariant5_acknowledged_strictly_distinct_from_filled(tmp_path: Path) -> None:
    store = TradeExecutionStore(tmp_path)

    def ack_resting_limit(req: TradeOrderRequestV1) -> TradeOrderAckV1:
        return TradeOrderAckV1(
            status="NEW",
            exchange_order_id="EXCH-LIM-001",
            client_order_id=req.client_order_id,
            executed_qty="0",
            avg_price=None,
        )

    def query_later_filled(_sym: str, cid: str | None, eid: str | None, _algo: bool) -> TradeOrderAckV1:
        return TradeOrderAckV1(
            status="FILLED",
            exchange_order_id=eid or "EXCH-LIM-001",
            client_order_id=cid or "",
            executed_qty="1",
            avg_price="59000",
        )

    transport = StubTransport(on_submit=ack_resting_limit, on_query=query_later_filled)
    coordinator = TradeCoordinator(store, transport, mode=TradeMode.SIMULATION, clock_ms=FakeClock())

    intent = _make_open_intent(
        intent_id="intent-limit-ack",
        order_type="LIMIT",
        price="59000",
        quantity="1.0",
    )
    plan = coordinator.preview_intent(intent, BTC_RULES)
    assert plan.valid is True
    res = coordinator.confirm_and_execute(_make_confirmation(plan, confirmation_id="c-ack", callback_token_id="tok-ack"), rules=BTC_RULES)

    # Resting LIMIT order is ACKNOWLEDGED, NOT FILLED; TP/SL NOT submitted yet; no journal link yet
    assert res.state == TradeOrderState.ACKNOWLEDGED
    assert res.state != TradeOrderState.FILLED
    assert res.reconcile_required is True
    assert res.journal_link_id is None
    assert len(transport.submit_requests) == 1  # Entry only; no TP/SL prematurely submitted

    # Later reconcile observes FILLED: reports truth including missing deferred protection
    rec = coordinator.reconcile_intent(intent.intent_id, intent.revision)
    assert rec.state == TradeOrderState.FILLED
    assert rec.journal_link_id is not None
    assert rec.partial_failure is True  # Protection legs from plan still need placement
    assert rec.reconcile_required is True
    assert len(transport.submit_requests) == 1


# ---------------------------------------------------------------------------
# Invariant 6: REDUCE_POSITION & CLOSE_POSITION Enforce reduce_only / Capped Qty
# ---------------------------------------------------------------------------


def test_invariant6_reduce_and_close_enforce_reduce_only_and_capped_quantity(tmp_path: Path) -> None:
    store = TradeExecutionStore(tmp_path)
    transport = StubTransport()
    coordinator = TradeCoordinator(store, transport, mode=TradeMode.SIMULATION, clock_ms=FakeClock())

    long_pos = PositionContextV1(
        symbol="BTCUSDT",
        position_qty=Decimal("1.5"),
        position_side="LONG",
        entry_price=Decimal("60000"),
        mark_price=Decimal("61000"),
    )

    # 6a. Enlarging side (BUY on LONG) is rejected at planning
    bad_reduce = _make_open_intent(
        intent_id="intent-bad-reduce",
        action=TradeAction.REDUCE_POSITION,
        side="BUY",
        quantity="0.5",
        tp_targets=(),
        sl_price=None,
    )
    bad_plan = coordinator.preview_intent(bad_reduce, BTC_RULES, position=long_pos)
    assert bad_plan.valid is False
    assert "REDUCE_SIDE_WOULD_ENLARGE_POSITION" in bad_plan.rejection_reasons

    # 6b. Oversized REDUCE_POSITION is capped to open position (1.5) and forced reduce_only=True
    oversized_reduce = _make_open_intent(
        intent_id="intent-cap-reduce",
        action=TradeAction.REDUCE_POSITION,
        side="SELL",
        quantity="5.0",
        tp_targets=(),
        sl_price=None,
    )
    cap_plan = coordinator.preview_intent(oversized_reduce, BTC_RULES, position=long_pos)
    assert cap_plan.valid is True
    assert cap_plan.risk_direction == "REDUCING"
    assert cap_plan.legs[0].quantity == Decimal("1.5")
    assert cap_plan.legs[0].reduce_only is True
    assert "REDUCE_QTY_CAPPED_TO_POSITION" in cap_plan.validation.warnings

    # Even if the live position shrank to 0.6 before execution, coordinator re-caps to 0.6!
    shrunk_pos = PositionContextV1(
        symbol="BTCUSDT",
        position_qty=Decimal("0.6"),
        position_side="LONG",
        mark_price=Decimal("61000"),
    )
    res = coordinator.confirm_and_execute(
        _make_confirmation(cap_plan, confirmation_id="c-red-1", callback_token_id="tok-red-1"),
        rules=BTC_RULES,
        position=shrunk_pos,
    )
    assert res.state == TradeOrderState.FILLED
    assert len(transport.submit_requests) == 1
    assert transport.submit_requests[0].reduce_only is True
    assert transport.submit_requests[0].side == "SELL"
    assert transport.submit_requests[0].quantity == "0.6"

    # 6c. CLOSE_POSITION caps to exact open position and enforces reduce_only=True
    close_intent = _make_open_intent(
        intent_id="intent-close-1",
        action=TradeAction.CLOSE_POSITION,
        side="SELL",
        quantity="10.0",
        tp_targets=(),
        sl_price=None,
    )
    close_plan = coordinator.preview_intent(close_intent, BTC_RULES, position=shrunk_pos)
    assert close_plan.valid is True
    assert close_plan.legs[0].quantity == Decimal("0.6")
    assert close_plan.legs[0].reduce_only is True
    assert "CLOSE_QTY_CAPPED_TO_POSITION" in close_plan.validation.warnings

    # If position disappeared before execution, fail closed with zero transport call
    flat_pos = PositionContextV1(symbol="BTCUSDT", position_qty=Decimal("0"), position_side=None)
    with pytest.raises(TradeExecutionError) as exc_info:
        coordinator.confirm_and_execute(
            _make_confirmation(close_plan, confirmation_id="c-cls-1", callback_token_id="tok-cls-1"),
            rules=BTC_RULES,
            position=flat_pos,
        )
    assert exc_info.value.code == "NO_OPEN_POSITION_TO_REDUCE"
    assert len(transport.submit_requests) == 1


# ---------------------------------------------------------------------------
# Invariant 7: Protective TP/SL Sizing Against Actual Confirmed Quantity (Partial Fills)
# ---------------------------------------------------------------------------


def test_invariant7_protective_tp_sl_sized_to_actual_partial_fill_qty(tmp_path: Path) -> None:
    store = TradeExecutionStore(tmp_path)

    def partial_fill_entry(req: TradeOrderRequestV1) -> TradeOrderAckV1:
        if not req.is_algo:
            return TradeOrderAckV1(
                status="PARTIALLY_FILLED",
                exchange_order_id="EXCH-PF-ENTRY",
                client_order_id=req.client_order_id,
                executed_qty="0.4",
                avg_price="60000",
            )
        return TradeOrderAckV1(
            status="NEW",
            exchange_order_id=f"EXCH-PF-{req.order_type}-{req.stop_price}",
            client_order_id=req.client_order_id,
            executed_qty="0",
        )

    transport = StubTransport(on_submit=partial_fill_entry)
    coordinator = TradeCoordinator(store, transport, mode=TradeMode.SIMULATION, clock_ms=FakeClock())

    intent = _make_open_intent(
        intent_id="intent-partial-fill",
        quantity="1.0",
        tp_targets=(
            {"price": "63000", "fraction": "0.5", "label": "TP1"},
            {"price": "66000", "fraction": "0.5", "label": "TP2"},
        ),
        sl_price="58000",
    )
    plan = coordinator.preview_intent(intent, BTC_RULES, reference_price="60000")
    assert plan.valid is True
    res = coordinator.confirm_and_execute(
        _make_confirmation(plan, confirmation_id="c-pf-1", callback_token_id="tok-pf-1"),
        rules=BTC_RULES,
    )

    assert res.state == TradeOrderState.PARTIALLY_FILLED
    assert res.partial_failure is False
    assert res.reconcile_required is True  # Entry is still only partially filled
    assert len(transport.submit_requests) == 4  # Entry + TP1 + TP2 + SL

    entry_req, tp1_req, tp2_req, sl_req = transport.submit_requests
    assert entry_req.quantity == "1"
    assert tp1_req.is_algo is True and tp1_req.reduce_only is True and tp1_req.quantity == "0.2"
    assert tp2_req.is_algo is True and tp2_req.reduce_only is True and tp2_req.quantity == "0.2"
    assert sl_req.is_algo is True and sl_req.reduce_only is True and sl_req.quantity == "0.4"
    assert Decimal(tp1_req.quantity) + Decimal(tp2_req.quantity) == Decimal("0.4")

    # Tiny partial fill == min_qty consolidates onto primary TP1 rather than farthest TP2
    prot_only = tuple(leg for leg in plan.legs if leg.role in ("TP", "SL"))
    tiny_resized = size_protective_legs_for_filled_qty(prot_only, Decimal("0.001"), BTC_RULES)
    assert len(tiny_resized) == 2
    assert tiny_resized[0].role == "TP" and tiny_resized[0].label == "TP1" and tiny_resized[0].quantity == Decimal("0.001")
    assert tiny_resized[1].role == "SL" and tiny_resized[1].quantity == Decimal("0.001")


# ---------------------------------------------------------------------------
# Invariant 8: Non-Atomic Entry + Protection Partial Failure Truthful Reporting
# ---------------------------------------------------------------------------


def test_invariant8_non_atomic_entry_and_protection_reports_partial_failure_truthfully(tmp_path: Path) -> None:
    store = TradeExecutionStore(tmp_path)

    def reject_stop_loss(req: TradeOrderRequestV1) -> TradeOrderAckV1:
        if not req.is_algo:
            return TradeOrderAckV1(
                status="FILLED",
                exchange_order_id="EXCH-NA-ENTRY",
                client_order_id=req.client_order_id,
                executed_qty=req.quantity,
                avg_price="60000",
            )
        if req.order_type == "STOP_MARKET":
            return TradeOrderAckV1(
                status="REJECTED",
                client_order_id=req.client_order_id,
                error_code="ALGO_TRIGGER_IMMEDIATE",
            )
        return TradeOrderAckV1(
            status="NEW",
            exchange_order_id="EXCH-NA-TP1",
            client_order_id=req.client_order_id,
            executed_qty="0",
        )

    transport = StubTransport(on_submit=reject_stop_loss)
    coordinator = TradeCoordinator(store, transport, mode=TradeMode.SIMULATION, clock_ms=FakeClock())
    intent = _make_open_intent(
        intent_id="intent-partial-fail",
        tp_targets=({"price": "63000", "fraction": "1", "label": "TP1"},),
        sl_price="58000",
    )
    plan = coordinator.preview_intent(intent, BTC_RULES, reference_price="60000")
    res = coordinator.confirm_and_execute(
        _make_confirmation(plan, confirmation_id="c-pf8", callback_token_id="tok-pf8"),
        rules=BTC_RULES,
    )

    assert res.state == TradeOrderState.FILLED
    assert res.partial_failure is True
    assert res.reconcile_required is True
    assert res.journal_link_id is not None
    assert "PARTIAL_FAILURE" in res.message
    assert "NOT fully protected" in res.message
    assert [leg.state for leg in res.leg_results] == [
        TradeOrderState.FILLED,
        TradeOrderState.ACKNOWLEDGED,
        TradeOrderState.REJECTED,
    ]


# ---------------------------------------------------------------------------
# Invariant 9: REPLACE_TP_SL Ordering & Unguarded Window Reporting
# ---------------------------------------------------------------------------


def test_invariant9_replace_tp_sl_submits_new_before_canceling_old_and_reports_unguarded_window(tmp_path: Path) -> None:
    store = TradeExecutionStore(tmp_path)
    pos = PositionContextV1(
        symbol="BTCUSDT",
        position_qty=Decimal("1.0"),
        position_side="LONG",
        entry_price=Decimal("60000"),
        mark_price=Decimal("61000"),
        existing_protection_order_ids=("OLD-TP-1", "OLD-SL-1"),
    )

    # 9a. Overlap supported (default): ALL replacement submits confirm BEFORE any old stop cancel!
    transport_ok = StubTransport()
    coord_ok = TradeCoordinator(store, transport_ok, mode=TradeMode.SIMULATION, clock_ms=FakeClock())
    intent_ok = _make_open_intent(
        intent_id="intent-replace-ok",
        action=TradeAction.REPLACE_TP_SL,
        side="SELL",
        quantity="1.0",
        tp_targets=({"price": "65000", "fraction": "1", "label": "TP_NEW"},),
        sl_price="59500",
        existing_protection_order_ids=("OLD-TP-1", "OLD-SL-1"),
    )
    plan_ok = coord_ok.preview_intent(intent_ok, BTC_RULES, position=pos)
    assert plan_ok.valid is True
    res_ok = coord_ok.confirm_and_execute(
        _make_confirmation(plan_ok, confirmation_id="c-rep-ok", callback_token_id="tok-rep-ok"),
        rules=BTC_RULES,
        position=pos,
    )
    assert res_ok.state == TradeOrderState.ACKNOWLEDGED
    assert res_ok.partial_failure is False
    assert res_ok.unguarded_window is False
    event_kinds = [kind for kind, _ in transport_ok.events]
    assert event_kinds == ["submit", "submit", "cancel", "cancel"]
    assert [c["exchange_order_id"] for c in transport_ok.cancel_calls] == ["OLD-TP-1", "OLD-SL-1"]

    # 9b. Replacement SL rejected -> old stops are NEVER canceled!
    def fail_new_sl(req: TradeOrderRequestV1) -> TradeOrderAckV1:
        if req.order_type == "STOP_MARKET":
            return TradeOrderAckV1(status="REJECTED", client_order_id=req.client_order_id, error_code="SL_REJECTED")
        return TradeOrderAckV1(status="NEW", exchange_order_id="NEW-TP-1", client_order_id=req.client_order_id)

    transport_fail = StubTransport(on_submit=fail_new_sl)
    coord_fail = TradeCoordinator(store, transport_fail, mode=TradeMode.SIMULATION, clock_ms=FakeClock())
    intent_fail = _make_open_intent(
        intent_id="intent-replace-fail",
        action=TradeAction.REPLACE_TP_SL,
        side="SELL",
        quantity="1.0",
        tp_targets=({"price": "65000", "fraction": "1", "label": "TP_NEW"},),
        sl_price="59500",
        existing_protection_order_ids=("OLD-TP-2", "OLD-SL-2"),
    )
    plan_fail = coord_fail.preview_intent(intent_fail, BTC_RULES, position=pos)
    res_fail = coord_fail.confirm_and_execute(
        _make_confirmation(plan_fail, confirmation_id="c-rep-fail", callback_token_id="tok-rep-fail"),
        rules=BTC_RULES,
        position=pos,
    )
    assert res_fail.state == TradeOrderState.REJECTED
    assert res_fail.unguarded_window is False
    assert res_fail.partial_failure is True  # New TP was accepted while new SL failed
    assert len(transport_fail.cancel_calls) == 0  # Old stops strictly preserved
    assert "old protection was NOT canceled" in res_fail.message

    # 9c. Overlap unsupported without explicit cancel-first permission -> fail closed, old stops untouched
    transport_no_ov = StubTransport()
    coord_no_ov = TradeCoordinator(store, transport_no_ov, mode=TradeMode.SIMULATION, clock_ms=FakeClock())
    intent_no_ov = _make_open_intent(
        intent_id="intent-replace-no-ov",
        action=TradeAction.REPLACE_TP_SL,
        side="SELL",
        quantity="1.0",
        tp_targets=({"price": "65000", "fraction": "1"},),
        sl_price="59500",
        existing_protection_order_ids=("OLD-SL-3",),
    )
    plan_no_ov = coord_no_ov.preview_intent(intent_no_ov, BTC_RULES, position=pos)
    res_no_ov = coord_no_ov.confirm_and_execute(
        _make_confirmation(plan_no_ov, confirmation_id="c-rep-noov", callback_token_id="tok-rep-noov"),
        rules=BTC_RULES,
        position=pos,
        supports_overlap_replace=False,
        allow_unguarded_cancel_first=False,
    )
    assert res_no_ov.state == TradeOrderState.REJECTED
    assert res_no_ov.unguarded_window is False
    assert transport_no_ov.events == []

    # 9d. Overlap unsupported WITH explicit cancel-first permission -> explicitly reports unguarded_window=True
    transport_ug = StubTransport()
    coord_ug = TradeCoordinator(store, transport_ug, mode=TradeMode.SIMULATION, clock_ms=FakeClock())
    intent_ug = _make_open_intent(
        intent_id="intent-replace-ug",
        action=TradeAction.REPLACE_TP_SL,
        side="SELL",
        quantity="1.0",
        tp_targets=({"price": "65000", "fraction": "1"},),
        sl_price="59500",
        existing_protection_order_ids=("OLD-SL-4",),
    )
    plan_ug = coord_ug.preview_intent(intent_ug, BTC_RULES, position=pos)
    res_ug = coord_ug.confirm_and_execute(
        _make_confirmation(plan_ug, confirmation_id="c-rep-ug", callback_token_id="tok-rep-ug"),
        rules=BTC_RULES,
        position=pos,
        supports_overlap_replace=False,
        allow_unguarded_cancel_first=True,
    )
    assert res_ug.state == TradeOrderState.ACKNOWLEDGED
    assert res_ug.unguarded_window is True
    assert "UNGUARDED_WINDOW" in res_ug.message
    assert [kind for kind, _ in transport_ug.events] == ["cancel", "submit", "submit"]

    # 9e. Position shrunk below min_qty at execution time -> never cancels old stops without replacement
    transport_tiny = StubTransport()
    coord_tiny = TradeCoordinator(store, transport_tiny, mode=TradeMode.SIMULATION, clock_ms=FakeClock())
    intent_tiny = _make_open_intent(
        intent_id="intent-replace-tiny",
        action=TradeAction.REPLACE_TP_SL,
        side="SELL",
        quantity="1.0",
        tp_targets=({"price": "65000", "fraction": "1"},),
        sl_price="59500",
        existing_protection_order_ids=("OLD-SL-5",),
    )
    plan_tiny = coord_tiny.preview_intent(intent_tiny, BTC_RULES, position=pos)
    dust_pos = PositionContextV1(symbol="BTCUSDT", position_qty=Decimal("0.0001"), position_side="LONG")
    res_tiny = coord_tiny.confirm_and_execute(
        _make_confirmation(plan_tiny, confirmation_id="c-rep-tiny", callback_token_id="tok-rep-tiny"),
        rules=BTC_RULES,
        position=dust_pos,
    )
    assert res_tiny.state == TradeOrderState.REJECTED
    assert res_tiny.unguarded_window is False
    assert transport_tiny.events == []


# ---------------------------------------------------------------------------
# Invariant 10: Restart Recovery Inspects SUBMITTING / UNKNOWN and Reconciles Only
# ---------------------------------------------------------------------------


def test_invariant10_restart_recovery_reconciles_persisted_submitting_and_unknown_without_resubmit(
    tmp_path: Path,
) -> None:
    db_dir = tmp_path / "state"
    store1 = TradeExecutionStore(db_dir)
    clock = FakeClock()

    # Intent A: crash left leg in SUBMITTING (with planned protection never yet submitted)
    intent_a = _make_open_intent(intent_id="intent-crash-a", quantity="1.0")
    coord1 = TradeCoordinator(store1, StubTransport(), mode=TradeMode.SIMULATION, clock_ms=clock)
    plan_a = coord1.preview_intent(intent_a, BTC_RULES, reference_price="60000")
    conf_a = _make_confirmation(plan_a, confirmation_id="c-crash-a", callback_token_id="tok-crash-a")
    store1.record_confirmation(
        conf_a,
        account_scope=plan_a.account_scope,
        symbol=plan_a.symbol,
        action=plan_a.action,
        legs_sha256=plan_a.legs_sha256,
        mode=TradeMode.SIMULATION,
        now_ms=clock(),
    )
    cid_a = make_client_order_id(intent_a.intent_id, intent_a.revision, 0, "ENTRY")
    store1.persist_leg_submitting(
        intent_id=intent_a.intent_id,
        revision=intent_a.revision,
        leg_index=0,
        role="ENTRY",
        client_order_id=cid_a,
        symbol="BTCUSDT",
        side="BUY",
        position_side="BOTH",
        order_type="MARKET",
        requested_qty="1",
        price=None,
        stop_price=None,
        reduce_only=False,
        time_in_force=None,
        is_algo=False,
        target_order_id=None,
        mode=TradeMode.SIMULATION,
        now_ms=clock(),
    )

    # Intent B: crash left leg in UNKNOWN (no attached protection)
    intent_b = _make_open_intent(intent_id="intent-crash-b", quantity="0.5", tp_targets=(), sl_price=None)
    plan_b = coord1.preview_intent(intent_b, BTC_RULES, reference_price="60000")
    conf_b = _make_confirmation(plan_b, confirmation_id="c-crash-b", callback_token_id="tok-crash-b")
    store1.record_confirmation(
        conf_b,
        account_scope=plan_b.account_scope,
        symbol=plan_b.symbol,
        action=plan_b.action,
        legs_sha256=plan_b.legs_sha256,
        mode=TradeMode.SIMULATION,
        now_ms=clock(),
    )
    cid_b = make_client_order_id(intent_b.intent_id, intent_b.revision, 0, "ENTRY")
    store1.persist_leg_submitting(
        intent_id=intent_b.intent_id,
        revision=intent_b.revision,
        leg_index=0,
        role="ENTRY",
        client_order_id=cid_b,
        symbol="BTCUSDT",
        side="BUY",
        position_side="BOTH",
        order_type="MARKET",
        requested_qty="0.5",
        price=None,
        stop_price=None,
        reduce_only=False,
        time_in_force=None,
        is_algo=False,
        target_order_id=None,
        mode=TradeMode.SIMULATION,
        now_ms=clock(),
    )
    store1.update_leg_state(
        client_order_id=cid_b,
        state=TradeOrderState.UNKNOWN,
        ambiguous=True,
        reason="CRASH_AFTER_TIMEOUT",
        now_ms=clock(),
    )

    # Simulate process restart with fresh store & coordinator instances
    store2 = TradeExecutionStore(db_dir)

    def recovery_query(_sym: str, cid: str | None, _eid: str | None, _algo: bool) -> TradeOrderAckV1:
        if cid == cid_a:
            return TradeOrderAckV1(
                status="FILLED",
                exchange_order_id="EXCH-CRASH-A",
                client_order_id=cid_a,
                executed_qty="1",
                avg_price="60250",
            )
        if cid == cid_b:
            return TradeOrderAckV1(
                status="CANCELED",
                exchange_order_id="EXCH-CRASH-B",
                client_order_id=cid_b,
                executed_qty="0",
            )
        raise AssertionError(f"unexpected query cid={cid}")

    recovery_transport = StubTransport(on_query=recovery_query)
    coord2 = TradeCoordinator(store2, recovery_transport, mode=TradeMode.SIMULATION, clock_ms=clock)
    recovered = coord2.recover_unresolved()

    # Zero order submissions/cancels/amends during recovery — query-only reconciliation!
    assert recovery_transport.submit_requests == []
    assert recovery_transport.cancel_calls == []
    assert recovery_transport.amend_calls == []
    assert len(recovery_transport.query_calls) == 2

    by_id = {r.intent_id: r for r in recovered}
    assert set(by_id) == {"intent-crash-a", "intent-crash-b"}

    # Intent A filled, and because planned TP/SL were never submitted before crash, truthful partial_failure=True
    assert by_id["intent-crash-a"].state == TradeOrderState.FILLED
    assert by_id["intent-crash-a"].journal_link_id is not None
    assert by_id["intent-crash-a"].partial_failure is True
    assert by_id["intent-crash-a"].reconcile_required is True
    assert "NOT fully protected" in by_id["intent-crash-a"].message

    # Intent B canceled cleanly
    assert by_id["intent-crash-b"].state == TradeOrderState.CANCELED
    assert by_id["intent-crash-b"].partial_failure is False
    assert by_id["intent-crash-b"].reconcile_required is False

    # Second restart recovery finds nothing left unresolved and makes zero transport calls
    assert coord2.recover_unresolved() == []
    assert len(recovery_transport.query_calls) == 2


# ---------------------------------------------------------------------------
# Remaining Actions, Hedge Mode, Store Transitions, & Dust Partial-Fill Guard
# ---------------------------------------------------------------------------


def test_add_cancel_set_tp_sl_hedge_mode_and_store_state_machine_guards(tmp_path: Path) -> None:
    store = TradeExecutionStore(tmp_path)
    transport = StubTransport()
    coordinator = TradeCoordinator(store, transport, mode=TradeMode.SIMULATION, clock_ms=FakeClock())

    # ADD_POSITION in HEDGE mode sizes attached protection to existing + filled qty
    hedge_pos = PositionContextV1(
        symbol="BTCUSDT",
        position_qty=Decimal("0.5"),
        position_side="LONG",
        entry_price=Decimal("60000"),
        mark_price=Decimal("60500"),
        position_mode="HEDGE",
        account_mode="MULTI_ASSET",
    )
    add_intent = _make_open_intent(
        intent_id="intent-add-hedge",
        action=TradeAction.ADD_POSITION,
        side="BUY",
        quantity="0.5",
        position_side="LONG",
        tp_targets=({"price": "64000", "fraction": "1", "label": "TP1"},),
        sl_price="58500",
    )
    add_plan = coordinator.preview_intent(add_intent, BTC_RULES, position=hedge_pos)
    assert add_plan.valid is True
    assert add_plan.position_mode == "HEDGE"
    assert add_plan.account_mode == "MULTI_ASSET"
    assert add_plan.legs[0].position_side == "LONG"
    add_res = coordinator.confirm_and_execute(
        _make_confirmation(add_plan, confirmation_id="c-add", callback_token_id="tok-add"),
        rules=BTC_RULES,
        position=hedge_pos,
    )
    assert add_res.state == TradeOrderState.FILLED
    assert add_res.partial_failure is False
    # TP and SL sized to existing 0.5 + added 0.5 = 1
    assert transport.submit_requests[1].quantity == "1"
    assert transport.submit_requests[2].quantity == "1"
    assert transport.submit_requests[2].position_side == "LONG"

    # SET_TP_SL on existing position
    set_intent = _make_open_intent(
        intent_id="intent-set-tpsl",
        action=TradeAction.SET_TP_SL,
        side="SELL",
        quantity="1.0",
        tp_targets=({"price": "65000", "fraction": "1"},),
        sl_price="59000",
    )
    set_plan = coordinator.preview_intent(set_intent, BTC_RULES, position=hedge_pos)
    assert set_plan.valid is True
    assert set_plan.risk_direction == "REDUCING"
    set_res = coordinator.confirm_and_execute(
        _make_confirmation(set_plan, confirmation_id="c-set", callback_token_id="tok-set"),
        rules=BTC_RULES,
        position=hedge_pos,
    )
    assert set_res.state == TradeOrderState.ACKNOWLEDGED
    assert set_res.partial_failure is False

    # CANCEL_ORDER
    cancel_intent = _make_open_intent(
        intent_id="intent-cancel-1",
        action=TradeAction.CANCEL_ORDER,
        side="BUY",
        order_type="LIMIT",
        quantity="0",
        tp_targets=(),
        sl_price=None,
        target_order_id="EXCH-OPEN-77",
    )
    cancel_plan = coordinator.preview_intent(cancel_intent, BTC_RULES)
    assert cancel_plan.valid is True
    assert cancel_plan.risk_direction == "REDUCING"
    cancel_res = coordinator.confirm_and_execute(
        _make_confirmation(cancel_plan, confirmation_id="c-can", callback_token_id="tok-can"),
        rules=BTC_RULES,
    )
    assert cancel_res.state == TradeOrderState.CANCELED
    assert len(transport.cancel_calls) == 1
    assert transport.cancel_calls[0]["exchange_order_id"] == "EXCH-OPEN-77"

    # Illegal terminal state transition (FILLED -> SUBMITTING) fails closed in store
    with pytest.raises(TradeExecutionError) as exc_info:
        store.update_intent_state(
            add_intent.intent_id,
            add_intent.revision,
            TradeOrderState.SUBMITTING,
            reason="ILLEGAL_REGRESSION",
            now_ms=1_760_000_999_000,
        )
    assert exc_info.value.code == "TRADE_INVALID_STATE_TRANSITION"


def test_partial_fill_below_min_qty_reports_partial_failure_without_zero_qty_protection(tmp_path: Path) -> None:
    store = TradeExecutionStore(tmp_path)

    def dust_fill(req: TradeOrderRequestV1) -> TradeOrderAckV1:
        return TradeOrderAckV1(
            status="PARTIALLY_FILLED",
            exchange_order_id="EXCH-DUST-1",
            client_order_id=req.client_order_id,
            executed_qty="0.0005",
            avg_price="60000",
        )

    transport = StubTransport(on_submit=dust_fill)
    coordinator = TradeCoordinator(store, transport, mode=TradeMode.SIMULATION, clock_ms=FakeClock())
    intent = _make_open_intent(
        intent_id="intent-dust-fill",
        quantity="0.1",
        tp_targets=({"price": "63000", "fraction": "1"},),
        sl_price="58000",
    )
    plan = coordinator.preview_intent(intent, BTC_RULES, reference_price="60000")
    res = coordinator.confirm_and_execute(
        _make_confirmation(plan, confirmation_id="c-dust", callback_token_id="tok-dust"),
        rules=BTC_RULES,
    )
    assert res.state == TradeOrderState.PARTIALLY_FILLED
    assert res.partial_failure is True
    assert res.reconcile_required is True
    assert "PROTECTION_BELOW_MIN_QTY" in res.message
    assert len(transport.submit_requests) == 1

