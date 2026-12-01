"""Offline regressions for Sol's six Wave II-B1 integration findings."""

from dataclasses import replace
from decimal import Decimal
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

import pytest

from quant_agent_bridge.candidate_events import classify_candidate_events
from quant_agent_bridge.event_advisory import (
    DELIVERY_LABEL_FALLBACK, FIXTURE_MODEL, BackendReply, FixtureAdvisoryV2Backend,
    NativeHermesAdvisoryBackend, advisory_prompt_v2, build_authoritative_numbers, verify_advisory_v2,
)
from quant_agent_bridge.event_llm_gate import EventAdvisoryGate, EventAdvisoryPolicy
from quant_agent_bridge.opportunity_watchlist import WATCHLIST_DB, OpportunityWatchlist
from quant_agent_bridge.review_privacy import redact_query
from quant_core.account_context import OpenOrderSnapshotV1, OpenOrdersSnapshotV1, fetch_open_orders
from quant_core.collector import ORIGIN_FIXTURE, QA
from quant_core.event_bus import EventBus
from quant_core.model import digest
from quant_core.monitoring_contracts import LockedAccountContextProvider, utc_timestamp
from quant_core.opportunity_triage import TriageCandidate
from quant_core.portfolio_risk import InstrumentConstraints, OwnerRiskPolicy
from quant_core.position_guardian import ManualTradePlan, PositionGuardian
from quant_core.prospective_scorecard import SIGNALS
from quant_transport import layer2
from quant_transport.layer2_store import Layer2Store
from quant_transport.routes import TIME

from test_i1_monitoring import TICK, radar_response
from test_i2_event_llm_gate import BUS_POLICY, NOW
from test_i3_layer2_readonly_account import Clock, approval_policy
from test_runtime import pki  # noqa: F401
from test_w2b1_triage_sizing_llm_guardian import (
    _assessment, _fresh_account, _open_orders_venue, _orders, _pos, _size, _triage_card,
)
from test_w2c_multi_strategy_shadow import _trend_inputs

INSTRUMENT = InstrumentConstraints("0.01", "0.01", "0.01", "10")
POSITION = _pos("BTCUSDT", "2", "100", "100", "200", side="LONG")
ACCOUNT = _fresh_account(gross="200", net="200", lev="0.02", count=1)
LOCKED_CONTEXT = LockedAccountContextProvider().read()
POLICY = EventAdvisoryPolicy(enabled=True, advisory_version="v2", max_input_tokens=16_384, max_output_tokens=2048)


def _stop(**changes):
    return OpenOrderSnapshotV1(**({
        "order_id": "protective-7", "symbol": "BTCUSDT", "side": "SELL", "order_type": "STOP_MARKET",
        "category": "NORMAL", "reduce_only": True, "price": None, "stop_price": "95",
        "orig_qty": "2", "status": "NEW", "updated_utc": utc_timestamp(NOW),
        "position_side": "LONG", "executed_qty": "0", "remaining_qty": "2", "close_position": False,
    } | changes))


@pytest.mark.parametrize("snapshot,observed", [
    (_orders(_stop(), algo="UNSUPPORTED"), (_stop(),)),
    (_orders(_stop(category="ALGO"), normal="UNSUPPORTED"), (_stop(category="ALGO"),)),
    (_orders(_stop(), algo="UNQUERIED"), (_stop(),)),
    (_orders(_stop(), now=NOW - 120_001), (_stop(),)),
    (OpenOrdersSnapshotV1(None, "OK", "OK"), ()),
    (None, ()),
])
def test_f01_incomplete_visibility_dominates_observed_stop(snapshot, observed):
    report = PositionGuardian().evaluate(now_ms=NOW, account=ACCOUNT, positions=(POSITION,), open_orders=snapshot)
    position, = report.evaluated_positions
    assert position.protection_status == "PROTECTION_UNKNOWN"
    assert position.exchange_observed_orders == observed
    assert all(alert.alert_type != "MISSING_PROTECTIVE_STOP" for alert in report.alerts)


