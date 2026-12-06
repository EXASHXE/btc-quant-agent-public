"""Wave II-B1 offline verification: Opportunity Triage, Fixed-R Sizing, EventAdvisoryV2, and Position Guardian."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import FrozenInstanceError, asdict, replace
from decimal import Decimal
from hashlib import sha256
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import sqlite3
import ssl
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

import pytest

from loopback import running
from test_i1_monitoring import MS, TICK, genuine_card, radar_response
from test_i2_event_llm_gate import BUS_POLICY, NOW, candidate
from test_i3_layer2_readonly_account import (
    EMAIL_MARKER, KEY, SECRET, UID_MARKER, Clock, approval_policy, assert_no_secrets, private_json,
)
from test_runtime import pki  # noqa: F401
from test_w2a_layer2_live_bridge import approve as approve_live, route_direct_locally

from quant_agent_bridge.event_advisory import (
    DELIVERY_LABEL_FALLBACK, DELIVERY_LABEL_VERIFIED, EVENT_ADVISORY_V2_JSON_SCHEMA, FIXTURE_MODEL,
    BackendReply, FixtureAdvisoryV2Backend, advisory_prompt_v2, build_authoritative_numbers,
    route_advisory_tier, validate_event_advisory_v2, verify_advisory_v2,
)
from quant_agent_bridge.event_llm_gate import EventAdvisoryGate, EventAdvisoryPolicy
from quant_agent_bridge.feishu_card import render_event_cards_v2, render_guardian_alert_card
from quant_core.account_context import (
    RISK_SCHEMA, SINGLE_ASSET, AccountRiskSnapshotV1, OpenOrderSnapshotV1, OpenOrdersSnapshotV1,
    PositionSnapshotV1, fetch_open_orders, validate_open_order_snapshot_v1,
)
from quant_core.event_bus import EventBus
from quant_core.monitoring_contracts import ACCOUNT_SCHEMA, AccountContextV1, utc_timestamp
from quant_core.opportunity_triage import (
    OPPORTUNITY_ASSESSMENT_V1_JSON_SCHEMA, OpportunityTriagePolicy, TriageCandidate,
    triage_opportunities, validate_opportunity_assessment_v1,
)
from quant_core.portfolio_risk import (
    InstrumentConstraints, OwnerRiskPolicy, size_position_fixed_r,
)
from quant_core.position_guardian import (
    DELIVERY_LABEL_NO_LLM, CachedStructuralContext, GuardianQuote,
    ManualTradePlan, PositionGuardian, PositionGuardianPolicy,
)
from quant_core.prospective_scorecard import SIGNALS, TRADES, ProspectiveScorecard
from quant_transport import layer2
from quant_transport.layer2_store import Layer2Store
from quant_transport.routes import HOST, TIME, SourceBlocked


def _triage_card(
    tick=TICK,
    *,
    symbol="BTCUSDT",
    status="EXECUTABLE",
    direction="LONG",
    entry="100",
    stop="95",
    tp1="115",
    bid="99.95",
    ask="100.05",
    reasons=(),
    scan=1,
):
    card = genuine_card(tick, symbol=symbol, status=status, scan=scan)
    card["reasons"] = list(reasons)
    card["card_context"]["quote"]["values"] = {"bidPrice": bid, "askPrice": ask}
    card["card_context"]["mark"]["values"] = {"markPrice": entry, "lastFundingRate": "0.0001"}
    if status in ("WATCH", "EXECUTABLE"):
        card["episode"] = {
            "episode_id": card["episode_id"],
            "direction": direction,
            "expires_at_ms": tick + 3_600_000,
        }
        plan = {"direction": direction, "fee_rate_each_side": "0.0005"}
        if entry is not None:
            plan["entry_fill"] = entry
            plan["entry_low"] = bid
            plan["entry_high"] = ask
        if stop is not None:
            plan["hard_stop"] = stop
        if tp1 is not None:
            plan["targets"] = [{"label": "TP1", "price": tp1, "net_r": "2.8"}]
        else:
            plan["targets"] = []
        card["plan"] = plan
    return card


def _fresh_account(*, equity="10000", available="8000", initial="500", gross="0", net="0", lev="0", count=0, now=NOW):
    return AccountRiskSnapshotV1(
        RISK_SCHEMA, utc_timestamp(now), "FRESH", SINGLE_ASSET,
        equity, available, initial, gross, net, lev, count,
    )


def _pos(symbol, qty, entry, mark, notional, *, side="BOTH", pnl="0", liq=None):
    return PositionSnapshotV1(symbol, side, qty, entry, mark, notional, pnl, SINGLE_ASSET, liq)


def _orders(*rows, now=NOW, normal="OK", algo="OK"):
    return OpenOrdersSnapshotV1(utc_timestamp(now), normal, algo, rows)


def _size(**inputs):
    return size_position_fixed_r(**({
        "now_ms": NOW,
        "open_orders": _orders(),
        "instrument_leverage": "3",
        "maintenance_margin_rate": "0.005",
    } | inputs))


def _assessment(card, context):
    assessment, = triage_opportunities([TriageCandidate(card, context)], tick_ms=TICK, now_ms=NOW)
    return {"assessment": assessment}


# ---------------------------------------------------------------------------
# A. Deterministic Opportunity Triage & Prospective Scorecard Preservation
# ---------------------------------------------------------------------------

def test_opportunity_triage_admission_ranking_scorecard_and_no_promotion(private_state):
    scorecard = ProspectiveScorecard(private_state / "scorecard.sqlite")

    # 1) High R:R aligned EXECUTABLE (ETHUSDT)
    eth_card = _triage_card(symbol="ETHUSDT", status="EXECUTABLE", entry="100", stop="95", tp1="120", scan=1)
    eth_ctx = radar_response(eth_card, TICK, regime="1D_UP|4H_UP")

    # 2) Lower R:R WATCH (BTCUSDT) with existing correlated LONG exposure -> should rank below ETHUSDT, NEVER promoted!
    btc_card = _triage_card(symbol="BTCUSDT", status="WATCH", entry="100", stop="95", tp1="112", scan=2)
    btc_ctx = radar_response(btc_card, TICK, regime="1D_UP|4H_RANGE")

    # 3) WATCH missing invalidation level -> rejected by hard admission, STILL preserved in prospective scorecard!
    sol_card = _triage_card(symbol="SOLUSDT", status="WATCH", entry="100", stop=None, tp1="115", scan=3)
    sol_ctx = radar_response(sol_card, TICK, regime="1D_UP|4H_UP")

    # 4) Wide spread EXECUTABLE -> rejected by liquidity hard gate, STILL preserved in prospective scorecard!
    bnb_card = _triage_card(
        symbol="BNBUSDT", status="EXECUTABLE", entry="100", stop="95", tp1="120", bid="99", ask="101", scan=4,
    )

    # 5) NO_SETUP -> never admitted, never promoted
    ada_card = _triage_card(symbol="ADAUSDT", status="NO_SETUP", scan=5)

    off_universe_long = _pos("DOGEUSDT", "1000", "0.20", "0.21", "210", side="LONG")
    btc_existing = _pos("BTCUSDT", "1", "98", "100", "100", side="LONG")

    assessments = triage_opportunities(
        [
            TriageCandidate(btc_card, btc_ctx, relative_strength=Decimal("0.2")),
            TriageCandidate(eth_card, eth_ctx, relative_strength=Decimal("0.8")),
            TriageCandidate(sol_card, sol_ctx),
            TriageCandidate(bnb_card, None),
            TriageCandidate(ada_card, None),
        ],
        tick_ms=TICK,
        now_ms=NOW,
        policy=OpportunityTriagePolicy(max_spread_bps=Decimal("50")),
        positions=(off_universe_long, btc_existing),
        cluster_map={"BTCUSDT": "MAJORS", "ETHUSDT": "ALT_L1", "DOGEUSDT": "MAJORS"},
        scorecard=scorecard,
    )

    by_symbol = {row.symbol: row for row in assessments}
    for row in assessments:
        assert validate_opportunity_assessment_v1(row.to_json_object()) == row
        assert set(row.to_json_object()) == set(OPPORTUNITY_ASSESSMENT_V1_JSON_SCHEMA["required"])

    # Frozen contract check
    with pytest.raises(FrozenInstanceError):
        by_symbol["ETHUSDT"].admitted = False  # type: ignore[misc]

    # Admitted ordering and zero status promotion
    assert by_symbol["ETHUSDT"].admitted is True and by_symbol["ETHUSDT"].rank == 1
    assert by_symbol["ETHUSDT"].market_status == "EXECUTABLE"
    assert by_symbol["BTCUSDT"].admitted is True and by_symbol["BTCUSDT"].rank == 2
    assert by_symbol["BTCUSDT"].market_status == "WATCH"  # NEVER promoted to EXECUTABLE!
    assert Decimal(by_symbol["ETHUSDT"].soft_score) > Decimal(by_symbol["BTCUSDT"].soft_score)

    # Hard admission rejections
    assert by_symbol["SOLUSDT"].admitted is False and by_symbol["SOLUSDT"].rank is None
    assert "MISSING_OR_INVALID_INVALIDATION" in by_symbol["SOLUSDT"].admission_reasons
    assert by_symbol["BNBUSDT"].admitted is False and by_symbol["BNBUSDT"].rank is None
    assert "SPREAD_EXCEEDS_LIMIT" in by_symbol["BNBUSDT"].admission_reasons
    assert by_symbol["ADAUSDT"].admitted is False and by_symbol["ADAUSDT"].rank is None
    assert by_symbol["ADAUSDT"].market_status == "NO_SETUP"

    # Scorecard captured ALL 4 WATCH/EXECUTABLE prospective signals (including rejected SOLUSDT & BNBUSDT)
    # and NEVER polluted actual_trades_reconciliation!
    with sqlite3.connect(scorecard.path) as db:
        captured_symbols = {row[0] for row in db.execute(f"SELECT symbol FROM {SIGNALS}").fetchall()}
        actual_trades = db.execute(f"SELECT count(*) FROM {TRADES}").fetchone()[0]
    assert captured_symbols == {"ETHUSDT", "BTCUSDT", "SOLUSDT", "BNBUSDT"}
    assert actual_trades == 0

    # Validator blocks forging admitted=True on NO_SETUP
    bad = by_symbol["ADAUSDT"].to_json_object() | {"admitted": True, "rank": 1, "soft_score": "1", "rr_net_of_cost": "2"}
    with pytest.raises(ValueError, match="INELIGIBLE_STATUS_ADMITTED"):
        validate_opportunity_assessment_v1(bad)


# ---------------------------------------------------------------------------
# B. Portfolio-Aware Fixed-R Risk & Sizing (Owner V2.1 + R01 Full-Portfolio)
# ---------------------------------------------------------------------------

def test_owner_risk_policy_defaults_and_hard_ceilings():
    default = OwnerRiskPolicy()
    assert default.per_trade_risk_pct == Decimal("0.02")
    assert default.max_portfolio_risk_pct == Decimal("0.06")
    # Valid upper ceilings (4% per trade, 10% portfolio)
    max_policy = OwnerRiskPolicy(per_trade_risk_pct=Decimal("0.04"), max_portfolio_risk_pct=Decimal("0.10"))
    assert max_policy.per_trade_risk_pct == Decimal("0.04")
    assert max_policy.max_portfolio_risk_pct == Decimal("0.10")

    for kwargs in (
        {"per_trade_risk_pct": Decimal("0.019")},
        {"per_trade_risk_pct": Decimal("0.041")},
        {"max_portfolio_risk_pct": Decimal("0.059")},
        {"max_portfolio_risk_pct": Decimal("0.101")},
        {"correlated_cluster_risk_pct": Decimal("0.07"), "max_portfolio_risk_pct": Decimal("0.06")},
    ):
        with pytest.raises(ValueError):
            OwnerRiskPolicy(**kwargs)


def test_fixed_r_sizing_math_costs_step_rounding_and_off_universe_r01_deduction():
    instrument = InstrumentConstraints(
        step_size=Decimal("0.01"), tick_size=Decimal("0.1"), min_qty=Decimal("0.01"), min_notional=Decimal("10"),
    )
    policy = OwnerRiskPolicy(
        per_trade_risk_pct=Decimal("0.02"),
        max_portfolio_risk_pct=Decimal("0.06"),
        correlated_cluster_risk_pct=Decimal("0.04"),
        fee_bps=Decimal("5"),
        slippage_bps=Decimal("5"),
        max_leverage_cap=Decimal("5"),
    )

    # Clean account: equity 10,000 -> per-trade budget 200 USDT.
    # LONG entry=100, stop=90 -> stop_dist=10, round-trip cost=(100+90)*0.001=0.19 -> unit_risk=10.19
    # Raw qty = 200 / 10.19 = 19.627085... -> floored to step_size 0.01 => 19.62
    clean_acct = _fresh_account(equity="10000", available="10000", initial="0", gross="0", net="0", lev="0", count=0)
    sized = _size(
        account=clean_acct,
        positions=(),
        symbol="BTCUSDT",
        direction="LONG",
        entry_price="100",
        stop_price="90",
        instrument=instrument,
        policy=policy,
    )
    assert sized.status == "OK" and sized.reason_code == "SIZED_OK"
    assert sized.quantity == "19.62"
    assert Decimal(sized.actual_risk_usdt) <= Decimal("200")
    assert sized.binding_constraint == "PER_TRADE_RISK_BUDGET"

    # R01 Full-Portfolio Scope: off-universe PEPEUSDT LONG position (notional 5000, stop at 10% away -> ~505 USDT risk)
    # Portfolio cap 6% of 10,000 = 600 USDT -> remaining portfolio risk < 100 USDT (< 200 per-trade budget!)
    off_universe_pos = _pos("PEPEUSDT", "10000", "0.50", "0.50", "5000", side="LONG")
    off_universe_stop = OpenOrderSnapshotV1(
        order_id="algo-901", symbol="PEPEUSDT", side="SELL", order_type="STOP_MARKET", category="ALGO",
        reduce_only=True, price=None, stop_price="0.45", orig_qty="10000", status="NEW", updated_utc=utc_timestamp(NOW),
        position_side="LONG", executed_qty="0", remaining_qty="10000", close_position=False,
    )
    acct_with_off = _fresh_account(
        equity="10000", available="8000", initial="1000", gross="5000", net="5000", lev="0.5", count=1,
    )
    sized_r01 = _size(
        account=acct_with_off,
        positions=(off_universe_pos,),
        symbol="BTCUSDT",
        direction="LONG",
        entry_price="100",
        stop_price="90",
        instrument=instrument,
        policy=OwnerRiskPolicy(
            per_trade_risk_pct=Decimal("0.02"),
            max_portfolio_risk_pct=Decimal("0.06"),
            correlated_cluster_risk_pct=Decimal("0.06"),
        ),
        open_orders=_orders(off_universe_stop),
        cluster_map={"BTCUSDT": "MAJORS", "PEPEUSDT": "MEMES"},
    )
    assert sized_r01.status == "OK"
    assert "PEPEUSDT" in sized_r01.included_position_symbols
    assert Decimal(sized_r01.existing_portfolio_risk_usdt) > Decimal("500")
    assert Decimal(sized_r01.effective_risk_budget_usdt) < Decimal("100")
    assert Decimal(sized_r01.quantity) < Decimal("10")
    assert sized_r01.binding_constraint == "PORTFOLIO_RISK_BUDGET"

    # Same correlated cluster exhausts cluster budget even when portfolio cap has headroom
    exhausted = _size(
        account=acct_with_off,
        positions=(off_universe_pos,),
        symbol="BTCUSDT",
        direction="LONG",
        entry_price="100",
        stop_price="90",
        instrument=instrument,
        policy=policy,  # cluster cap 4% = 400 USDT, already exceeded by 500+ PEPEUSDT LONG in default cluster!
        open_orders=_orders(off_universe_stop),
    )
    assert exhausted.status == "SIZING_UNAVAILABLE"
    assert exhausted.reason_code == "CLUSTER_RISK_BUDGET_EXHAUSTED"


def test_fixed_r_sizing_fails_closed_on_locked_stale_or_missing_inputs():
    instrument = InstrumentConstraints(
        step_size=Decimal("0.01"), tick_size=Decimal("0.1"), min_qty=Decimal("0.01"), min_notional=Decimal("10"),
    )
    policy = OwnerRiskPolicy()
    locked = AccountRiskSnapshotV1(RISK_SCHEMA, None, "UNAVAILABLE_LOCKED", SINGLE_ASSET, None, None, None, None, None, None, None)
    stale = replace(_fresh_account(), freshness="STALE")
    fresh_one = _fresh_account(gross="100", net="100", lev="0.01", count=1)

    cases = [
        ({"account": locked, "positions": (), "stop_price": "90", "instrument": instrument}, "ACCOUNT_UNAVAILABLE_LOCKED"),
        ({"account": stale, "positions": (), "stop_price": "90", "instrument": instrument}, "ACCOUNT_STALE"),
        ({"account": fresh_one, "positions": (), "stop_price": "90", "instrument": instrument}, "POSITIONS_SNAPSHOT_INCOMPLETE"),
        ({"account": _fresh_account(), "positions": (), "stop_price": None, "instrument": instrument}, "MISSING_ENTRY_OR_STOP"),
        ({"account": _fresh_account(), "positions": (), "stop_price": "105", "instrument": instrument}, "INVALID_STOP_SIDE"),
        ({"account": _fresh_account(), "positions": (), "stop_price": "90", "instrument": None}, "INVALID_INSTRUMENT_CONSTRAINTS"),
    ]
    for overrides, expected_reason in cases:
        res = _size(
            symbol="BTCUSDT", direction="LONG", entry_price="100", policy=policy, **overrides,
        )
        assert res.status == "SIZING_UNAVAILABLE" and res.reason_code == expected_reason
        assert res.quantity is None


# ---------------------------------------------------------------------------
# C. Adaptive Open-Language Grounded LLM Gate (EventAdvisoryV2)
# ---------------------------------------------------------------------------

def test_event_advisory_v2_adaptive_routing_disclosure_and_numerical_binding(private_state):
    bus = EventBus(private_state / "events_v2.sqlite", BUS_POLICY)
    policy = EventAdvisoryPolicy(
        enabled=True,
        advisory_version="v2",
        max_input_tokens=16384,
        max_output_tokens=2048,
        fast_model_requested="fixture-fast-v2",
        strong_model_requested="fixture-strong-v2",
    )

    # 1) ZERO routing for INVALID or triage-rejected event -> 0 backend calls!
    inv_event, inv_card, inv_ctx = candidate(status="INVALID")
    calls = []

    class RecordingV2(FixtureAdvisoryV2Backend):
        def generate(self, prompt, **kwargs):
            calls.append((json.loads(prompt), kwargs))
            return super().generate(prompt, **kwargs)

    assert bus.publish([inv_event], now_ms=NOW) == {inv_event.event_id: "ENQUEUED"}
    gate = EventAdvisoryGate(bus, policy, RecordingV2(model_executed=None))
    zero_res = gate.run_one_v2(clock_ms=lambda: NOW, load_card=lambda _: (inv_card, inv_ctx))
    assert zero_res["routing_tier"] == "ZERO" and zero_res["reason"] == "ROUTED_ZERO_NO_LLM"
    assert calls == []

    # 2) FAST routing for standard WATCH with full non-secret context + secret stripping at boundary
    watch_card = _triage_card(symbol="BTCUSDT", status="WATCH", entry="100", stop="95", tp1="115", scan=10)
    watch_ctx = radar_response(watch_card, TICK, regime="1D_UP|4H_UP")
    from quant_agent_bridge.candidate_events import classify_candidate_events
    watch_event, = classify_candidate_events(watch_card, watch_ctx, tick_ms=TICK)
    watch_assessment, = triage_opportunities([TriageCandidate(watch_card, watch_ctx)], tick_ms=TICK, now_ms=NOW)

    acct_ctx = AccountContextV1(ACCOUNT_SCHEMA, "FRESH", utc_timestamp(NOW), "100", "100", "0.01", "20", "9980")
    acct_risk = _fresh_account(equity="10000", available="9980", initial="20", gross="100", net="100", lev="0.01", count=1)
    eth_pos = _pos("ETHUSDT", "1", "98", "100", "100", side="LONG")
    open_ord = OpenOrderSnapshotV1(
        "ord-1", "ETHUSDT", "SELL", "STOP_MARKET", "NORMAL", True, None, "90", "1", "NEW", utc_timestamp(NOW),
        "LONG", "0", "1", False,
    )
    sizing = _size(
        account=acct_risk, positions=(eth_pos,), symbol="BTCUSDT", direction="LONG",
        entry_price="100", stop_price="95",
        instrument=InstrumentConstraints(Decimal("0.01"), Decimal("0.1"), Decimal("0.01"), Decimal("10")),
        policy=OwnerRiskPolicy(), open_orders=_orders(open_ord),
    )
    provider = SimpleNamespace(read=lambda: acct_ctx, read_risk=lambda: acct_risk, read_positions=lambda: (eth_pos,))

    # Inject secrets into card & journal notes -> must be stripped at boundary while non-secret context passes!
    dirty_notes = (
        "Operator review: prefer patience on pullbacks.",
        f"Leaked key sk-live-999999 and uid={UID_MARKER} and {EMAIL_MARKER}",
    )
    assert bus.publish([watch_event], now_ms=NOW) == {watch_event.event_id: "ENQUEUED"}
    fast_backend = RecordingV2(model_executed="fixture-fast-v2")
    fast_gate = EventAdvisoryGate(bus, policy, fast_backend, account_provider=provider)
    fast_res = fast_gate.run_one_v2(
        clock_ms=lambda: NOW,
        load_card=lambda _: (watch_card, watch_ctx),
        load_context=lambda _e, _c, _ctx: {
            "assessment": watch_assessment,
            "open_orders": (open_ord,),
            "sizing": sizing,
            "journal_notes": dirty_notes,
        },
    )
    assert fast_res["status"] == "READY_FOR_DELIVERY" and fast_res["routing_tier"] == "FAST"
    assert fast_res["delivery_label"] == DELIVERY_LABEL_VERIFIED
    assert fast_res["card_b"] is not None
    advisory_v2 = validate_event_advisory_v2(fast_res["advisory"])
    assert set(fast_res["advisory"]) == set(EVENT_ADVISORY_V2_JSON_SCHEMA["required"]) | {"evidence_refs"}
    assert advisory_v2.model_requested == "fixture-fast-v2"
    assert advisory_v2.core_market_status == "WATCH"

    # Verify prompt disclosed non-secret context AND stripped every secret/UID/email
    sent_prompt, sent_limits = calls[-1]
    assert sent_limits["model_requested"] == "fixture-fast-v2"
    assert sent_prompt["account_risk"]["total_equity_usdt"] == "10000"
    assert sent_prompt["positions"][0]["symbol"] == "ETHUSDT"
    assert sent_prompt["open_orders"][0]["order_id"] == "ord-1"
    assert sent_prompt["sizing"]["quantity"] == sizing.quantity
    assert "Operator review: prefer patience on pullbacks." in sent_prompt["journal_notes"]
    assert_no_secrets(json.dumps(sent_prompt))
    assert "sk-live-999999" not in json.dumps(sent_prompt)

    # 3) STRONG routing on conflicting 1D/4H regime + orderflow sweep -> routes to strong model
    conflict_card = _triage_card(symbol="ETHUSDT", status="EXECUTABLE", direction="LONG", entry="100", stop="95", tp1="120", scan=11)
    conflict_ctx = radar_response(conflict_card, TICK, regime="1D_UP|4H_DOWN", sweep="SHORT")
    conflict_event, = classify_candidate_events(conflict_card, conflict_ctx, tick_ms=TICK)
    tier, tier_reasons = route_advisory_tier(conflict_event, card=conflict_card, positions=(eth_pos,))
    assert tier == "STRONG"
    assert "CONFLICTING_REGIME" in tier_reasons and "CONFLICTING_ORDERFLOW_SWEEP" in tier_reasons
    assert bus.publish([conflict_event], now_ms=NOW) == {conflict_event.event_id: "ENQUEUED"}
    strong_gate = EventAdvisoryGate(bus, policy, RecordingV2(model_executed="fixture-strong-v2"), account_provider=provider)
    strong_res = strong_gate.run_one_v2(
        clock_ms=lambda: NOW, load_card=lambda _: (conflict_card, conflict_ctx),
        load_context=lambda *_: _assessment(conflict_card, conflict_ctx),
    )
    assert strong_res["status"] == "READY_FOR_DELIVERY" and strong_res["routing_tier"] == "STRONG"
    assert strong_res["advisory"]["model_requested"] == "fixture-strong-v2"
    assert len(strong_res["advisory"]["contradictory_evidence"]) >= 1
    assert len(strong_res["advisory"]["failure_scenarios"]) >= 1


def test_event_advisory_v2_verifier_rejections_and_owner_fallback_delivery(private_state):
    bus = EventBus(private_state / "events_fallback.sqlite", BUS_POLICY)
    policy = EventAdvisoryPolicy(enabled=True, advisory_version="v2", max_input_tokens=16384, max_output_tokens=2048)

    watch_card = _triage_card(symbol="BTCUSDT", status="WATCH", entry="100", stop="95", tp1="115", scan=20)
    watch_ctx = radar_response(watch_card, TICK, regime="1D_UP|4H_UP")
    from quant_agent_bridge.candidate_events import classify_candidate_events
    watch_event, = classify_candidate_events(watch_card, watch_ctx, tick_ms=TICK)
    auth_nums = build_authoritative_numbers(watch_event, card=watch_card)
    acct_locked = AccountContextV1(ACCOUNT_SCHEMA, "UNAVAILABLE_LOCKED", None, None, None, None, None, None)

    valid_body = {
        "event_id": watch_event.event_id,
        "core_market_status": "WATCH",
        "grounded_thesis": "BTCUSDT remains WATCH pending confirmation.",
        "contradictory_evidence": ["Momentum could stall before the target."],
        "uncertainty_notes": ["Account context is locked."],
        "failure_scenarios": ["A break below the hard stop invalidates the setup."],
        "conditional_playbook": "Monitor manual trigger confirmation.",
        "referenced_numbers": [{"field": "hard_stop", "value": "95"}],
    }
    assert verify_advisory_v2(
        BackendReply(json.dumps(valid_body).encode(), FIXTURE_MODEL),
        watch_event, acct_locked, tier="FAST", authoritative_numbers=auth_nums,
        model_requested=FIXTURE_MODEL, now_ms=NOW, max_output_tokens=2048,
    ).verification_status == "VERIFIED"

    # Reject tampered numbers (both structured & prose), status promotion, trade commands, and secret leaks
    tampered_cases = [
        valid_body | {"referenced_numbers": [{"field": "hard_stop", "value": "94"}]},
        valid_body | {"grounded_thesis": "BTCUSDT hard stop moved to 92.5."},
        valid_body | {"core_market_status": "EXECUTABLE"},
        valid_body | {"grounded_thesis": "Upgrade to EXECUTABLE now."},
        valid_body | {"conditional_playbook": "Place a market buy order immediately."},
        valid_body | {"uncertainty_notes": [f"Account uid={UID_MARKER}"]},
        valid_body | {"contradictory_evidence": [], "failure_scenarios": []},  # fails under STRONG
    ]
    for idx, bad_body in enumerate(tampered_cases):
        tier = "STRONG" if idx == len(tampered_cases) - 1 else "FAST"
        with pytest.raises(ValueError):
            verify_advisory_v2(
                BackendReply(json.dumps(bad_body).encode(), FIXTURE_MODEL),
                watch_event, acct_locked, tier=tier, authoritative_numbers=auth_nums,
                model_requested=FIXTURE_MODEL, now_ms=NOW, max_output_tokens=2048,
            )

    # Owner Delivery Rule: on backend error (with secret in exception!) -> STILL emit Card A labeled
    # LLM_UNAVAILABLE / DETERMINISTIC_FALLBACK, card_b=None, zero secret leakage!
    class FailingBackend:
        def generate(self, *args, **kwargs):
            raise RuntimeError(f"upstream failed with {SECRET} and {UID_MARKER}")

    assert bus.publish([watch_event], now_ms=NOW) == {watch_event.event_id: "ENQUEUED"}
    gate = EventAdvisoryGate(bus, policy, FailingBackend())
    res = gate.run_one_v2(
        clock_ms=lambda: NOW, load_card=lambda _: (watch_card, watch_ctx),
        load_context=lambda *_: _assessment(watch_card, watch_ctx),
    )
    assert res["status"] == "READY_FOR_DELIVERY" and res["reason"] == "BACKEND_ERROR"
    assert res["delivery_label"] == DELIVERY_LABEL_FALLBACK
    assert res["card_a_delivery_ready"] is True
    assert res["card_b"] is None
    assert DELIVERY_LABEL_FALLBACK in json.dumps(res["card_a"])
    assert res["advisory"]["core_market_status"] == "WATCH"
    assert_no_secrets(json.dumps(res))


# ---------------------------------------------------------------------------
# D. Loopback HTTPS GET-Only Open Orders (Normal + Algo) & Position Guardian
# ---------------------------------------------------------------------------

@contextmanager
def _open_orders_venue(leaf, clock, *, normal_orders, algo_orders=None, algo_status=200, normal_status=200,
                        account_responses=None):
    calls, signatures = [], []
    private = {"uid": UID_MARKER, "apiKey": KEY, "apiSecret": SECRET, "email": EMAIL_MARKER}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            parsed = urlsplit(self.path)
            route = parsed.path
            valid = self.headers.get("Host") == HOST
            code = 200
            if route == TIME:
                valid &= not parsed.query and self.headers.get("X-MBX-APIKEY") is None
                body = {"serverTime": clock.wall}
            else:
                query, _, supplied = parsed.query.rpartition("&signature=")
                sig = hmac.new(SECRET.encode(), query.encode(), sha256).hexdigest()
                signatures.append(sig)
                valid &= (
                    hmac.compare_digest(sig, supplied)
                    and self.headers.get("X-MBX-APIKEY") == KEY
                    and route in layer2.ALL_READ_ONLY_ROUTES
                    and parse_qsl(query) == [("timestamp", str(clock.wall - 1)), ("recvWindow", "5000")]
                )
                if route == layer2.OPEN_ORDERS:
                    code = normal_status
                    body = [row | private for row in normal_orders]
                elif route == layer2.OPEN_ALGO_ORDERS:
                    code = algo_status
                    body = [row | private for row in (algo_orders or [])] if code == 200 else {"code": -1100, "msg": "unsupported"}
                elif account_responses is not None and route in account_responses:
                    response = account_responses[route]
                    body = response | private if type(response) is dict else [row | private for row in response]
                else:
                    code = 404
                    body = {"msg": "unknown"}
            calls.append((self.command, route, valid))
            raw = json.dumps(body, separators=(",", ":")).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(*leaf)
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    with running(server):
        yield server.server_address[1], calls, signatures


def test_layer2_open_orders_get_only_normal_algo_and_rejection_of_layer3(private_state, pki, monkeypatch):
    ca, leaves = pki
    clock = Clock()
    creds = layer2.SyntheticCredentials(KEY, SECRET)

    # Normal & Algo GET routes are signed; non-GET and Layer 3 routes are strictly rejected.
    for route in (layer2.OPEN_ORDERS, layer2.OPEN_ALGO_ORDERS):
        signed = creds.sign(route, method="GET", timestamp=NOW)
        assert route.encode() in signed._wire
        for method in ("POST", "PUT", "DELETE"):
            with pytest.raises(SourceBlocked, match="LAYER2_GET_REQUIRED"):
                creds.sign(route, method=method, timestamp=NOW)
    for forbidden in ("/fapi/v1/order", "/fapi/v1/allOpenOrders", "/fapi/v1/algoOrder", "/fapi/v1/leverage", "/fapi/v1/listenKey"):
        with pytest.raises(SourceBlocked, match="LAYER2_ROUTE_FORBIDDEN"):
            creds.sign(forbidden, method="GET", timestamp=NOW)

    normal_rows = [{
        "positionSide": "BOTH", "executedQty": "0", "orderId": 1001, "symbol": "BTCUSDT", "side": "SELL", "type": "STOP_MARKET",
        "reduceOnly": True, "price": "0", "stopPrice": "95.5", "origQty": "0.5",
        "status": "NEW", "updateTime": NOW - 500,
    }]
    algo_rows = [{
        "positionSide": "BOTH", "algoId": "algo_2002", "symbol": "DOGEUSDT", "side": "SELL", "orderType": "STOP_MARKET",
        "closePosition": True, "price": "0", "triggerPrice": "0.18", "quantity": "0",
        "algoStatus": "WORKING", "updateTime": NOW - 400,
    }]

    # 1) Loopback HTTPS capture of both /fapi/v1/openOrders and /fapi/v1/openAlgoOrders
    with _open_orders_venue(leaves["good"], clock, normal_orders=normal_rows, algo_orders=algo_rows) as (port, calls, sigs):
        policy = approval_policy(private_state, ca, port, clock)
        store = Layer2Store(private_state / "l2_orders.sqlite")
        snap = fetch_open_orders(policy, store, clock=clock, boot="w2b1-boot")
    assert calls == [("GET", r, True) for r in (TIME, layer2.OPEN_ORDERS, layer2.OPEN_ALGO_ORDERS, TIME)]
    assert (snap.normal_orders_status, snap.algo_orders_status) == ("OK", "OK")
    assert len(snap.orders) == 2
    by_sym = {o.symbol: o for o in snap.orders}
    assert validate_open_order_snapshot_v1(by_sym["BTCUSDT"].to_json_object()) == by_sym["BTCUSDT"]
    assert by_sym["BTCUSDT"].category == "NORMAL" and by_sym["BTCUSDT"].stop_price == "95.5"
    assert by_sym["DOGEUSDT"].category == "ALGO" and by_sym["DOGEUSDT"].stop_price == "0.18" and by_sym["DOGEUSDT"].close_position is True
    assert by_sym["DOGEUSDT"].reduce_only is False
    assert_no_secrets(snap.to_json_object(), sigs)

    # 2) Algo endpoint returning HTTP 404 -> algo_orders_status="UNSUPPORTED" (never fabricated as OK!)
    with _open_orders_venue(leaves["good"], clock, normal_orders=normal_rows, algo_status=404) as (port, _, _):
        policy = approval_policy(private_state, ca, port, clock)
        store = Layer2Store(private_state / "l2_algo_404.sqlite")
        snap_404 = fetch_open_orders(policy, store, clock=clock, boot="w2b1-boot")
    assert snap_404.normal_orders_status == "OK"
    assert snap_404.algo_orders_status == "UNSUPPORTED"
    assert len(snap_404.orders) == 1 and snap_404.orders[0].category == "NORMAL"

    # 3) LiveLayer2Policy gating: 3-route approval cannot fetch openOrders; 5-route approval can!
    live_3_path, _ = approve_live(private_state, ca, clock)
    live_3_policy = layer2.LiveLayer2Policy.from_path(str(live_3_path))
    with pytest.raises(SourceBlocked, match="^LAYER2_NOT_AUTHORIZED$"):
        fetch_open_orders(live_3_policy, Layer2Store(private_state / "live3.sqlite"), clock=clock)

    with _open_orders_venue(leaves["good"], clock, normal_orders=normal_rows, algo_orders=algo_rows) as (port, live_calls, _):
        route_direct_locally(monkeypatch, port)
        live_5_dir = private_state / "live5"
        live_5_dir.mkdir(mode=0o700)
        live_5_path, _ = approve_live(
            live_5_dir, ca, clock, allowed_get_routes=list(layer2.ALL_READ_ONLY_ROUTES),
        )
        live_5_policy = layer2.LiveLayer2Policy.from_path(str(live_5_path))
        snap_live = fetch_open_orders(live_5_policy, Layer2Store(live_5_dir / "live5.sqlite"), clock=clock)
    assert snap_live.normal_orders_status == snap_live.algo_orders_status == "OK"
    assert len(live_calls) == 4


def test_position_guardian_full_portfolio_protection_unknown_and_llm_bypass(private_state):
    guardian = PositionGuardian(
        policy=PositionGuardianPolicy(stop_proximity_pct=Decimal("0.02"), liquidation_proximity_pct=Decimal("0.06")),
        universe_symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
    )
    acct = _fresh_account(equity="10000", available="6000", initial="1000", gross="3500", net="3500", lev="0.35", count=3)

    # In-universe BTCUSDT (near stop & structural invalidation) + off-universe DOGEUSDT (near liq, ALGO stop)
    # + off-universe PEPEUSDT (unprotected!)
    btc_pos = _pos("BTCUSDT", "1", "100", "96.5", "96.5", side="LONG", liq="50")
    doge_pos = _pos("DOGEUSDT", "10000", "0.22", "0.205", "2050", side="LONG", liq="0.195")
    pepe_pos = _pos("PEPEUSDT", "1000", "1.30", "1.35", "1350", side="LONG", liq="0.80")

    btc_normal_stop = OpenOrderSnapshotV1(
        "norm-1", "BTCUSDT", "SELL", "STOP_MARKET", "NORMAL", True, None, "95", "1", "NEW", utc_timestamp(NOW),
        "LONG", "0", "1", False,
    )
    doge_algo_stop = OpenOrderSnapshotV1(
        "algo-1", "DOGEUSDT", "SELL", "STOP_MARKET", "ALGO", True, None, "0.198", "10000", "WORKING", utc_timestamp(NOW),
        "LONG", "0", "10000", False,
    )

    # 1) Complete observability (NORMAL=OK, ALGO=OK): detects missing stop on off-universe PEPEUSDT,
    #    stop proximity + manual-plan mismatch + structural invalidation on BTCUSDT, liq proximity on DOGEUSDT!
    complete_orders = OpenOrdersSnapshotV1(utc_timestamp(NOW), "OK", "OK", (btc_normal_stop, doge_algo_stop))
    report = guardian.evaluate(
        now_ms=NOW,
        account=acct,
        positions=(btc_pos, doge_pos, pepe_pos),
        open_orders=complete_orders,
        quotes={"BTCUSDT": GuardianQuote("BTCUSDT", "96.0", utc_timestamp(NOW - 5000))},
        manual_plans={"BTCUSDT": ManualTradePlan("BTCUSDT", "LONG", stop_price="98.0", invalidation_level="96.2")},
        cached_structural_context={
            "BTCUSDT": CachedStructuralContext("BTCUSDT", utc_timestamp(NOW - 60_000), regime_1d_4h="1D_UP|4H_DOWN"),
        },
    )
    assert report.full_scan_required is False
    assert report.bypass_llm is True and report.delivery_label == DELIVERY_LABEL_NO_LLM

    by_sym_status = {row.symbol: row for row in report.evaluated_positions}
    assert by_sym_status["BTCUSDT"].protection_status == "EXCHANGE_PROTECTED"
    assert by_sym_status["BTCUSDT"].structural_context_reused is True
    assert by_sym_status["DOGEUSDT"].is_off_universe is True and by_sym_status["DOGEUSDT"].protection_status == "EXCHANGE_PROTECTED"
    assert by_sym_status["DOGEUSDT"].exchange_observed_categories == ("ALGO",)
    assert by_sym_status["PEPEUSDT"].is_off_universe is True and by_sym_status["PEPEUSDT"].protection_status == "UNPROTECTED"

    alert_pairs = {(a.symbol, a.alert_type) for a in report.alerts}
    assert ("BTCUSDT", "STOP_LOSS_PROXIMITY") in alert_pairs
    assert ("BTCUSDT", "PROTECTION_MISMATCH") in alert_pairs
    assert ("BTCUSDT", "STRUCTURAL_INVALIDATION") in alert_pairs
    assert ("DOGEUSDT", "LIQUIDATION_PROXIMITY") in alert_pairs
    assert ("PEPEUSDT", "MISSING_PROTECTIVE_STOP") in alert_pairs

    # 2) Truthfulness Invariant: when ALGO endpoint is UNSUPPORTED (or open_orders missing/stale),
    #    PEPEUSDT MUST report PROTECTION_UNKNOWN — NEVER MISSING_PROTECTIVE_STOP and NEVER EXCHANGE_PROTECTED!
    for incomplete_orders in (
        OpenOrdersSnapshotV1(utc_timestamp(NOW), "OK", "UNSUPPORTED", (btc_normal_stop,)),
        OpenOrdersSnapshotV1(utc_timestamp(NOW), "OK", "UNQUERIED", (btc_normal_stop,)),
        OpenOrdersSnapshotV1(utc_timestamp(NOW - 300_000), "OK", "OK", (btc_normal_stop,)),  # STALE!
        None,
    ):
        rep_unknown = guardian.evaluate(
            now_ms=NOW, account=acct, positions=(pepe_pos,), open_orders=incomplete_orders,
        )
        assert rep_unknown.evaluated_positions[0].protection_status == "PROTECTION_UNKNOWN"
        types = {a.alert_type for a in rep_unknown.alerts}
        assert "PROTECTION_UNKNOWN" in types
        assert "MISSING_PROTECTIVE_STOP" not in types

    # 3) Critical Alert LLM Bypass: emits directly to Feishu card composer with ZERO LLM backend calls!
    bus = EventBus(private_state / "guardian_bus.sqlite", BUS_POLICY)
    backend_called = False

    class ForbiddenBackend:
        def generate(self, *args, **kwargs):
            nonlocal backend_called
            backend_called = True
            raise AssertionError("LLM backend MUST NOT be called for critical deterministic alerts")

    gate = EventAdvisoryGate(bus, EventAdvisoryPolicy(enabled=True, advisory_version="v2"), ForbiddenBackend())
    pepe_alert = next(a for a in report.alerts if a.symbol == "PEPEUSDT" and a.alert_type == "MISSING_PROTECTIVE_STOP")
    emitted = gate.run_one_v2(
        clock_ms=lambda: NOW, load_card=lambda _: None, critical_alert=pepe_alert, delivery_authorized=True,
    )
    assert backend_called is False
    assert emitted["bypass_llm"] is True
    assert emitted["delivery_label"] == DELIVERY_LABEL_NO_LLM
    assert emitted["card_b"] is None
    card_json = json.dumps(emitted["card_a"], ensure_ascii=False)
    assert DELIVERY_LABEL_NO_LLM in card_json
    assert "OFF_UNIVERSE_POSITION" in card_json
    assert "TRADE DISABLED" in card_json
    assert emitted["card_a"] == render_guardian_alert_card(pepe_alert)
    native_json = json.dumps(render_guardian_alert_card(pepe_alert, native=True), ensure_ascii=False)
    assert "监控币种外" in native_json
    assert "规则告警 · 只读 · 无 AI" in native_json


def test_w2b1_edge_cases_margin_leverage_liq_timeout_budget_and_layer2_guards(private_state, pki):
    # 1) SHORT sizing + margin, leverage cap, liquidation buffer, min_qty & min_notional bounds
    instrument = InstrumentConstraints(
        step_size=Decimal("0.1"), tick_size=Decimal("0.1"), min_qty=Decimal("0.1"), min_notional=Decimal("50"),
    )
    policy = OwnerRiskPolicy(
        per_trade_risk_pct=Decimal("0.04"),
        max_portfolio_risk_pct=Decimal("0.10"),
        correlated_cluster_risk_pct=Decimal("0.10"),
        max_leverage_cap=Decimal("3"),
    )
    # Tight stop SHORT constrained by leverage cap / available margin
    tight_acct = _fresh_account(equity="1000", available="200", initial="100", gross="2500", net="-2500", lev="2.5", count=1)
    off_pos = _pos("AVAXUSDT", "-100", "25", "25", "-2500", side="SHORT")
    off_stop = OpenOrderSnapshotV1(
        "s-1", "AVAXUSDT", "BUY", "STOP_MARKET", "NORMAL", True, None, "25.2", "100", "NEW", utc_timestamp(NOW),
        "SHORT", "0", "100", False,
    )
    lev_limited = _size(
        account=tight_acct, positions=(off_pos,), symbol="ETHUSDT", direction="SHORT",
        entry_price="100", stop_price="100.5", instrument=instrument, policy=policy, open_orders=_orders(off_stop),
    )
    assert lev_limited.status == "OK"
    assert lev_limited.binding_constraint in ("LEVERAGE_CAP", "AVAILABLE_MARGIN", "LIQUIDATION_BUFFER")
    assert Decimal(lev_limited.post_trade_leverage) <= Decimal("3")

    # Min notional failure returns SIZING_UNAVAILABLE cleanly
    tiny_acct = _fresh_account(equity="100", available="100", initial="0", gross="0", net="0", lev="0", count=0)
    below_min = _size(
        account=tiny_acct, positions=(), symbol="ETHUSDT", direction="SHORT",
        entry_price="100", stop_price="120", instrument=instrument, policy=OwnerRiskPolicy(),
    )
    assert below_min.status == "SIZING_UNAVAILABLE" and below_min.reason_code in ("BELOW_MIN_QTY", "BELOW_MIN_NOTIONAL")

    # 2) EventAdvisoryV2 fallback on timeout AND daily budget exhaustion -> STILL emits Card A labeled
    #    LLM_UNAVAILABLE / DETERMINISTIC_FALLBACK!
    bus = EventBus(private_state / "events_budget_timeout.sqlite", BUS_POLICY)
    from quant_agent_bridge.candidate_events import classify_candidate_events
    c1 = _triage_card(symbol="BTCUSDT", status="EXECUTABLE", entry="100", stop="95", tp1="115", scan=30)
    ctx1 = radar_response(c1, TICK, regime="1D_UP|4H_UP")
    e1, = classify_candidate_events(c1, ctx1, tick_ms=TICK)
    assert bus.publish([e1], now_ms=NOW) == {e1.event_id: "ENQUEUED"}

    class TimeoutBackend:
        def generate(self, *args, **kwargs):
            raise TimeoutError("timed out")

    p_cap1 = EventAdvisoryPolicy(
        enabled=True, advisory_version="v2", daily_call_cap=1, symbol_cooldown_seconds=0,
        max_input_tokens=16384, max_output_tokens=2048,
    )
    res_timeout = EventAdvisoryGate(bus, p_cap1, TimeoutBackend()).run_one_v2(
        clock_ms=lambda: NOW, load_card=lambda _: (c1, ctx1),
        load_context=lambda *_: _assessment(c1, ctx1),
    )
    assert res_timeout["reason"] == "BACKEND_TIMEOUT"
    assert res_timeout["delivery_label"] == DELIVERY_LABEL_FALLBACK
    assert res_timeout["card_a_delivery_ready"] is True and res_timeout["card_b"] is None

    # Second event hits DAILY_CAP -> STILL emits Card A labeled LLM_UNAVAILABLE / DETERMINISTIC_FALLBACK!
    c2 = _triage_card(symbol="ETHUSDT", status="WATCH", entry="100", stop="95", tp1="115", scan=31)
    ctx2 = radar_response(c2, TICK, regime="1D_UP|4H_UP")
    e2, = classify_candidate_events(c2, ctx2, tick_ms=TICK)
    assert bus.publish([e2], now_ms=NOW) == {e2.event_id: "ENQUEUED"}
    res_cap = EventAdvisoryGate(bus, p_cap1, FixtureAdvisoryV2Backend()).run_one_v2(
        clock_ms=lambda: NOW, load_card=lambda _: (c2, ctx2),
        load_context=lambda *_: _assessment(c2, ctx2),
    )
    assert res_cap["reason"] == "DAILY_CAP"
    assert res_cap["delivery_label"] == DELIVERY_LABEL_FALLBACK
    assert res_cap["card_a_delivery_ready"] is True and res_cap["card_b"] is None
    assert DELIVERY_LABEL_FALLBACK in json.dumps(res_cap["card_a"])

    # 3) Durable 403 stop on /fapi/v1/openOrders and 429 cooldown on /fapi/v1/openAlgoOrders
    ca, leaves = pki
    clock = Clock()
    with _open_orders_venue(leaves["good"], clock, normal_orders=[], normal_status=403) as (port, calls, _):
        policy_l2 = approval_policy(private_state, ca, port, clock)
        store_stop = Layer2Store(private_state / "l2_stop_403.sqlite")
        with pytest.raises(SourceBlocked, match="^STICKY_VENUE_STOP$"):
            fetch_open_orders(policy_l2, store_stop, clock=clock, boot="b1")
        # Second call fails immediately from durable stop with zero additional HTTP calls
        with pytest.raises(SourceBlocked, match="^STICKY_VENUE_STOP$"):
            fetch_open_orders(policy_l2, store_stop, clock=clock, boot="b2")
        assert len(calls) == 2  # TIME + OPEN_ORDERS only (retry=0)

    # 4) Venue halt / stale account triggers immediate DETERMINISTIC_ALERT_NO_LLM
    guardian = PositionGuardian()
    halted_report = guardian.evaluate(
        now_ms=NOW, account=replace(_fresh_account(), freshness="STALE"), positions=(),
        venue_halted=True, venue_halt_reason="STICKY_VENUE_STOP",
    )
    assert any(a.alert_type == "VENUE_HALT_OR_STALE_DATA" and a.bypass_llm for a in halted_report.alerts)

