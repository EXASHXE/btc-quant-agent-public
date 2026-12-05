"""Comprehensive offline regression tests for PKG-V15-CLIENT03B-AI-FIX-20261205 (G1-G6).

Covers:
- G1: bootstrap_daily_use.py native Hermes event_advisory.native_provider & model_requested wiring
- G2: Option B strict WATCH policy: structurally valid pre-trigger WATCH cards with TP1.price=None
      attributable solely to PENDING_CONFIRMED_FEASIBILITY (zero economic/obstacle/risk/liquidity/data-quality
      vetoes) route to PRE_TRIGGER_FAST_ELIGIBLE (FAST commentary) without mutating OpportunityAssessmentV1.admitted;
      economically broken WATCH cards (TARGET_BEYOND_FIRST_OBSTACLE, FIRST_OBSTACLE_ROOM_INSUFFICIENT,
      TP1_AFTER_COST_R_INSUFFICIENT, including the 04:00 UTC+8 SOLUSDT counterexample) and contradictory
      geometry fail closed as POLICY_INELIGIBLE / DETERMINISTIC_CORE_ONLY with 0 LLM calls
- G3: Conservative token estimator (ceil(utf8_bytes / 3)) fixes INPUT_BUDGET false rejections on
      post-v1.4 ~4,300-5,200 B prompts (including Hermes loopback backend)
- G4: Conservative token estimator fixes VERIFIER_REJECTED on ~770 B JSON replies when output_tokens is None
- G5: Default EventAdvisoryPolicy.max_events_per_cycle=5 drains 5-symbol bursts with 0 EVENT_STALE
- G6: V4 cards distinguish intentional policy/cooldown skips (DETERMINISTIC_CORE_ONLY) from genuine
      AI_UNAVAILABLE / fallback failures while preserving 787e07e DeliveryKey and before_send idempotency
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from quant_agent_bridge import feishu_sender
from quant_agent_bridge.candidate_events import classify_candidate_events
from quant_agent_bridge.context_reader import read_card_context
from quant_agent_bridge.event_advisory import (
    DELIVERY_LABEL_FALLBACK,
    DELIVERY_LABEL_VERIFIED,
    WATCH_ADVISORY_POLICY_INELIGIBLE,
    WATCH_ADVISORY_PRE_TRIGGER_ELIGIBLE,
    BackendReply,
    FixtureAdvisoryV2Backend,
    NativeHermesAdvisoryBackend,
    advisory_prompt_v2,
    build_authoritative_numbers,
    estimate_tokens,
    fallback_advisory_v2,
    is_watch_advisory_eligible_assessment,
    route_advisory_tier,
    validate_event_advisory_v2,
    verify_advisory_v2,
)
from quant_agent_bridge.event_llm_gate import EventAdvisoryGate, EventAdvisoryPolicy, _bound_assessment
from quant_agent_bridge.hermes_adapter import HOME_CHAT
from quant_agent_bridge.hermes_runs_client import (
    ADVISORY_SESSION,
    CREDENTIAL_NAME,
    hermes_loopback_advisory_backend,
)
from quant_agent_bridge.proactive_analysis import TRANSITION_POLICY
from quant_agent_bridge.unified_opportunity_view import (
    DELIVERY_LABEL_AI_DISABLED,
    DELIVERY_LABEL_AI_UNAVAILABLE,
    DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY,
    RENDER_MODE_UNIFIED_PREMIUM_V4,
    build_unified_opportunity_view,
)
from quant_core.account_context import AccountRiskSnapshotV1, PositionSnapshotV1
from quant_core.collector import GENUINE, ORIGIN_GENUINE
from quant_core.event_bus import EventBus, EventBusPolicy
from quant_core.journal import Journal
from quant_core.model import CARD, DEFAULT_POLICY, digest, encode
from quant_core.monitoring_contracts import (
    ACCOUNT_SCHEMA,
    AccountContextV1,
    LockedAccountContextProvider,
    utc_timestamp,
)
from quant_core.opportunity_triage import TriageCandidate, triage_opportunities
from quant_core.radar_runtime import assemble_contexts, radar_state_path
from quant_transport.routes import DAILY_USE_SYMBOLS

from test_v14_client02_v4_polish import TICK_15M, _genuine_watch_card, _setup_recurrence_env
from test_w2_fix_b1_integration import ACCOUNT, NOW, POSITION, TICK, _candidate, _publish
from test_w2_g2_native_runtime_5sym import load_infra, running
from test_w2_g25_daily_use_ux import host as bootstrap_host, pki  # noqa: F401 (pytest fixtures)

RUN_ID = "run_" + "c" * 32


_UNSET = object()


def _watch_card_unestablished_tp1(
    symbol: str = "SOLUSDT",
    *,
    tick_ms: int = TICK,
    scan: int = 1,
    direction: str = "SHORT",
    tp_reason: str = "PENDING_CONFIRMED_FEASIBILITY",
    tp2_reason: str | None = None,
    card_reasons: list[str] | None = None,
    market_status: str = "WATCH",
    episode_state: str = "CANDIDATE",
    hard_stop: str | None = "65.2800",
    trigger: dict | None = None,
    plan_schema: str | None = "B2_MARKET_PLAN_PREVIEW_V1",
    first_obstacle_price: str | None = None,
    first_obstacle_after_cost_r: str | None = None,
    remaining_to_first_obstacle: str | None = None,
    episode_direction: str | None = None,
    plan_obstacles: object = _UNSET,
    episode_obstacles: object = _UNSET,
    include_plan_obstacles: bool = True,
    include_episode_obstacles: bool = True,
    confirmation_line: str | None = None,
) -> tuple[dict, dict]:
    """Build a realistic B2_TREND_SETUP_V1 card; defaults to a structurally valid pre-trigger WATCH preview."""
    card, context = _candidate(symbol=symbol, scan=scan)
    entry_fill = "61.7800" if direction == "SHORT" else "64.2800"
    entry_low = "61.7800" if direction == "SHORT" else "64.0000"
    entry_high = "62.1000" if direction == "SHORT" else "64.2800"
    conf_line = confirmation_line or ("62.0000" if direction == "SHORT" else "64.0800")
    stop_val = hard_stop
    if direction == "LONG" and hard_stop == "65.2800":
        stop_val = "61.2800"
    obs_price = first_obstacle_price
    if obs_price is None:
        obs_price = "56.5000" if direction == "SHORT" else "70.5000"
    pivot_row = {
        "price": obs_price,
        "candle_end_ms": tick_ms - 14_400_000,
        "confirmed_ms": tick_ms,
        "receipt_id": 1,
        "confirmation_receipt_id": 2,
    }
    default_obstacles = {
        "4h": dict(pivot_row),
        "1d": None,
        "first": {"frame": "4h", **pivot_row},
    }
    resolved_plan_obs = default_obstacles if plan_obstacles is _UNSET else plan_obstacles
    resolved_ep_obs = default_obstacles if episode_obstacles is _UNSET else episode_obstacles
    plan = {
        "direction": direction,
        "entry_low": entry_low,
        "entry_high": entry_high,
        "hard_stop": stop_val,
        "invalidation_price": stop_val,
        "targets": [
            {"label": "TP1", "price": None, "status": "UNESTABLISHED", "reason": tp_reason},
            {"label": "TP2", "price": None, "status": "UNESTABLISHED", "reason": tp2_reason or tp_reason},
            {"label": "TP3", "price": None, "status": "UNESTABLISHED", "reason": tp_reason},
        ],
    }
    if include_plan_obstacles:
        plan["obstacles"] = resolved_plan_obs
    if plan_schema is not None:
        plan["schema"] = plan_schema
    if first_obstacle_after_cost_r is not None:
        plan["first_obstacle_after_cost_r"] = first_obstacle_after_cost_r
    if remaining_to_first_obstacle is not None:
        plan["remaining_to_first_obstacle_usdt_per_base"] = remaining_to_first_obstacle
    reasons = (
        list(card_reasons)
        if card_reasons is not None
        else (
            ["FIRST_OBSTACLE_ROOM_INSUFFICIENT", "TP1_AFTER_COST_R_INSUFFICIENT"]
            if tp_reason == "TARGET_BEYOND_FIRST_OBSTACLE"
            else ["INDEPENDENT_15M_PENDING"]
        )
    )
    ep_dir = episode_direction or direction
    episode = card["episode"] | {
        "schema": "B2_SIGNAL_EPISODE_V1",
        "direction": ep_dir,
        "sign": -1 if ep_dir == "SHORT" else 1,
        "state": episode_state,
        "confirmation_line": conf_line,
        "confirmation_buffer": "0.0200",
    }
    if include_episode_obstacles:
        episode["obstacles"] = resolved_ep_obs
    updated_card = card | {
        "market_status": market_status,
        "episode_state": episode_state,
        "trigger": trigger,
        "reasons": reasons,
        "plan": plan,
        "episode": episode,
        "card_context": {
            "quote": {"values": {"bidPrice": entry_fill, "askPrice": entry_fill}, "age_ms": 120},
            "mark": {"values": {"markPrice": entry_fill, "lastFundingRate": "0.000100"}, "age_ms": 150},
        },
    }
    updated_context = context | {"market_status": market_status}
    return updated_card, updated_context


def _solusdt_0400_broken_target_watch_card(*, scan: int = 40) -> tuple[dict, dict]:
    """Reproduce the exact 2026-12-05 04:00 UTC+8 (20:00Z) SOLUSDT broken-target WATCH counterexample."""
    card, context = _watch_card_unestablished_tp1(
        "SOLUSDT",
        scan=scan,
        direction="SHORT",
        tp_reason="TARGET_BEYOND_FIRST_OBSTACLE",
        card_reasons=["FIRST_OBSTACLE_ROOM_INSUFFICIENT", "TP1_AFTER_COST_R_INSUFFICIENT"],
        market_status="WATCH",
        episode_state="TRIGGERED",
        hard_stop="65.2800",
        trigger={"end_ms": TICK},
        plan_schema="B2_MARKET_PLAN_V1",
        first_obstacle_price="62.2900",
        first_obstacle_after_cost_r="-0.1601",
        remaining_to_first_obstacle="-0.5100",
    )
    card = card | {
        "plan": card["plan"] | {
            "entry_fill": "61.7800",
            "entry_low": "61.7800",
            "entry_high": "61.7800",
            "unit_stop_loss_usdt": "3.5000",
        },
    }
    return card, context


# ---------------------------------------------------------------------------
# G2: Option B Strict Pre-Trigger WATCH Eligibility vs Broken-Target Exclusion
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("direction", "card_reason"),
    [
        ("SHORT", "INDEPENDENT_15M_PENDING"),
        ("SHORT", "WICK_ONLY_BREAKOUT"),
        ("LONG", "TRIGGER_BODY_NOT_CONFIRMED"),
    ],
)
def test_g2_watch_pre_trigger_pending_feasibility_admits_fast_commentary_without_mutating_triage(
    private_state, direction, card_reason,
):
    """Structurally valid pre-trigger WATCH (PENDING_CONFIRMED_FEASIBILITY, zero vetoes) -> PRE_TRIGGER_FAST_ELIGIBLE."""
    card, context = _watch_card_unestablished_tp1(
        "SOLUSDT",
        direction=direction,
        tp_reason="PENDING_CONFIRMED_FEASIBILITY",
        card_reasons=[card_reason],
    )
    assessments = triage_opportunities((TriageCandidate(card, context),), tick_ms=TICK, now_ms=NOW)
    assessment = assessments[0]

    # Triage execution/sizing admission contract is strictly preserved
    assert assessment.admitted is False
    assert assessment.admission_reasons == ("MISSING_DEFENSIBLE_TARGET",)
    assert assessment.rank is None
    assert assessment.soft_score is None
    assert assessment.rr_net_of_cost is None

    bus, event = _publish(private_state, f"g2-pre-{direction}-{card_reason}", card, context)
    assert is_watch_advisory_eligible_assessment(assessment, event=event, card=card) is True
    assert _bound_assessment(assessment, event, card=card) is True

    # Must fail closed when card context is omitted (cannot verify pre-trigger pending condition)
    assert is_watch_advisory_eligible_assessment(assessment, event=event, card=None) is False
    assert _bound_assessment(assessment, event) is False

    # Always routes to FAST with PRE_TRIGGER_FAST_ELIGIBLE (never escalates unconfirmed WATCH to STRONG)
    assert route_advisory_tier(event, card=card, assessment=assessment, positions=(POSITION,)) == (
        "FAST",
        (WATCH_ADVISORY_PRE_TRIGGER_ELIGIBLE,),
    )

    policy = EventAdvisoryPolicy(enabled=True, advisory_version="v2", render_mode=RENDER_MODE_UNIFIED_PREMIUM_V4)
    gate = EventAdvisoryGate(bus, policy, FixtureAdvisoryV2Backend())
    outcome = gate.run_one_v2(
        clock_ms=lambda: NOW,
        load_card=lambda _: (card, context),
        load_context=lambda *_: {"assessment": assessment},
    )

    assert outcome is not None
    assert outcome["status"] == "READY_FOR_DELIVERY"
    assert outcome["reason"] == "DRY_RUN_VERIFIED"
    assert outcome["routing_tier"] == "FAST"
    assert outcome["routing_reasons"] == [WATCH_ADVISORY_PRE_TRIGGER_ELIGIBLE]
    assert outcome["delivery_label"] == DELIVERY_LABEL_VERIFIED
    assert outcome["card_a_delivery_ready"] is True
    advisory = validate_event_advisory_v2(outcome["advisory"])
    assert advisory.verification_status == "VERIFIED"
    assert advisory.routing_tier == "FAST"
    assert advisory.core_market_status == "WATCH"  # Never promoted to EXECUTABLE
    assert assessment.admitted is False  # Still unadmitted for execution/sizing
    blob = json.dumps(outcome["card_unified"], ensure_ascii=False)
    assert DELIVERY_LABEL_VERIFIED in blob
    assert "未建立" in blob
    assert "EXECUTABLE" not in blob


def test_g2_excludes_0400_solusdt_broken_target_counterexample_as_policy_ineligible_deterministic_core_only(
    private_state, monkeypatch,
):
    """04:00 UTC+8 SOLUSDT broken-target WATCH counterexample MUST be excluded as POLICY_INELIGIBLE / DETERMINISTIC_CORE_ONLY with 0 LLM calls."""
    run_radar = load_infra(monkeypatch, "run_radar")
    card, context = _solusdt_0400_broken_target_watch_card(scan=41)
    assessment = triage_opportunities((TriageCandidate(card, context),), tick_ms=TICK, now_ms=NOW)[0]

    assert assessment.admitted is False
    assert assessment.admission_reasons == ("MISSING_DEFENSIBLE_TARGET",)

    bus, event = _publish(private_state, "g2-solusdt-0400", card, context)
    assert is_watch_advisory_eligible_assessment(assessment, event=event, card=card) is False
    assert _bound_assessment(assessment, event, card=card) is False
    assert route_advisory_tier(event, card=card, assessment=assessment) == (
        "ZERO",
        (WATCH_ADVISORY_POLICY_INELIGIBLE,),
    )

    called = []

    class ForbiddenBackend:
        def generate(self, *_args, **_kwargs):
            called.append(True)
            raise AssertionError("LLM backend must NEVER run on economically broken WATCH cards")

    policy = EventAdvisoryPolicy(
        enabled=True,
        advisory_version="v2",
        render_mode=RENDER_MODE_UNIFIED_PREMIUM_V4,
        native_provider="gemini",
        model_requested="gemini-4-hydrogen",
    )
    outcome = EventAdvisoryGate(bus, policy, ForbiddenBackend()).run_one_v2(
        clock_ms=lambda: NOW,
        load_card=lambda _: (card, context),
        load_context=lambda *_: {"assessment": assessment},
    )

    assert outcome is not None
    assert outcome["status"] == "REJECTED"
    assert outcome["reason"] == "ASSESSMENT_UNVERIFIED"
    assert outcome["routing_tier"] == "ZERO"
    assert outcome["routing_reasons"] == [WATCH_ADVISORY_POLICY_INELIGIBLE]
    assert outcome["delivery_label"] == DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY
    assert outcome["card_a_delivery_ready"] is False
    assert outcome["provider_usage"]["calls"] == 0
    assert called == []

    # Verify V4 advisory state resolver maps this gate receipt to DETERMINISTIC_CORE_ONLY (never AI_UNAVAILABLE)
    advisory_obj, matched_event, resolved_label, resolved_note = run_radar._resolve_v4_advisory_state(
        card=card,
        ctx=context,
        receipt=outcome,
        raw_event=event,
        by_event_id={event.event_id: event},
        advisory_policy=policy,
        event_policy_enabled=True,
        candidate_events={event.event_id: "ENQUEUED"},
        advisory_error=None,
        candidate_events_error=None,
    )
    assert advisory_obj is None
    assert matched_event == event
    assert resolved_label == DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY
    assert resolved_note == "ASSESSMENT_UNVERIFIED"

    view = build_unified_opportunity_view(
        card,
        market_context=context,
        event=matched_event,
        advisory=advisory_obj,
        delivery_label=resolved_label,
        advisory_note=resolved_note,
    )
    assert view.advisory.delivery_label == DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY
    assert view.advisory.state == "ABSENT"


@pytest.mark.parametrize(
    ("case", "kwargs", "expected_tier_reason"),
    [
        (
            "target_beyond_first_obstacle_alone",
            {"tp_reason": "TARGET_BEYOND_FIRST_OBSTACLE", "card_reasons": ["INDEPENDENT_15M_PENDING"]},
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "tp2_target_beyond_first_obstacle",
            {"tp_reason": "PENDING_CONFIRMED_FEASIBILITY", "tp2_reason": "TARGET_BEYOND_FIRST_OBSTACLE"},
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "first_obstacle_room_insufficient_reason",
            {"card_reasons": ["FIRST_OBSTACLE_ROOM_INSUFFICIENT"]},
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "tp1_after_cost_r_insufficient_reason",
            {"card_reasons": ["TP1_AFTER_COST_R_INSUFFICIENT"]},
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "first_obstacle_unestablished_target",
            {"tp_reason": "FIRST_OBSTACLE_UNESTABLISHED", "card_reasons": ["INDEPENDENT_15M_PENDING"]},
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "target_geometry_unestablished",
            {"tp_reason": "TARGET_GEOMETRY_UNESTABLISHED", "card_reasons": ["INDEPENDENT_15M_PENDING"]},
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "revised_trigger_data_quality_veto",
            {"card_reasons": ["REVISED_TRIGGER_WITHHELD"]},
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "regime_paused_veto",
            {"card_reasons": ["4H_REGIME_PAUSED"]},
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "obstacle_behind_entry_contradictory_geometry",
            {"first_obstacle_price": "62.2900"},
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "negative_first_obstacle_after_cost_r",
            {"first_obstacle_after_cost_r": "-0.1601"},
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "negative_remaining_to_first_obstacle",
            {"remaining_to_first_obstacle": "-0.5100"},
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "contradictory_plan_vs_episode_direction",
            {"direction": "SHORT", "episode_direction": "LONG"},
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "post_trigger_confirmed_watch",
            {"trigger": {"end_ms": TICK}, "episode_state": "TRIGGERED"},
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "post_trigger_market_plan_schema",
            {"plan_schema": "B2_MARKET_PLAN_V1"},
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "unknown_preview_schema",
            {"plan_schema": "B2_CUSTOM_PREVIEW_V99"},
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "missing_plan_schema",
            {"plan_schema": None},
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "missing_plan_obstacles_container",
            {"include_plan_obstacles": False},
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "missing_episode_obstacles_container",
            {"include_episode_obstacles": False},
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "missing_both_obstacles_containers",
            {"include_plan_obstacles": False, "include_episode_obstacles": False},
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "missing_first_obstacle_price_key",
            {
                "plan_obstacles": {"4h": {"frame": "4h"}, "1d": None, "first": {"frame": "4h"}},
                "episode_obstacles": {"4h": {"frame": "4h"}, "1d": None, "first": {"frame": "4h"}},
            },
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "null_first_obstacle_price",
            {
                "plan_obstacles": {"4h": {"price": None}, "1d": None, "first": {"frame": "4h", "price": None}},
                "episode_obstacles": {"4h": {"price": None}, "1d": None, "first": {"frame": "4h", "price": None}},
            },
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "non_positive_first_obstacle_price",
            {
                "plan_obstacles": {"4h": {"price": "0"}, "1d": None, "first": {"frame": "4h", "price": "0"}},
                "episode_obstacles": {"4h": {"price": "0"}, "1d": None, "first": {"frame": "4h", "price": "0"}},
            },
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "conflicting_plan_vs_episode_obstacles",
            {
                "plan_obstacles": {"4h": {"price": "56.5000"}, "1d": None, "first": {"frame": "4h", "price": "56.5000"}},
                "episode_obstacles": {"4h": {"price": "55.0000"}, "1d": None, "first": {"frame": "4h", "price": "55.0000"}},
            },
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "conflicting_plan_vs_episode_first_none",
            {
                "plan_obstacles": {"4h": {"price": "56.5000"}, "1d": None, "first": {"frame": "4h", "price": "56.5000"}},
                "episode_obstacles": {"4h": None, "1d": None, "first": None},
            },
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "short_obstacle_inside_entry_band",
            {"direction": "SHORT", "first_obstacle_price": "61.9000"},
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "short_obstacle_on_entry_low_boundary",
            {"direction": "SHORT", "first_obstacle_price": "61.7800"},
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "long_obstacle_inside_entry_band",
            {"direction": "LONG", "first_obstacle_price": "64.1500"},
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "long_obstacle_on_entry_high_boundary",
            {"direction": "LONG", "first_obstacle_price": "64.2800"},
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "liquidity_depth_blocked",
            {"card_reasons": ["REFERENCE_DEPTH_INSUFFICIENT"]},
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "missing_hard_stop",
            {"hard_stop": None},
            WATCH_ADVISORY_POLICY_INELIGIBLE,
        ),
        (
            "executable_missing_tp1",
            {"market_status": "EXECUTABLE"},
            "TRIAGE_NOT_ADMITTED",
        ),
    ],
)
def test_g2_rejects_broken_targets_vetoes_contradictory_geometry_and_executable_missing_tp1(
    private_state, case, kwargs, expected_tier_reason,
):
    """Any economic/obstacle/risk/liquidity/data-quality veto, contradictory geometry, or EXECUTABLE missing TP1 MUST fail closed with 0 LLM calls."""
    card, context = _watch_card_unestablished_tp1("SOLUSDT", **kwargs)
    assessment = triage_opportunities((TriageCandidate(card, context),), tick_ms=TICK, now_ms=NOW)[0]
    assert assessment.admitted is False

    bus, event = _publish(private_state, f"g2-neg-{case}", card, context)
    assert is_watch_advisory_eligible_assessment(assessment, event=event, card=card) is False
    assert _bound_assessment(assessment, event, card=card) is False
    assert route_advisory_tier(event, card=card, assessment=assessment) == ("ZERO", (expected_tier_reason,))

    called = []

    class ForbiddenBackend:
        def generate(self, *_args, **_kwargs):
            called.append(True)
            raise AssertionError("Backend must not run for ineligible assessment")

    policy = EventAdvisoryPolicy(enabled=True, advisory_version="v2")
    outcome = EventAdvisoryGate(bus, policy, ForbiddenBackend()).run_one_v2(
        clock_ms=lambda: NOW,
        load_card=lambda _: (card, context),
        load_context=lambda *_: {"assessment": assessment},
    )
    assert outcome["status"] == "REJECTED"
    assert outcome["reason"] == "ASSESSMENT_UNVERIFIED"
    assert outcome["card_a_delivery_ready"] is False
    assert outcome["provider_usage"]["calls"] == 0
    if kwargs.get("market_status", "WATCH") == "WATCH":
        assert outcome["routing_tier"] == "ZERO"
        assert outcome["routing_reasons"] == [WATCH_ADVISORY_POLICY_INELIGIBLE]
        assert outcome["delivery_label"] == DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY
    assert called == []

    # Also verify a card WITH established TP1 cannot use a stale MISSING_DEFENSIBLE_TARGET assessment
    valid_card, valid_ctx = _candidate(symbol="BTCUSDT", scan=2)
    watch_no_tp_card, _ = _watch_card_unestablished_tp1("BTCUSDT", scan=2)
    fake_unadmitted = triage_opportunities((TriageCandidate(watch_no_tp_card, valid_ctx),), tick_ms=TICK, now_ms=NOW)[0]
    assert is_watch_advisory_eligible_assessment(fake_unadmitted, card=valid_card) is False


def test_g2_optionb_f01_first_obstacle_none_in_both_plan_and_episode_blocks_full_gate_zero_backend_calls(
    private_state,
):
    """OPTIONB-F01: genuine strategy_v1 obstacles.first=None in BOTH plan and episode MUST fail closed with 0 backend calls."""
    unestablished_obstacles = {"4h": None, "1d": None, "first": None}
    card, context = _watch_card_unestablished_tp1(
        "SOLUSDT",
        scan=51,
        direction="SHORT",
        plan_obstacles=unestablished_obstacles,
        episode_obstacles=unestablished_obstacles,
    )
    assert card["plan"]["obstacles"]["first"] is None
    assert card["episode"]["obstacles"]["first"] is None

    assessment = triage_opportunities((TriageCandidate(card, context),), tick_ms=TICK, now_ms=NOW)[0]
    assert assessment.admitted is False
    assert assessment.admission_reasons == ("MISSING_DEFENSIBLE_TARGET",)

    bus, event = _publish(private_state, "g2-optionb-f01-first-none", card, context)
    assert is_watch_advisory_eligible_assessment(assessment, event=event, card=card) is False
    assert _bound_assessment(assessment, event, card=card) is False
    assert route_advisory_tier(event, card=card, assessment=assessment) == (
        "ZERO",
        (WATCH_ADVISORY_POLICY_INELIGIBLE,),
    )

    backend_calls = 0

    class CountingBackend:
        def generate(self, *_args, **_kwargs):
            nonlocal backend_calls
            backend_calls += 1
            raise AssertionError("Backend MUST NOT be invoked when obstacles.first is None")

    policy = EventAdvisoryPolicy(
        enabled=True,
        advisory_version="v2",
        render_mode=RENDER_MODE_UNIFIED_PREMIUM_V4,
    )
    outcome = EventAdvisoryGate(bus, policy, CountingBackend()).run_one_v2(
        clock_ms=lambda: NOW,
        load_card=lambda _: (card, context),
        load_context=lambda *_: {"assessment": assessment},
    )
    assert outcome is not None
    assert backend_calls == 0
    assert outcome["status"] == "REJECTED"
    assert outcome["reason"] == "ASSESSMENT_UNVERIFIED"
    assert outcome["routing_tier"] == "ZERO"
    assert outcome["routing_reasons"] == [WATCH_ADVISORY_POLICY_INELIGIBLE]
    assert outcome["delivery_label"] == DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY
    assert outcome["card_a_delivery_ready"] is False
    assert outcome["provider_usage"]["calls"] == 0
    assert assessment.admitted is False


@pytest.mark.parametrize(
    ("direction", "entry_low", "entry_high", "hard_stop", "conf_line", "struct_inv", "obs_price", "mark_price"),
    [
        ("LONG", "63.8000", "64.7000", "62.5000", "64.0000", "62.6200", "68.5000", "63.9500"),
        ("SHORT", "61.3000", "62.2000", "63.5000", "62.0000", "63.3800", "57.5000", "62.0500"),
    ],
)
def test_g2_optionb_f01_genuine_b2_preview_shape_routes_fast_with_admitted_false(
    private_state, direction, entry_low, entry_high, hard_stop, conf_line, struct_inv, obs_price, mark_price,
):
    """Exact frozen engine_v1.preview() shape (no plan.direction / no plan.entry_fill) routes FAST with admitted=False."""
    base_card, base_ctx = _candidate(symbol="SOLUSDT", scan=61 if direction == "LONG" else 62)
    pivot_row = {
        "price": obs_price,
        "candle_end_ms": TICK - 14_400_000,
        "confirmed_ms": TICK,
        "receipt_id": 11,
        "confirmation_receipt_id": 12,
    }
    obstacles = {"4h": dict(pivot_row), "1d": None, "first": {"frame": "4h", **pivot_row}}
    genuine_episode = {
        "schema": "B2_SIGNAL_EPISODE_V1",
        "episode_id": base_card["episode_id"],
        "direction": direction,
        "sign": 1 if direction == "LONG" else -1,
        "confirmation_line": conf_line,
        "confirmation_buffer": "0.0800",
        "structural_invalidation": struct_inv,
        "hard_stop_unrounded": hard_stop,
        "entry_band_unrounded": [entry_low, entry_high],
        "expires_at_ms": TICK + 3_600_000,
        "obstacles": obstacles,
    }
    # Exact key set produced by frozen engine_v1.preview() — notably NO plan.direction and NO plan.entry_fill
    genuine_preview_plan = {
        "schema": "B2_MARKET_PLAN_PREVIEW_V1",
        "entry_low": entry_low,
        "entry_high": entry_high,
        "hard_stop": hard_stop,
        "obstacles": obstacles,
        "targets": [
            {"label": f"TP{i}", "status": "UNESTABLISHED", "price": None, "reason": "PENDING_CONFIRMED_FEASIBILITY"}
            for i in range(1, 4)
        ],
    }
    card = base_card | {
        "market_status": "WATCH",
        "episode_state": "CANDIDATE",
        "trigger": None,
        "reasons": ["INDEPENDENT_15M_PENDING"],
        "episode": genuine_episode,
        "plan": genuine_preview_plan,
        "card_context": {
            "quote": {"values": {"bidPrice": mark_price, "askPrice": mark_price}, "age_ms": 120},
            "mark": {"values": {"markPrice": mark_price, "lastFundingRate": "0.000100"}, "age_ms": 150},
        },
    }
    context = base_ctx | {"market_status": "WATCH"}

    assessment = triage_opportunities((TriageCandidate(card, context),), tick_ms=TICK, now_ms=NOW)[0]
    assert assessment.admitted is False
    assert assessment.admission_reasons == ("MISSING_DEFENSIBLE_TARGET",)
    assert assessment.rank is None
    assert assessment.rr_net_of_cost is None

    bus, event = _publish(private_state, f"g2-genuine-preview-{direction}", card, context)
    assert is_watch_advisory_eligible_assessment(assessment, event=event, card=card) is True
    assert _bound_assessment(assessment, event, card=card) is True
    assert route_advisory_tier(event, card=card, assessment=assessment) == (
        "FAST",
        (WATCH_ADVISORY_PRE_TRIGGER_ELIGIBLE,),
    )

    policy = EventAdvisoryPolicy(enabled=True, advisory_version="v2", render_mode=RENDER_MODE_UNIFIED_PREMIUM_V4)
    outcome = EventAdvisoryGate(bus, policy, FixtureAdvisoryV2Backend()).run_one_v2(
        clock_ms=lambda: NOW,
        load_card=lambda _: (card, context),
        load_context=lambda *_: {"assessment": assessment},
    )
    assert outcome is not None
    assert outcome["status"] == "READY_FOR_DELIVERY"
    assert outcome["reason"] == "DRY_RUN_VERIFIED"
    assert outcome["routing_tier"] == "FAST"
    assert outcome["routing_reasons"] == [WATCH_ADVISORY_PRE_TRIGGER_ELIGIBLE]
    assert outcome["delivery_label"] == DELIVERY_LABEL_VERIFIED
    assert outcome["card_a_delivery_ready"] is True
    assert assessment.admitted is False


# ---------------------------------------------------------------------------
# G3 & G4: Conservative Token Estimator (Input & Output Budgets + Loopback)
# ---------------------------------------------------------------------------


def test_g3_g4_conservative_token_estimator_and_post_v14_prompts_and_replies(private_state, monkeypatch):
    """estimate_tokens fixes INPUT_BUDGET (>4096 B) and VERIFIER_REJECTED (~770 B, output_tokens=None) bugs."""
    assert estimate_tokens(b"") == 0
    assert estimate_tokens(b"a") == 1
    assert estimate_tokens(b"abc") == 1
    assert estimate_tokens(b"abcd") == 2
    assert estimate_tokens(b"x" * 771) == 257
    assert estimate_tokens(b"x" * 1536) == 512
    assert estimate_tokens(b"x" * 1537) == 513
    assert estimate_tokens(b"x" * 4300) == 1434
    assert estimate_tokens(b"x" * 12_288) == 4096
    assert estimate_tokens(b"x" * 12_289) == 4097
    assert estimate_tokens("中文") == 2  # 6 UTF-8 bytes -> ceil(6/3) == 2

    # Build a post-v1.4 prompt > 4,300 B with causal_context + FRESH account context & risk & position
    card, context = _watch_card_unestablished_tp1("SOLUSDT", scan=3)
    assessment = triage_opportunities((TriageCandidate(card, context),), tick_ms=TICK, now_ms=NOW)[0]
    bus, event = _publish(private_state, "g3-g4-fresh", card, context)
    fresh_risk = ACCOUNT
    stamp = fresh_risk.captured_utc
    fresh_account = AccountContextV1(
        ACCOUNT_SCHEMA, "FRESH", stamp,
        fresh_risk.total_equity_usdt, fresh_risk.gross_exposure_usdt, fresh_risk.effective_leverage,
        fresh_risk.initial_margin_usdt, fresh_risk.available_margin_usdt,
    )
    pos = POSITION
    journal_notes = [
        "Note on higher timeframe compression and structural obstacle near recent swing low. " * 6,
        "Monitor follow-through carefully without chasing wide spreads or thin books. " * 6,
    ]
    prompt = advisory_prompt_v2(
        event,
        fresh_account,
        tier="FAST",
        card=card,
        market_context=context,
        assessment=assessment,
        account_risk=fresh_risk,
        positions=(pos,),
        journal_notes=journal_notes,
        now_ms=NOW,
    )
    assert len(prompt) > 4096, f"Expected post-v1.4 prompt > 4096 B, got {len(prompt)} B"
    assert estimate_tokens(prompt) <= 4096

    # G4 direct verifier check: FixtureAdvisoryV2Backend returns ~770 B with output_tokens=None
    fixture_reply = FixtureAdvisoryV2Backend().generate(
        prompt, model_requested="fixture-v1", max_input_tokens=4096, max_output_tokens=512, timeout_ms=5000,
    )
    assert fixture_reply.output_tokens is None
    assert len(fixture_reply.output) > 512
    assert estimate_tokens(fixture_reply.output) <= 512
    auth_nums = build_authoritative_numbers(
        event, card=card, assessment=assessment, account_risk=fresh_risk, positions=(pos,), market_context=context,
    )
    verified = verify_advisory_v2(
        fixture_reply, event, fresh_account, tier="FAST", authoritative_numbers=auth_nums,
        model_requested="fixture-v1", now_ms=NOW, max_output_tokens=512, require_evidence_refs=True,
    )
    assert verified.verification_status == "VERIFIED"

    # G4 negative boundaries: > 1536 B (output_tokens=None) OR explicit output_tokens=513 must fail closed
    body = json.loads(fixture_reply.output)
    padded_notes = ["Uncertainty note regarding liquidity depth and regime transition."] * 8
    oversized_body = body | {
        "grounded_thesis": "A" * 780,
        "conditional_playbook": "B" * 580,
        "uncertainty_notes": padded_notes,
    }
    oversized_raw = encode(oversized_body).encode("utf-8")
    assert len(oversized_raw) > 512 * 3
    with pytest.raises(ValueError, match="INVALID_ADVISORY_V2_REPLY"):
        verify_advisory_v2(
            BackendReply(oversized_raw, "fixture-v1", None, None),
            event, fresh_account, tier="FAST", authoritative_numbers=auth_nums,
            model_requested="fixture-v1", now_ms=NOW, max_output_tokens=512, require_evidence_refs=True,
        )
    with pytest.raises(ValueError, match="INVALID_ADVISORY_V2_REPLY"):
        verify_advisory_v2(
            BackendReply(fixture_reply.output, "fixture-v1", 500, 513),
            event, fresh_account, tier="FAST", authoritative_numbers=auth_nums,
            model_requested="fixture-v1", now_ms=NOW, max_output_tokens=512, require_evidence_refs=True,
        )

    # Gate end-to-end with default max_input_tokens=4096 & max_output_tokens=512 succeeds
    default_policy = EventAdvisoryPolicy(enabled=True, advisory_version="v2")
    assert default_policy.max_input_tokens == 4096 and default_policy.max_output_tokens == 512
    outcome = EventAdvisoryGate(bus, default_policy, FixtureAdvisoryV2Backend()).run_one_v2(
        clock_ms=lambda: NOW,
        load_card=lambda _: (card, context),
        load_context=lambda *_: {
            "assessment": assessment,
            "account_context": fresh_account,
            "account_risk": fresh_risk,
            "positions": (pos,),
            "journal_notes": journal_notes,
        },
    )
    assert outcome["status"] == "READY_FOR_DELIVERY"
    assert outcome["delivery_label"] == DELIVERY_LABEL_VERIFIED

    # Truly oversized prompt (> max_input_tokens * 3) still fails closed with INPUT_BUDGET (0 backend calls)
    bus_over, _ = _publish(private_state, "g3-oversized", card, context)
    calls_over = []

    class NeverBackend:
        def generate(self, *_args, **_kwargs):
            calls_over.append(True)
            raise AssertionError("Must not invoke backend over INPUT_BUDGET")

    tiny_policy = replace(default_policy, max_input_tokens=128)
    over_out = EventAdvisoryGate(bus_over, tiny_policy, NeverBackend()).run_one_v2(
        clock_ms=lambda: NOW,
        load_card=lambda _: (card, context),
        load_context=lambda *_: {"assessment": assessment},
    )
    assert over_out["reason"] == "INPUT_BUDGET"
    assert over_out["delivery_label"] == DELIVERY_LABEL_FALLBACK
    assert calls_over == []


def test_g3_g4_hermes_loopback_passes_post_v14_prompt_at_default_4096_512_caps(private_state):
    """hermes_loopback_advisory_backend succeeds on >4,096 B prompt with default max_input=4096, max_output=512."""
    card, context = _watch_card_unestablished_tp1("SOLUSDT", scan=4)
    assessment = triage_opportunities((TriageCandidate(card, context),), tick_ms=TICK, now_ms=NOW)[0]
    bus, event = _publish(private_state, "g3-loopback", card, context)

    # Confirm public_only prompt itself exceeds 4,096 bytes when causal_context + full event are present
    # (pad strategy/source fields isn't needed if already >4096, or verify via extra metadata/card geometry)
    seen_inputs = []

    class LoopbackHermesHandler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def _send(self, code, payload, headers=()):
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            for k, v in headers:
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            assert self.path == "/v1/runs"
            assert self.headers["X-Hermes-Session-Key"] == ADVISORY_SESSION
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen_inputs.append(body["input"].encode("utf-8"))
            self._send(
                202,
                {"run_id": RUN_ID, "status": "started", "replayed": False},
                (("X-Hermes-Session-Key", ADVISORY_SESSION),),
            )

        def do_GET(self):
            assert self.path == f"/v1/runs/{RUN_ID}"
            reply = FixtureAdvisoryV2Backend(model_executed="gemini-4-hydrogen").generate(
                seen_inputs[-1], model_requested="gemini-4-hydrogen",
                max_input_tokens=4096, max_output_tokens=512, timeout_ms=500,
            )
            # Return output_tokens=None (missing usage block) to exercise BOTH G3 & G4 together
            self._send(
                200,
                {
                    "run_id": RUN_ID,
                    "object": "hermes.run",
                    "status": "completed",
                    "output": reply.output.decode("utf-8"),
                    "runtime": {"provider": "gemini", "model": "gemini-4-hydrogen"},
                },
            )

    cred_dir = private_state / "hermes-g3-creds"
    cred_dir.mkdir(mode=0o700)
    cred_file = cred_dir / CREDENTIAL_NAME
    cred_file.write_bytes(b"synthetic-hermes-g3-token-0001\n")
    cred_file.chmod(0o600)

    # Ensure public_only prompt exceeds 4,096 B by also testing direct NativeHermesAdvisoryBackend.generate on >4300 B
    policy = EventAdvisoryPolicy(
        enabled=True,
        advisory_version="v2",
        render_mode=RENDER_MODE_UNIFIED_PREMIUM_V4,
        native_provider="gemini",
        model_requested="gemini-4-hydrogen",
    )
    assert policy.max_input_tokens == 4096 and policy.max_output_tokens == 512

    with running(HTTPServer(("127.0.0.1", 0), LoopbackHermesHandler)) as server:
        backend = hermes_loopback_advisory_backend(cred_dir, "gemini", port=server.server_port, poll_interval_s=0.01)
        gate = EventAdvisoryGate(bus, policy, backend)
        outcome = gate.run_one_v2(
            clock_ms=lambda: NOW,
            load_card=lambda _: (card, context),
            load_context=lambda *_: {"assessment": assessment},
        )
        assert outcome["status"] == "READY_FOR_DELIVERY"
        assert outcome["delivery_label"] == DELIVERY_LABEL_VERIFIED
        assert len(seen_inputs) == 1

        # Explicitly exercise > 4,300 B payload directly through NativeHermesAdvisoryBackend at max_input_tokens=4096
        base_obj = json.loads(seen_inputs[0])
        base_obj["journal_notes"] = ["Causal context observation note " * 40]
        large_prompt = encode(base_obj).encode("utf-8")
        assert 4300 < len(large_prompt) <= 12_288
        direct_reply = backend.generate(
            large_prompt, model_requested="gemini-4-hydrogen",
            max_input_tokens=4096, max_output_tokens=512, timeout_ms=2000,
        )
        assert len(direct_reply.output) > 512 and direct_reply.output_tokens is None
        assert len(seen_inputs) == 2

        # Prompt exceeding 4096 * 3 bytes still fails closed in NativeHermesAdvisoryBackend
        too_large = b"x" * (4096 * 3 + 1)
        with pytest.raises(ValueError, match="ADVISORY_NATIVE_INPUT_BUDGET"):
            backend.generate(
                too_large, model_requested="gemini-4-hydrogen",
                max_input_tokens=4096, max_output_tokens=512, timeout_ms=2000,
            )


# ---------------------------------------------------------------------------
# G5: Default max_events_per_cycle = 5 Drains Full 5-Symbol Burst
# ---------------------------------------------------------------------------


def test_g5_default_max_events_per_cycle_is_5_and_drains_5_symbol_burst(private_state, monkeypatch):
    """Default max_events_per_cycle=5 drains all 5 daily-use symbols in a single cycle with 0 EVENT_STALE."""
    run_radar = load_infra(monkeypatch, "run_radar")
    default_policy = EventAdvisoryPolicy(enabled=True, advisory_version="v2")
    assert default_policy.max_events_per_cycle == 5
    assert EventAdvisoryPolicy.parse({"enabled": True, "advisory_version": "v2"}).max_events_per_cycle == 5

    bus = EventBus(private_state / "g5_burst.sqlite", EventBusPolicy(enabled=True, cooldown_seconds=0))
    cards_by_id = {}
    contexts_by_id = {}
    events = []
    for idx, sym in enumerate(DAILY_USE_SYMBOLS, start=1):
        card, ctx = _watch_card_unestablished_tp1(sym, scan=10 + idx)
        # Mark card as GENUINE so run_radar._run_event_advisory accepts it via load_card
        genuine_card = card | {
            "evidence": GENUINE,
            "evaluation_receipt": card["evaluation_receipt"] | {
                "source_lane": GENUINE,
                "source_origin": ORIGIN_GENUINE,
            },
        }
        ev, = classify_candidate_events(genuine_card, ctx, tick_ms=TICK)
        cards_by_id[genuine_card["card_id"]] = genuine_card
        contexts_by_id[genuine_card["card_id"]] = ctx
        events.append(ev)

    published = bus.publish(events, now_ms=NOW)
    assert all(status == "ENQUEUED" for status in published.values())
    assert len(published) == 5

    fake_reader = SimpleNamespace(card=lambda cid: cards_by_id.get(cid))
    monkeypatch.setattr(
        "quant_agent_bridge.context_reader.read_card_context",
        lambda root, card, **kwargs: contexts_by_id[card["card_id"]],
    )

    outcomes = run_radar._run_event_advisory(
        bus,
        default_policy,
        private_state,
        fake_reader,
        set(cards_by_id),
        DAILY_USE_SYMBOLS,
        authorized=lambda: True,
        clock_ms=lambda: NOW,
        events=tuple(events),
        tick=TICK,
    )
    assert len(outcomes) == 5
    assert all(row["status"] == "READY_FOR_DELIVERY" for row in outcomes)
    assert all(row["delivery_label"] == DELIVERY_LABEL_VERIFIED for row in outcomes)
    assert all(row["reason"] != "EVENT_STALE" for row in outcomes)
    assert bus.pending(now_ms=NOW) == ()


# ---------------------------------------------------------------------------
# G6: Policy/Cooldown Skips -> DETERMINISTIC_CORE_ONLY vs AI_UNAVAILABLE
#     + 787e07e DeliveryKey / before_send Idempotency Parity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("skip_mode", "expected_label", "expected_note"),
    [
        ("bus_cooldown", DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY, "COOLDOWN"),
        ("gate_symbol_cooldown", DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY, "SYMBOL_COOLDOWN"),
        ("gate_daily_cap", DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY, "DAILY_CAP"),
        ("gate_assessment_unverified", DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY, "ASSESSMENT_UNVERIFIED"),
        ("terminal_invalid_card", DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY, "POLICY_SKIPPED"),
        ("genuine_backend_error", DELIVERY_LABEL_AI_UNAVAILABLE, "RuntimeError"),
        ("gate_backend_timeout", DELIVERY_LABEL_FALLBACK, "BACKEND_TIMEOUT"),
    ],
)
def test_g6_v4_distinguishes_policy_cooldown_skip_from_ai_unavailable(
    private_state, tmp_path, monkeypatch, skip_mode, expected_label, expected_note,
):
    """V4 rendering stamps DETERMINISTIC_CORE_ONLY on policy/cooldown skips and reserves AI_UNAVAILABLE for real faults."""
    card_status = "INVALID" if skip_mode == "terminal_invalid_card" else "WATCH"
    env = _setup_recurrence_env(
        private_state,
        tmp_path,
        monkeypatch,
        tick_ms=TICK_15M,
        event_bus_enabled=True,
        event_advisory={
            "enabled": True,
            "advisory_version": "v2",
            "render_mode": RENDER_MODE_UNIFIED_PREMIUM_V4,
            "native_provider": "local-hermes",
            "model_requested": "gpt-5-fast",
        },
        cards_status_by_symbol={"BTCUSDT": card_status},
    )
    dispatch = env["dispatch"]
    posted_cards = []

    def ok_post(host, port, ctx, path, body, *, token=None):
        if "tenant_access_token" in path:
            return 200, {"code": 0, "tenant_access_token": f"tok_g6_{skip_mode}"}
        posted_cards.append(json.loads(body["content"]))
        return 200, {"code": 0, "data": {"message_id": f"om_g6_{skip_mode}"}}

    monkeypatch.setattr(feishu_sender, "post_json", ok_post)

    if skip_mode == "bus_cooldown":
        orig_publish = EventBus.publish

        def cooldown_publish(self, events, *, now_ms):
            return {ev.event_id: "COOLDOWN" for ev in events}

        monkeypatch.setattr(EventBus, "publish", cooldown_publish)
        monkeypatch.setattr(dispatch, "_run_event_advisory", lambda *args, **kwargs: [])
    elif skip_mode in ("gate_symbol_cooldown", "gate_daily_cap", "gate_backend_timeout"):
        reason_map = {
            "gate_symbol_cooldown": "SYMBOL_COOLDOWN",
            "gate_daily_cap": "DAILY_CAP",
            "gate_backend_timeout": "BACKEND_TIMEOUT",
        }

        def fake_advisory(bus, policy, root, reader, allowed_cards, universe, *,
                          authorized, clock_ms, account_provider=None, events=(), tick=None,
                          horizon_cards=None, horizon_contexts=None):
            btc_card = next(c for c in env["scan_state"]["cards"] if c["symbol"] == "BTCUSDT")
            ev = next(e for e in events if e.source_card_id == btc_card["card_id"])
            fb = fallback_advisory_v2(
                ev, LockedAccountContextProvider().read(),
                tier="FAST", model_requested="gpt-5-fast", now_ms=clock_ms(),
            )
            return [{
                "event_id": ev.event_id,
                "status": "READY_FOR_DELIVERY",
                "reason": reason_map[skip_mode],
                "card_a_delivery_ready": True,
                "render_mode": RENDER_MODE_UNIFIED_PREMIUM_V4,
                "delivery_label": DELIVERY_LABEL_FALLBACK,
                "advisory": fb.to_json_object(),
            }]

        monkeypatch.setattr(dispatch, "_run_event_advisory", fake_advisory)
    elif skip_mode == "gate_assessment_unverified":
        def fake_unverified(bus, policy, root, reader, allowed_cards, universe, *,
                            authorized, clock_ms, account_provider=None, events=(), tick=None,
                            horizon_cards=None, horizon_contexts=None):
            btc_card = next(c for c in env["scan_state"]["cards"] if c["symbol"] == "BTCUSDT")
            ev = next(e for e in events if e.source_card_id == btc_card["card_id"])
            return [{
                "event_id": ev.event_id,
                "status": "REJECTED",
                "reason": "ASSESSMENT_UNVERIFIED",
                "card_a_delivery_ready": False,
            }]

        monkeypatch.setattr(dispatch, "_run_event_advisory", fake_unverified)
    elif skip_mode == "genuine_backend_error":
        def raise_err(*args, **kwargs):
            raise RuntimeError("HERMES_LOOPBACK_ERROR")

        monkeypatch.setattr(dispatch, "_run_event_advisory", raise_err)
    elif skip_mode == "terminal_invalid_card":
        import test_v14_client02_v4_polish as v14_mod

        monkeypatch.setattr(dispatch, "_run_event_advisory", lambda *args, **kwargs: [])
        # Pre-seed a previous WATCH card on the same episode BEFORE _run_v2 reads previous cards,
        # and give the new INVALID card a material invalidation reason so plan_scan emits INVALIDATION.
        prev_tick = TICK_15M - 900_000
        prev_pub_sha = digest(["prev-pub-invalid-g6"])
        prev_ep = digest(["client02-ep", "BTCUSDT", TICK_15M, "INVALID"])
        prev_card = _genuine_watch_card(
            "BTCUSDT",
            tick_ms=prev_tick,
            scan_id=1,
            pub_sha=prev_pub_sha,
            status="WATCH",
            episode_id=prev_ep,
        )
        journal = Journal(private_state / "decision.sqlite", create=True, policy=DEFAULT_POLICY)
        with journal.connect(write=True) as db:
            journal.add_episode(db, prev_card["episode"])
            journal.publish(
                db, prev_card, [("PUBLICATION", {"evaluated_venue_ms": prev_card["evaluated_ms"], "status": "WATCH"})],
            )
        orig_add = Journal.add_episode

        def add_if_missing(db, episode):
            if not db.execute("SELECT 1 FROM episodes WHERE id=?", (episode["episode_id"],)).fetchone():
                orig_add(db, episode)

        monkeypatch.setattr(Journal, "add_episode", staticmethod(add_if_missing))
        orig_watch_card = v14_mod._genuine_watch_card

        def card_with_material_invalidation(*c_args, **c_kwargs):
            if c_kwargs.get("status") == "INVALID" and c_kwargs.get("reasons") is None:
                c_kwargs = c_kwargs | {"reasons": ["STRUCTURAL_INVALIDATION"]}
            return orig_watch_card(*c_args, **c_kwargs)

        monkeypatch.setattr(v14_mod, "_genuine_watch_card", card_with_material_invalidation)

    result = dispatch._run_v2(
        timer_unit_path=env["timer_path"],
        systemd_runner=env["systemd_runner"],
        now=env["now_dt"],
        approval_path=env["approval_path"],
        state_dir=private_state,
        release_manifest_path=env["manifest"],
        expected_uid=os.geteuid(),
        call=lambda cmd, *args: env["execute_scan"]() if cmd == "quant" else pytest.fail("legacy send"),
        release_verifier=lambda *_: None,
    )

    assert result["scan"] == "PUBLISHED"
    assert len(result["unified_opportunity_delivery"]) == 1
    assert result["unified_opportunity_delivery"][0]["status"] == "SENT"
    assert len(posted_cards) == 1

    blob = json.dumps(posted_cards[0], ensure_ascii=False)
    assert expected_label in blob
    assert expected_note in blob
    if expected_label == DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY:
        assert DELIVERY_LABEL_AI_UNAVAILABLE not in blob
        assert DELIVERY_LABEL_FALLBACK not in blob
        assert "AI 暂不可用" not in blob
        assert "AI 研判暂不可用" not in blob
        if skip_mode != "terminal_invalid_card":
            assert "确定性核心模式" in blob
    elif expected_label == DELIVERY_LABEL_AI_UNAVAILABLE:
        assert "AI 研判暂不可用" in blob
        assert "AI AI_UNAVAILABLE" in blob


def test_g6_preserves_787e07e_delivery_key_before_send_reconciliation_and_dedup(private_state, tmp_path, monkeypatch):
    """787e07e DeliveryKey / before_send parity holds under DETERMINISTIC_CORE_ONLY cooldown cards and label transitions."""
    env = _setup_recurrence_env(
        private_state,
        tmp_path,
        monkeypatch,
        tick_ms=TICK_15M,
        event_bus_enabled=True,
        event_advisory={
            "enabled": True,
            "advisory_version": "v2",
            "render_mode": RENDER_MODE_UNIFIED_PREMIUM_V4,
            "native_provider": "local-hermes",
            "model_requested": "gpt-5-fast",
        },
        cards_status_by_symbol={"BTCUSDT": "WATCH"},
    )
    dispatch = env["dispatch"]
    cadence = load_infra(monkeypatch, "cadence_policy")
    posted = []

    def ok_post(host, port, ctx, path, body, *, token=None):
        if "tenant_access_token" in path:
            return 200, {"code": 0, "tenant_access_token": "tok_g6_787e"}
        posted.append(json.loads(body["content"]))
        return 200, {"code": 0, "data": {"message_id": f"om_g6_787e_{len(posted)}"}}

    monkeypatch.setattr(feishu_sender, "post_json", ok_post)
    monkeypatch.setattr(EventBus, "publish", lambda self, events, *, now_ms: {ev.event_id: "COOLDOWN" for ev in events})
    monkeypatch.setattr(dispatch, "_run_event_advisory", lambda *args, **kwargs: [])

    orig_finish = cadence.TickLedger.finish_alert

    class CrashBeforeFinish(BaseException):
        pass

    monkeypatch.setattr(cadence.TickLedger, "finish_alert", lambda *a, **k: (_ for _ in ()).throw(CrashBeforeFinish()))
    monkeypatch.setattr(
        dispatch, "load_sibling",
        lambda name: cadence if name == "cadence_policy" else load_infra(monkeypatch, name),
    )

    with pytest.raises(CrashBeforeFinish):
        dispatch._run_v2(
            timer_unit_path=env["timer_path"],
            systemd_runner=env["systemd_runner"],
            now=env["now_dt"],
            approval_path=env["approval_path"],
            state_dir=private_state,
            release_manifest_path=env["manifest"],
            expected_uid=os.geteuid(),
            call=lambda cmd, *args: env["execute_scan"]() if cmd == "quant" else pytest.fail("legacy send"),
            release_verifier=lambda *_: None,
        )

    assert len(posted) == 1
    assert DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY in json.dumps(posted[0], ensure_ascii=False)
    rendered_digest = digest(posted[0])
    btc_card = next(c for c in env["scan_state"]["cards"] if c["symbol"] == "BTCUSDT")
    assert rendered_digest != digest(btc_card)

    root = radar_state_path(private_state)
    with sqlite3.connect(root / "recurrence.sqlite") as db:
        row = db.execute("SELECT card_id, card_digest, state FROM alert_attempts").fetchone()
    assert row == (btc_card["card_id"], rendered_digest, "RESERVED")

    # Exact reconciliation uses rendered DeliveryKey digest (never loose card digest)
    assert dispatch._outbox_status(private_state, HOME_CHAT, btc_card["card_id"], digest(btc_card)) is None
    assert dispatch._outbox_status(private_state, HOME_CHAT, btc_card["card_id"], rendered_digest) == "SENT"

    monkeypatch.setattr(cadence.TickLedger, "finish_alert", orig_finish)
    ledger = cadence.TickLedger(root / "recurrence.sqlite")
    assert dispatch._reconcile_alerts(ledger, private_state, HOME_CHAT) == [
        {"card_id": btc_card["card_id"], "state": "SENT"},
    ]

    # Duplicate semantic event re-reservation is suppressed even if AI flips from DETERMINISTIC_CORE_ONLY to LLM_VERIFIED
    btc_new_watch_id = digest([
        TRANSITION_POLICY, "BTCUSDT", btc_card["strategy"], btc_card["episode_id"], "NEW_WATCH", (), 1,
    ])
    retry_attempt, retry_fresh = ledger.reserve_alert(
        HOME_CHAT, btc_card["card_id"], "e" * 64, [{"id": btc_new_watch_id, "code": "NEW_WATCH"}],
    )
    assert retry_attempt is None and retry_fresh == []


# ---------------------------------------------------------------------------
# G1: bootstrap_daily_use.py Native Hermes Provider & Model Configuration
# ---------------------------------------------------------------------------


def test_g1_bootstrap_daily_use_writes_native_provider_and_model_and_fails_closed(bootstrap_host, tmp_path, monkeypatch):
    """bootstrap_daily_use writes native_provider + model_requested when --hermes-credentials-dir is configured."""
    bootstrap, args, _, operator, _, _ = bootstrap_host
    preflight = load_infra(monkeypatch, "preflight_radar")

    # 1. Default run without --hermes-credentials-dir omits native_provider
    assert bootstrap.main(args) == 0
    default_cfg = json.loads((operator / "config.json").read_bytes())
    assert "native_provider" not in default_cfg["event_advisory"]

    # 2. Valid --hermes-credentials-dir writes default native_provider=gemini & model_requested=gemini-4-hydrogen
    cred_dir = tmp_path / "hermes-creds-g1"
    cred_dir.mkdir(mode=0o700)
    cred_file = cred_dir / CREDENTIAL_NAME
    cred_file.write_bytes(b"synthetic-g1-hermes-token-0001")
    cred_file.chmod(0o600)

    assert bootstrap.main([
        *args,
        "--advisory-render-mode", RENDER_MODE_UNIFIED_PREMIUM_V4,
        "--hermes-credentials-dir", str(cred_dir),
    ]) == 0
    cfg_default_hermes = json.loads((operator / "config.json").read_bytes())
    assert cfg_default_hermes["event_advisory"]["advisory_version"] == "v2"
    assert cfg_default_hermes["event_advisory"]["render_mode"] == RENDER_MODE_UNIFIED_PREMIUM_V4
    assert cfg_default_hermes["event_advisory"]["native_provider"] == bootstrap.DEFAULT_HERMES_NATIVE_PROVIDER
    assert cfg_default_hermes["event_advisory"]["model_requested"] == bootstrap.DEFAULT_HERMES_MODEL_REQUESTED
    parsed = EventAdvisoryPolicy.parse(cfg_default_hermes["event_advisory"])
    assert parsed.max_events_per_cycle == 5
    report = preflight._check_personal_config(operator, "S3_PLAN_A", expected_uid=0)
    assert report["status"] == "PASS", report["errors"]

    # 3. Explicit --advisory-native-provider and --advisory-model-requested override defaults cleanly
    assert bootstrap.main([
        *args,
        "--hermes-credentials-dir", str(cred_dir),
        "--advisory-native-provider", "local-hermes",
        "--advisory-model-requested", "gpt-5-fast",
    ]) == 0
    cfg_explicit = json.loads((operator / "config.json").read_bytes())
    assert cfg_explicit["event_advisory"]["native_provider"] == "local-hermes"
    assert cfg_explicit["event_advisory"]["model_requested"] == "gpt-5-fast"
    assert preflight._check_personal_config(operator, "S3_PLAN_A", expected_uid=0)["status"] == "PASS"

    # 4. Subsequent refresh with --hermes-credentials-dir preserves existing non-fixture provider & model
    assert bootstrap.main([*args, "--hermes-credentials-dir", str(cred_dir)]) == 0
    cfg_preserved = json.loads((operator / "config.json").read_bytes())
    assert cfg_preserved["event_advisory"]["native_provider"] == "local-hermes"
    assert cfg_preserved["event_advisory"]["model_requested"] == "gpt-5-fast"

    # 5. Fail-closed checks: fixture model with native_provider -> exit 1; invalid model -> exit 1
    assert bootstrap.main([
        *args,
        "--hermes-credentials-dir", str(cred_dir),
        "--advisory-native-provider", "gemini",
        "--advisory-model-requested", "fixture-v1",
    ]) == 1
    assert bootstrap.main([
        *args,
        "--hermes-credentials-dir", str(cred_dir),
        "--advisory-native-provider", "INVALID PROVIDER!",
    ]) == 1

    # 6. Fresh operator config: non-fixture model_requested WITHOUT native_provider fails closed
    operator_fresh = tmp_path / "operator-fresh"
    operator_fresh.mkdir(mode=0o700)
    assert bootstrap.main([
        *args,
        "--operator-state-dir", str(operator_fresh),
        "--advisory-model-requested", "gemini-4-hydrogen",
    ]) == 1

    # 7. Bad credential permissions still fail closed
    cred_file.chmod(0o644)
    assert bootstrap.main([*args, "--hermes-credentials-dir", str(cred_dir)]) == 1