def test_f01_remaining_quantity_close_all_and_exact_hedge_leg():
    short = _pos("BTCUSDT", "-4", "100", "100", "-400", side="SHORT")
    account = _fresh_account(gross="600", net="-200", lev="0.06", count=2)
    partially_filled = _stop(executed_qty="1.5", remaining_qty="0.5", status="PARTIALLY_FILLED")
    wrong_leg = _stop(order_id="other-leg", position_side="SHORT", orig_qty="4", remaining_qty="4")
    close_short = _stop(side="BUY", position_side="SHORT", category="ALGO", stop_price="105", reduce_only=False,
                        close_position=True, orig_qty="0", remaining_qty="0")
    wrong_mode = _stop(order_id="one-way", position_side="BOTH")
    report = PositionGuardian().evaluate(
        now_ms=NOW, account=account, positions=(POSITION, short),
        open_orders=_orders(partially_filled, wrong_leg, close_short, wrong_mode),
    )
    long_status, short_status = report.evaluated_positions
    assert long_status.exchange_observed_orders == (partially_filled,)
    assert long_status.protection_status == "PARTIAL_PROTECTION"
    assert short_status.exchange_observed_orders == (close_short,)
    assert short_status.protection_status == "EXCHANGE_PROTECTED"
    assert not close_short.reduce_only
    enough = _stop(order_id="extra", category="ALGO", orig_qty="1.5", remaining_qty="1.5")
    report = PositionGuardian().evaluate(
        now_ms=NOW, account=account, positions=(POSITION, short), open_orders=_orders(partially_filled, enough),
    )
    assert [row.protection_status for row in report.evaluated_positions] == ["EXCHANGE_PROTECTED", "UNPROTECTED"]
    one_way = replace(POSITION, side="BOTH")
    report = PositionGuardian().evaluate(
        now_ms=NOW, account=ACCOUNT, positions=(one_way,), open_orders=_orders(wrong_mode),
    )
    assert report.evaluated_positions[0].exchange_observed_orders == (wrong_mode,)


def test_f01_https_normal_unsupported_preserves_conditional_source(private_state, pki):
    clock = Clock()
    ca, leaves = pki
    algo = [{
        "algoId": 7, "symbol": "BTCUSDT", "positionSide": "LONG", "side": "SELL",
        "orderType": "STOP_MARKET", "algoStatus": "NEW", "triggerPrice": "95",
        "quantity": "2", "closePosition": False, "updateTime": NOW,
    }]
    with _open_orders_venue(
        leaves["good"], clock, normal_orders=[], normal_status=404, algo_orders=algo,
    ) as (port, calls, _):
        snapshot = fetch_open_orders(
            approval_policy(private_state, ca, port, clock),
            Layer2Store(private_state / "orders.sqlite"), clock=clock,
        )
    assert calls == [("GET", path, True) for path in (TIME, layer2.OPEN_ORDERS, layer2.OPEN_ALGO_ORDERS, TIME)]
    assert (snapshot.normal_orders_status, snapshot.algo_orders_status) == ("UNSUPPORTED", "OK")
    guardian = PositionGuardian().evaluate(
        now_ms=NOW, account=ACCOUNT, positions=(POSITION,), open_orders=snapshot,
    ).evaluated_positions[0]
    assert guardian.protection_status == "PROTECTION_UNKNOWN"
    assert guardian.exchange_observed_categories == ("ALGO",)


def test_f02_sizing_requires_reconciled_fresh_portfolio_and_exchange_protection():
    stop = _stop()
    sizing = {
        "account": ACCOUNT, "positions": (POSITION,), "open_orders": _orders(stop), "now_ms": NOW,
        "symbol": "ETHUSDT", "direction": "LONG", "entry_price": "100", "stop_price": "90",
        "instrument": INSTRUMENT, "policy": OwnerRiskPolicy(),
    }
    assert _size(**sizing).status == "OK"
    cases = [
        ({"open_orders": None}, "OPEN_ORDERS_SNAPSHOT_REQUIRED"),
        ({"open_orders": (stop,)}, "OPEN_ORDERS_SNAPSHOT_REQUIRED"),
        ({"open_orders": _orders()}, "UNPROTECTED"),
        ({"open_orders": _orders(_stop(executed_qty="1", remaining_qty="1"))}, "PARTIAL_PROTECTION"),
        ({"open_orders": _orders(stop, algo="UNSUPPORTED")}, "OPEN_ORDERS_INCOMPLETE"),
        ({"open_orders": _orders(stop, now=NOW - 120_001)}, "OPEN_ORDERS_STALE"),
        ({"open_orders": _orders(stop, stop)}, "OPEN_ORDERS_DUPLICATE"),
        ({"now_ms": NOW + 300_001}, "ACCOUNT_STALE"),
        ({"now_ms": None}, "EVALUATION_CLOCK_REQUIRED"),
        ({"positions": (POSITION, POSITION)}, "POSITIONS_SNAPSHOT_DUPLICATE"),
        ({"positions": ()}, "POSITIONS_SNAPSHOT_INCOMPLETE"),
        ({"positions": (replace(POSITION, notional_usdt="201"),)}, "POSITIONS_EXPOSURE_MISMATCH"),
        ({"stop_price": "90.005"}, "STOP_OFF_TICK_GRID"),
        ({"instrument_leverage": None}, "LEVERAGE_OR_MAINTENANCE_MARGIN_REQUIRED"),
        ({"maintenance_margin_rate": None}, "LEVERAGE_OR_MAINTENANCE_MARGIN_REQUIRED"),
        ({"instrument_leverage": "20"}, "ESTIMATED_LIQUIDATION_BUFFER_INSUFFICIENT"),
        ({"open_orders": _orders(_stop(stop_price="101"))}, "PROTECTIVE_STOP_BREACHED"),
    ]
    for overrides, reason in cases:
        result = _size(**(sizing | overrides))
        assert (result.status, result.reason_code, result.quantity) == ("SIZING_UNAVAILABLE", reason, None)
    plan = ManualTradePlan("BTCUSDT", "LONG", stop_price="95")
    report = PositionGuardian().evaluate(
        now_ms=NOW, account=ACCOUNT, positions=(POSITION,), open_orders=_orders(), manual_plans={plan.symbol: plan},
    )
    assert report.evaluated_positions[0].manual_plan_stop == "95"
    assert report.evaluated_positions[0].protection_status == "UNPROTECTED"
    assert _size(**(sizing | {"open_orders": _orders(), "stop_price": plan.stop_price})).reason_code == "UNPROTECTED"


def _candidate(*, symbol="BTCUSDT", synthetic=False, **kwargs):
    card = _triage_card(symbol=symbol, status="WATCH", **kwargs)
    card["episode_id"] = card["episode"]["episode_id"] = digest(["wave2", symbol, TICK])
    context = radar_response(card, TICK)
    if synthetic:
        card["evidence"] = QA
        card["evaluation_receipt"].update(source_lane=QA, source_origin=ORIGIN_FIXTURE)
        context["context"].update(namespace="RESEARCH_OFFLINE", basis="SYNTHETIC")
    return card, context


def test_f03_run_radar_default_off_and_full_synthetic_https_pipeline(private_state, pki, monkeypatch):
    path = Path(__file__).resolve().parents[2] / "infrastructure/s6-radar/run_radar.py"
    spec = importlib.util.spec_from_file_location("wave2_radar_integration", path)
    runner = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, runner)
    spec.loader.exec_module(runner)
    assert runner.run_field(wave2_offline={"root": private_state, "shadow_inputs": (object(),)}) == {
        "status": "WAVE_II_DEFAULT_OFF",
    }
    assert not list(private_state.iterdir())

    first = _candidate(synthetic=True)
    second = _candidate(symbol="ETHUSDT", synthetic=True, scan=2)
    rejected = _candidate(symbol="SOLUSDT", synthetic=True, stop=None, scan=3)
    candidates = [TriageCandidate(card, context) for card, context in (first, second, rejected)]
    calls_to_model = []
    fixture = FixtureAdvisoryV2Backend()

    def native_turn(prompt, **limits):
        symbol = json.loads(prompt)["event"]["symbol"]
        calls_to_model.append(symbol)
        if symbol == "ETHUSDT":
            raise TimeoutError("synthetic native Hermes timeout")
        return fixture.generate(prompt, **limits)

    clock = Clock()
    ca, leaves = pki
    account_responses = {
        layer2.ACCOUNT: {"multiAssetsMargin": False, "totalMarginBalance": "10000",
                         "totalInitialMargin": "20", "availableBalance": "9980"},
        layer2.BALANCE: [{"asset": "USDT", "availableBalance": "9980"}],
        layer2.POSITION_RISK: [
            {"symbol": "DOGEUSDT", "positionSide": "BOTH", "positionAmt": "2", "notional": "200",
             "entryPrice": "100", "markPrice": "100", "liquidationPrice": "96", "unRealizedProfit": "0"},
        ],
    }
    normal = [{"orderId": 1, "symbol": "DOGEUSDT", "positionSide": "BOTH", "side": "SELL",
               "type": "STOP_MARKET", "status": "NEW", "stopPrice": "98", "origQty": "2",
               "executedQty": "0", "reduceOnly": True, "closePosition": False, "updateTime": NOW}]
    with _open_orders_venue(
        leaves["good"], clock, normal_orders=normal, account_responses=account_responses,
    ) as (port, venue_calls, _):
        options = {
            "enabled": True, "root": private_state, "candidates": candidates, "tick_ms": TICK,
            "clock": clock, "layer2_policy": approval_policy(private_state, ca, port, clock),
            "instrument_terms": {symbol: (INSTRUMENT, "3", "0.005") for symbol in ("BTCUSDT", "ETHUSDT")},
            "advisory_policy": POLICY, "backend": NativeHermesAdvisoryBackend(native_turn),
            "provider_authorized": True, "delivery_authorized": True, "retain_watchlist": True,
        }
        trend = _trend_inputs(tick=TICK)
        for inputs in ((replace(trend, evidence_lane="PERSONAL_PUBLIC_MARKET"),),
                       (replace(trend, cycle_ms=NOW + 1),), (trend, trend)):
            with pytest.raises(ValueError, match="WAVE_II_INVALID_SHADOW_INPUT"):
                runner.run_field(wave2_offline={**options, "shadow_inputs": inputs})
        assert venue_calls == []
        result = runner.run_field(wave2_offline={**options, "shadow_inputs": (trend,)})
    assert venue_calls == [("GET", route, True) for route in (
        TIME, *layer2.FETCH_ORDER, TIME, TIME, layer2.OPEN_ORDERS, layer2.OPEN_ALGO_ORDERS, TIME,
    )]
    assert result["status"] == "WAVE_II_OFFLINE_COMPLETE"
    assert result["shadow_routes"] == {"BTCUSDT": {
        "cycle_ms": TICK, "daily": "TREND_UP", "local": "TREND_UP",
        "strategy_id": "TREND_PULLBACK_SHADOW_V1", "reason": "MATCHED_REGIME",
    }}
    assert {row["symbol"]: row["admitted"] for row in result["assessments"]} == {
        "BTCUSDT": True, "ETHUSDT": True, "SOLUSDT": False,
    }
    with sqlite3.connect(private_state / "prospective_scorecard.sqlite") as db:
        assert db.execute(f"SELECT count(*) FROM {SIGNALS}").fetchone() == (3,)
    assert len(result["sizing"]) == 2
    assert all(row["status"] == "OK" and Decimal(row["existing_portfolio_risk_usdt"]) > 0
               for row in result["sizing"].values())
    assert set(calls_to_model) == {"BTCUSDT", "ETHUSDT"} and len(calls_to_model) == 2
    advisories = {row["advisory"]["symbol"]: row for row in result["advisories"]}
    assert advisories["BTCUSDT"]["card_b"] is not None
    assert advisories["ETHUSDT"]["card_b"] is None
    assert advisories["ETHUSDT"]["reason"] == "BACKEND_TIMEOUT"
    assert advisories["ETHUSDT"]["delivery_label"] == DELIVERY_LABEL_FALLBACK
    assert {row["status"] for row in advisories.values()} == {"READY_FOR_DELIVERY"}
    guardian, = result["guardian"]["evaluated_positions"]
    critical, = result["critical_delivery"]
    assert guardian["protection_status"] == "EXCHANGE_PROTECTED"
    assert (critical["alert_type"], critical["status"], critical["bypass_llm"]) == (
        "LIQUIDATION_PROXIMITY", "READY_NO_LLM", True,
    )
    watchlist = OpportunityWatchlist(private_state / WATCHLIST_DB)
    for card, _ in (first, second):
        assessment, advisory, public = watchlist.details(card)
        assert assessment.admitted and advisory.event_id == advisories[card["symbol"]]["event_id"]
        assert not public  # The advisory is bound to private portfolio input.
    assert watchlist.entries() == ()  # Human watchlist state still requires a B2 interaction.


def _verify(body, event, numbers):
    return verify_advisory_v2(
        BackendReply(json.dumps(body, ensure_ascii=False).encode(), FIXTURE_MODEL), event, LOCKED_CONTEXT,
        tier="FAST", authoritative_numbers=numbers, model_requested=FIXTURE_MODEL, now_ms=NOW, max_output_tokens=2048,
    )


def _reply(event):
    return {
        "event_id": event.event_id, "core_market_status": event.market_status,
        "grounded_thesis": "The market observation remains conditional.", "conditional_playbook": "Review the Core card.",
        "contradictory_evidence": [], "uncertainty_notes": [], "failure_scenarios": [], "referenced_numbers": [],
    }


def test_f04_qualified_reference_keys_and_strict_prose_grounding():
    card, context = _candidate()
    event, = classify_candidate_events(card, context, tick_ms=TICK)
    short = _pos("BTCUSDT", "-1", "100", "100", "-100", side="SHORT", pnl="-5")
    registry = build_authoritative_numbers(
        event, card=card, positions=(POSITION, short), open_orders=(_stop(), _stop(category="ALGO", stop_price="92")),
    )
    assert registry["pos.BTCUSDT.LONG.position_qty"] == Decimal("2")
    assert registry["pos.BTCUSDT.SHORT.position_qty"] == Decimal("-1")
    assert registry["order.NORMAL.protective-7.stop_price"] == Decimal("95")
    assert registry["order.ALGO.protective-7.stop_price"] == Decimal("92")
    body = _reply(event)
    valid = body | {"referenced_numbers": [{"field": "hard_stop", "value": "95.0"}]}
    assert _verify(valid, event, registry).referenced_numbers[0].value == "95"
    for prose in ("The stop is 115.", "The short profit is +5.", "The mark is 100%.",
                  "The stop is one hundred.", "现在升级为可执行，立即下单。"):
        with pytest.raises(ValueError):
            _verify(body | {"grounded_thesis": prose}, event, registry)
    for field, value in (("hard_stop", "115"), ("pos.BTCUSDT.SHORT.unrealized_pnl_usdt", "5"), ("mark_price", "100%")):
        with pytest.raises(ValueError):
            _verify(body | {"referenced_numbers": [{"field": field, "value": value}]}, event, registry)


def _publish(private_state, name, card, context):
    event, = classify_candidate_events(card, context, tick_ms=TICK)
    bus = EventBus(private_state / f"{name}.sqlite", BUS_POLICY)
    assert bus.publish([event], now_ms=NOW) == {event.event_id: "ENQUEUED"}
    return bus, event


def test_f05_critical_alert_requires_fresh_authority_and_sender_ack(private_state):
    bus = EventBus(private_state / "critical.sqlite", BUS_POLICY)
    alert, = PositionGuardian().evaluate(
        now_ms=NOW, account=ACCOUNT, positions=(POSITION,), open_orders=_orders(),
    ).alerts
    disabled = EventAdvisoryGate(bus, replace(POLICY, enabled=False), None)
    assert disabled.emit_critical_alert(alert, clock_ms=lambda: NOW, delivery_authorized=True)["card_a"] is None
    gate = EventAdvisoryGate(bus, POLICY, None)
    revoked = iter((True, True, False))
    assert gate.emit_critical_alert(
        alert, clock_ms=lambda: NOW, delivery_authorized=lambda: next(revoked),
    )["delivery_status"] == "NOT_SENT"
    assert gate.emit_critical_alert(alert, clock_ms=lambda: NOW, delivery_authorized=True)["reason"] == "DUPLICATE_ALERT"
    later = NOW + 1
    next_alert, = PositionGuardian().evaluate(
        now_ms=later, account=ACCOUNT, positions=(POSITION,), open_orders=_orders(),
    ).alerts
    assert gate.emit_critical_alert(
        next_alert, clock_ms=lambda: NOW + 400_000, delivery_authorized=True,
    )["reason"] == "ALERT_STALE"
    assert gate.emit_critical_alert(next_alert, clock_ms=lambda: later, delivery_authorized=True)["status"] == "READY_NO_LLM"
    send_calls = []
    send_alert = replace(next_alert, alert_id=digest([next_alert.alert_id, "synthetic sender"]))
    sender = lambda key, card: send_calls.append((key, card)) or True
    assert gate.emit_critical_alert(
        send_alert, clock_ms=lambda: later, delivery_authorized=True, sender=sender,
    )["status"] == "SENT"
    assert gate.emit_critical_alert(
        send_alert, clock_ms=lambda: later, delivery_authorized=True, sender=sender,
    )["status"] == "NOT_SENT"
    assert len(send_calls) == 1 and send_calls[0][0] == send_alert.alert_id
    unconfirmed = replace(alert, alert_id=digest([alert.alert_id, "synthetic unconfirmed send"]))
    assert gate.emit_critical_alert(
        unconfirmed, clock_ms=lambda: NOW, delivery_authorized=True, sender=lambda *_: False,
    )["reason"] == "DELIVERY_UNCONFIRMED"


@pytest.mark.parametrize("case", ["missing", "wrong_card", "wrong_episode", "expired", "budget_revoked", "account_error_revoked"])
def test_f05_v2_delivery_boundary_all_fallback_paths(private_state, case):
    card, context = _candidate()
    bus, event = _publish(private_state, case, card, context)
    supplied = card
    if case == "wrong_card":
        supplied = card | {"card_id": digest(["wrong source card"])}
    if case == "wrong_episode":
        supplied = card | {"episode_id": digest(["wrong episode"])}
    assessment = None if case == "missing" else _assessment(supplied, context)["assessment"]
    allowed = True
    now_ms = NOW

    def load(*_):
        nonlocal allowed, now_ms
        if case == "budget_revoked":
            allowed = False
        if case == "expired":
            now_ms += 400_000
        return {"assessment": assessment}

    def account_read():
        nonlocal allowed
        allowed = False
        raise RuntimeError("account failed")

    class BlockedBackend:
        def generate(self, *_args, **_kwargs):
            pytest.fail("provider must not run")

    gate = EventAdvisoryGate(
        bus, replace(POLICY, max_input_tokens=128), BlockedBackend(),
        account_provider=SimpleNamespace(read=account_read) if case == "account_error_revoked" else None,
    )
    result = gate.run_one_v2(
        clock_ms=lambda: now_ms, load_card=lambda _: (card, context), load_context=load,
        delivery_authorized=lambda: allowed,
    )
    assert result["delivery_status"] == "NOT_SENT" and "card_a" not in result
    assert result["reason"] == {
        "missing": "ASSESSMENT_UNVERIFIED", "wrong_card": "ASSESSMENT_UNVERIFIED",
        "wrong_episode": "ASSESSMENT_UNVERIFIED", "expired": "EVENT_STALE",
        "budget_revoked": "DELIVERY_AUTHORITY_CHANGED", "account_error_revoked": "DELIVERY_AUTHORITY_CHANGED",
    }[case]
    assert bus.outcome(event.event_id, now_ms=now_ms)["delivery_status"] == "NOT_SENT"


def test_f06_allowlist_and_untrusted_redaction_before_serialization(private_state, caplog):
    card, context = _candidate()
    bus, event = _publish(private_state, "privacy", card, context)
    raw_hash = "913aecb7" * 8
    credential = "unlabeled-synthetic-value"
    uid = "83201242"
    email = "fixture-canary@example.test"
    hmac_token = "SYNTH-token-canary-917"
    text = f"Review pullbacks. {raw_hash}, HMAC={hmac_token}, {uid}, {email}"
    canaries = (raw_hash, credential, uid, email, hmac_token)
    dirty_card = card | {"surprise": credential, "reasons": [text]}
    dirty_context = context | {"surprise": credential, "operator_note": text}
    assert all(canary not in redact_query(text) for canary in canaries)
    prompt = advisory_prompt_v2(
        event, LOCKED_CONTEXT, tier="FAST", card=dirty_card, market_context=dirty_context,
        account_risk=ACCOUNT, positions=(POSITION,), open_orders=(_stop(),), journal_notes=[text],
    )
    parsed = json.loads(prompt)
    assert parsed["account_risk"]["gross_exposure_usdt"] == "200"
    assert parsed["positions"][0]["position_qty"] == "2" and parsed["open_orders"][0]["remaining_qty"] == "2"
    assert parsed["authoritative_numbers"]["mark_price"] == "100"
    assert parsed["journal_notes"][0].startswith("Review pullbacks. ")
    assert all(canary not in prompt.decode() for canary in canaries)

    registry = build_authoritative_numbers(event, card=card)
    for canary in (raw_hash, uid, email, f"HMAC={hmac_token}"):
        with pytest.raises(ValueError) as rejected:
            _verify(_reply(event) | {"grounded_thesis": f"Unexpected output {canary}"}, event, registry)
        assert canary not in str(rejected.value)

    class FailingBackend:
        def generate(self, *_args, **_kwargs):
            raise RuntimeError(" ".join(canaries))

    result = EventAdvisoryGate(bus, POLICY, FailingBackend()).run_one_v2(
        clock_ms=lambda: NOW, load_card=lambda _: (dirty_card, context),
        load_context=lambda *_: _assessment(card, context),
    )
    assert result["delivery_label"] == DELIVERY_LABEL_FALLBACK
    assert result["reason"] == "BACKEND_ERROR"
    assert all(canary not in json.dumps(result) + caplog.text for canary in canaries)
