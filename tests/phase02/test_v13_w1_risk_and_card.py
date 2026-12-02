"""QUANT v1.3 Wave 1 (Track 2) offline verification suite.

Covers:
1. Named OwnerRiskPolicy profiles (RESEARCH_SHADOW, CONSERVATIVE_PILOT, STANDARD, OWNER_CEILING)
   with fail-closed lower/upper bounds and missing-input preservation.
2. Sequential multi-horizon portfolio risk-budget reservation (`reserve_portfolio_risk_batch`)
   preventing risk/cluster/leverage/margin double-spend across concurrent candidates.
3. Unified cross-horizon opportunity selection (`CandidateOpportunityV2`), same-episode
   deduplication, multi-horizon coexistence (`INTRADAY` + `SWING_SHORT` + `SWING_MEDIUM`),
   and explicit `OPPOSING_HORIZON_CONFLICT` tagging without fabricated probabilities.
4. Versioned advisory eligibility (`ENGINEERING_QUALIFIED` / `ADVISORY_ELIGIBLE`) and
   economic status (`UNVALIDATED` / `FROZEN_CONTROL` / `ECONOMICALLY_QUALIFIED`) policy,
   Card A & Card B contract rendering, legacy enum preservation, and LLM veto/qualification
   override blocking (F06: zero `L1_*`/`L2_*`/`L3_*` enum naming).
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
import json

import pytest

from quant_agent_bridge.advisory_policy import (
    ADVISORY_ELIGIBILITIES,
    ECONOMIC_STATUSES,
    AdvisoryEligibilityPolicyV1,
    AdvisoryMetadataV1,
    StrategyQualificationRecordV1,
    require_advisory_metadata_binding,
)
from quant_agent_bridge.event_advisory import (
    DELIVERY_LABEL_FALLBACK,
    DELIVERY_LABEL_VERIFIED,
    FixtureAdvisoryV2Backend,
    advisory_prompt_v2,
    build_authoritative_numbers,
    route_advisory_tier,
    verify_advisory_v2,
)
from quant_agent_bridge.event_llm_gate import EventAdvisoryGate
from quant_agent_bridge.facade import BridgeError
from quant_agent_bridge.feishu_card import (
    render_card,
    render_event_advisory_v2,
    render_event_cards_v2,
)
from quant_core.account_context import AccountRiskSnapshotV1, OpenOrderSnapshotV1
from quant_core.model import digest
from quant_core.monitoring_contracts import (
    MARKET_STATUSES,
    LockedAccountContextProvider,
    utc_timestamp,
)
from quant_core.opportunity_triage import (
    CANDIDATE_OPPORTUNITY_V2_SCHEMA,
    HORIZON_LANES,
    OPPOSING_HORIZON_CONFLICT,
    TriageCandidateV2,
    select_cross_horizon_opportunities,
    validate_candidate_opportunity_v2,
)
from quant_core.portfolio_risk import (
    ADVISORY_RESERVATION_DISCLAIMER,
    MAX_PER_TRADE_RISK_PCT,
    MAX_PORTFOLIO_RISK_PCT,
    PILOT_MAX_PER_TRADE_RISK_PCT,
    PILOT_MAX_PORTFOLIO_RISK_PCT,
    PILOT_MIN_PER_TRADE_RISK_PCT,
    PILOT_MIN_PORTFOLIO_RISK_PCT,
    RISK_PROFILES,
    ActiveAdvisoryReservationV1,
    InstrumentConstraints,
    OwnerRiskPolicy,
    RiskReservationRequestV1,
    reconcile_active_advisory_reservations,
    reserve_portfolio_risk_batch,
    size_position_fixed_r,
)
from quant_core.prospective_scorecard import ProspectiveScorecard
from quant_core.strategy_contracts import GOVERNANCE_CEILINGS

from test_w2_fix_b1_integration import NOW, POLICY, TICK, _assessment, _candidate, _publish
from test_w2b1_triage_sizing_llm_guardian import (
    RISK_SCHEMA,
    SINGLE_ASSET,
    _fresh_account,
    _orders,
    _pos,
    _triage_card,
)


INSTRUMENT = InstrumentConstraints(
    step_size=Decimal("0.01"),
    tick_size=Decimal("0.1"),
    min_qty=Decimal("0.01"),
    min_notional=Decimal("10"),
)


def _v2_card(
    *,
    symbol: str = "BTCUSDT",
    status: str = "WATCH",
    direction: str = "LONG",
    strategy_id: str = "SWEEP_RECLAIM_SHADOW_V1",
    horizon_lane: str = "INTRADAY",
    episode_id: str | None = None,
    scan: int = 1,
    entry: str = "100",
    stop: str = "95",
    tp1: str = "115",
    evaluated_offset_ms: int = 0,
) -> dict:
    card = _triage_card(
        symbol=symbol,
        status=status,
        direction=direction,
        entry=entry,
        stop=stop,
        tp1=tp1,
        scan=scan,
    )
    ep = episode_id or digest(["v13-w1-ep", strategy_id, horizon_lane, symbol, direction])
    card["episode_id"] = ep
    if isinstance(card.get("episode"), dict):
        card["episode"]["episode_id"] = ep
        card["episode"]["horizon_lane"] = horizon_lane
    else:
        card["episode"] = {"episode_id": ep, "direction": direction, "horizon_lane": horizon_lane}
    card["strategy_id"] = strategy_id
    card["horizon_lane"] = horizon_lane
    if evaluated_offset_ms:
        card["evaluated_ms"] = card["evaluated_ms"] + evaluated_offset_ms
        card["card_id"] = digest(["v13-w1-card", symbol, strategy_id, horizon_lane, ep, scan, evaluated_offset_ms])
    return card


# ---------------------------------------------------------------------------
# 1. Risk Profiles & Lower-Bound Support
# ---------------------------------------------------------------------------


def test_risk_profiles_defaults_bounds_and_fail_closed_validation():
    assert RISK_PROFILES == ("RESEARCH_SHADOW", "CONSERVATIVE_PILOT", "STANDARD", "OWNER_CEILING")

    shadow = OwnerRiskPolicy.from_profile("RESEARCH_SHADOW")
    assert shadow.risk_profile == "RESEARCH_SHADOW"
    assert shadow.per_trade_risk_pct == Decimal("0")
    assert shadow.max_portfolio_risk_pct == Decimal("0")
    assert shadow.correlated_cluster_risk_pct == Decimal("0")

    pilot_default = OwnerRiskPolicy.from_profile("CONSERVATIVE_PILOT")
    assert pilot_default.risk_profile == "CONSERVATIVE_PILOT"
    assert pilot_default.per_trade_risk_pct == PILOT_MIN_PER_TRADE_RISK_PCT == Decimal("0.0025")
    assert pilot_default.max_portfolio_risk_pct == PILOT_MIN_PORTFOLIO_RISK_PCT == Decimal("0.01")

    pilot_upper = OwnerRiskPolicy(
        risk_profile="CONSERVATIVE_PILOT",
        per_trade_risk_pct=PILOT_MAX_PER_TRADE_RISK_PCT,
        max_portfolio_risk_pct=PILOT_MAX_PORTFOLIO_RISK_PCT,
        correlated_cluster_risk_pct=Decimal("0.015"),
    )
    assert pilot_upper.per_trade_risk_pct == Decimal("0.005")
    assert pilot_upper.max_portfolio_risk_pct == Decimal("0.02")
    assert pilot_upper.correlated_cluster_risk_pct == Decimal("0.015")

    standard = OwnerRiskPolicy()
    assert standard.risk_profile == "STANDARD"
    assert standard.per_trade_risk_pct == Decimal("0.02")
    assert standard.max_portfolio_risk_pct == Decimal("0.06")

    ceiling = OwnerRiskPolicy.from_profile("OWNER_CEILING")
    assert ceiling.risk_profile == "OWNER_CEILING"
    assert ceiling.per_trade_risk_pct == MAX_PER_TRADE_RISK_PCT == Decimal("0.04")
    assert ceiling.max_portfolio_risk_pct == MAX_PORTFOLIO_RISK_PCT == Decimal("0.10")

    invalid_cases = (
        {"risk_profile": "UNKNOWN_PROFILE"},
        # RESEARCH_SHADOW must remain strictly 0%
        {"risk_profile": "RESEARCH_SHADOW", "per_trade_risk_pct": Decimal("0.0025")},
        {"risk_profile": "RESEARCH_SHADOW", "max_portfolio_risk_pct": Decimal("0.01")},
        {"risk_profile": "RESEARCH_SHADOW", "correlated_cluster_risk_pct": Decimal("0.01")},
        # <= 0 fails closed on all live-sized profiles
        {"risk_profile": "CONSERVATIVE_PILOT", "per_trade_risk_pct": Decimal("0")},
        {"risk_profile": "CONSERVATIVE_PILOT", "per_trade_risk_pct": Decimal("-0.0025")},
        {"risk_profile": "CONSERVATIVE_PILOT", "max_portfolio_risk_pct": Decimal("0")},
        {"risk_profile": "STANDARD", "per_trade_risk_pct": Decimal("0")},
        {"risk_profile": "OWNER_CEILING", "per_trade_risk_pct": Decimal("0")},
        # CONSERVATIVE_PILOT bounds strictly enforced (0.25%-0.5% trade, 1%-2% portfolio)
        {"risk_profile": "CONSERVATIVE_PILOT", "per_trade_risk_pct": Decimal("0.0024")},
        {"risk_profile": "CONSERVATIVE_PILOT", "per_trade_risk_pct": Decimal("0.0051")},
        {"risk_profile": "CONSERVATIVE_PILOT", "max_portfolio_risk_pct": Decimal("0.0099")},
        {"risk_profile": "CONSERVATIVE_PILOT", "max_portfolio_risk_pct": Decimal("0.0201")},
        # Hard ceilings 4% / 10% never breached
        {"risk_profile": "STANDARD", "per_trade_risk_pct": Decimal("0.0401")},
        {"risk_profile": "STANDARD", "max_portfolio_risk_pct": Decimal("0.1001")},
        {"risk_profile": "OWNER_CEILING", "per_trade_risk_pct": Decimal("0.041")},
        {"risk_profile": "OWNER_CEILING", "max_portfolio_risk_pct": Decimal("0.101")},
        # Missing / invalid fee or slippage fails closed
        {"risk_profile": "CONSERVATIVE_PILOT", "fee_bps": None},
        {"risk_profile": "CONSERVATIVE_PILOT", "slippage_bps": None},
    )
    for kwargs in invalid_cases:
        with pytest.raises(ValueError):
            OwnerRiskPolicy(**kwargs)


def test_conservative_pilot_and_research_shadow_sizing_and_missing_inputs():
    clean_acct = _fresh_account(equity="10000", available="10000", initial="0", gross="0", net="0", lev="0", count=0)
    pilot = OwnerRiskPolicy.from_profile("CONSERVATIVE_PILOT", per_trade_risk_pct=Decimal("0.005"), max_portfolio_risk_pct=Decimal("0.02"))

    # 0.5% of 10,000 = 50 USDT per-trade budget. entry=100, stop=90 -> unit_risk=10.19 -> floor(50/10.19, 0.01) = 4.90
    sized = size_position_fixed_r(
        account=clean_acct,
        positions=(),
        symbol="BTCUSDT",
        direction="LONG",
        entry_price="100",
        stop_price="90",
        instrument=INSTRUMENT,
        policy=pilot,
        open_orders=_orders(),
        now_ms=NOW,
        instrument_leverage="5",
        maintenance_margin_rate="0.005",
    )
    assert sized.status == "OK"
    assert sized.risk_profile == "CONSERVATIVE_PILOT"
    assert sized.per_trade_budget_usdt == "50"
    assert sized.quantity == "4.9"
    assert Decimal(sized.actual_risk_usdt) <= Decimal("50")

    # RESEARCH_SHADOW enforces 0% exposure even when account & inputs are completely valid
    shadow_sized = size_position_fixed_r(
        account=clean_acct,
        positions=(),
        symbol="BTCUSDT",
        direction="LONG",
        entry_price="100",
        stop_price="90",
        instrument=INSTRUMENT,
        policy=OwnerRiskPolicy.from_profile("RESEARCH_SHADOW"),
        open_orders=_orders(),
        now_ms=NOW,
        instrument_leverage="5",
        maintenance_margin_rate="0.005",
    )
    assert shadow_sized.status == "SIZING_UNAVAILABLE"
    assert shadow_sized.reason_code == "RESEARCH_SHADOW_ZERO_EXPOSURE"
    assert shadow_sized.risk_profile == "RESEARCH_SHADOW"
    assert shadow_sized.quantity is None
    assert shadow_sized.per_trade_budget_usdt == "0"

    # Missing account/stop/policy still return SIZING_UNAVAILABLE with exact missing-input reason codes
    locked = AccountRiskSnapshotV1(RISK_SCHEMA, None, "UNAVAILABLE_LOCKED", SINGLE_ASSET, None, None, None, None, None, None, None)
    for overrides, expected_reason in (
        ({"account": locked}, "ACCOUNT_UNAVAILABLE_LOCKED"),
        ({"stop_price": None}, "MISSING_ENTRY_OR_STOP"),
        ({"policy": None}, "INVALID_RISK_POLICY"),
    ):
        base = dict(
            account=clean_acct,
            positions=(),
            symbol="BTCUSDT",
            direction="LONG",
            entry_price="100",
            stop_price="90",
            instrument=INSTRUMENT,
            policy=pilot,
            open_orders=_orders(),
            now_ms=NOW,
            instrument_leverage="5",
            maintenance_margin_rate="0.005",
        )
        res = size_position_fixed_r(**(base | overrides))
        assert res.status == "SIZING_UNAVAILABLE" and res.reason_code == expected_reason
        assert res.quantity is None


# ---------------------------------------------------------------------------
# 2. Sequential Multi-Horizon Batch Risk-Budget Reservation
# ---------------------------------------------------------------------------


def test_sequential_batch_risk_reservation_prevents_double_spend():
    # Clean 10,000 USDT account under CONSERVATIVE_PILOT:
    # 0.5% per trade = 50 USDT, 1.2% portfolio = 120 USDT, 1.2% cluster = 120 USDT.
    acct = _fresh_account(equity="10000", available="10000", initial="0", gross="0", net="0", lev="0", count=0)
    pilot = OwnerRiskPolicy(
        risk_profile="CONSERVATIVE_PILOT",
        per_trade_risk_pct=Decimal("0.005"),
        max_portfolio_risk_pct=Decimal("0.012"),
        correlated_cluster_risk_pct=Decimal("0.012"),
    )

    # Four concurrent multi-horizon / correlated candidates requesting 50 USDT each (200 USDT naive total > 120 cap)
    requests = (
        RiskReservationRequestV1(
            candidate_id="cand-btc-intraday",
            symbol="BTCUSDT",
            direction="LONG",
            entry_price="100",
            stop_price="90",
            instrument=INSTRUMENT,
            instrument_leverage="5",
            maintenance_margin_rate="0.005",
            horizon_lane="INTRADAY",
            strategy_id="SWEEP_RECLAIM_SHADOW_V1",
        ),
        RiskReservationRequestV1(
            candidate_id="cand-btc-missing-stop",
            symbol="BTCUSDT",
            direction="LONG",
            entry_price="100",
            stop_price=None,
            instrument=INSTRUMENT,
            instrument_leverage="5",
            maintenance_margin_rate="0.005",
            horizon_lane="SWING_SHORT",
            strategy_id="TREND_PULLBACK_SHADOW_V1",
        ),
        RiskReservationRequestV1(
            candidate_id="cand-btc-swing-short",
            symbol="BTCUSDT",
            direction="LONG",
            entry_price="100",
            stop_price="90",
            instrument=INSTRUMENT,
            instrument_leverage="5",
            maintenance_margin_rate="0.005",
            horizon_lane="SWING_SHORT",
            strategy_id="TREND_PULLBACK_SHADOW_V1",
        ),
        RiskReservationRequestV1(
            candidate_id="cand-eth-swing-medium",
            symbol="ETHUSDT",
            direction="LONG",
            entry_price="100",
            stop_price="90",
            instrument=INSTRUMENT,
            instrument_leverage="5",
            maintenance_margin_rate="0.005",
            horizon_lane="SWING_MEDIUM",
            strategy_id="SQUEEZE_OI_SHADOW_V1",
        ),
        RiskReservationRequestV1(
            candidate_id="cand-sol-exhausted",
            symbol="SOLUSDT",
            direction="LONG",
            entry_price="100",
            stop_price="90",
            instrument=INSTRUMENT,
            instrument_leverage="5",
            maintenance_margin_rate="0.005",
            horizon_lane="INTRADAY",
            strategy_id="SWEEP_RECLAIM_SHADOW_V1",
        ),
    )

    batch = reserve_portfolio_risk_batch(
        requests,
        account=acct,
        positions=(),
        policy=pilot,
        open_orders=_orders(),
        now_ms=NOW,
    )
    assert batch.risk_profile == "CONSERVATIVE_PILOT"
    assert len(batch.items) == 5

    # Item 0: full per-trade budget (~49.93 USDT)
    assert batch.items[0].sizing.status == "OK"
    assert Decimal(batch.items[0].reserved_risk_usdt) <= Decimal("50")
    assert batch.items[0].sizing.binding_constraint == "PER_TRADE_RISK_BUDGET"

    # Item 1: invalid stop consumes 0 budget
    assert batch.items[1].sizing.status == "SIZING_UNAVAILABLE"
    assert batch.items[1].sizing.reason_code == "MISSING_ENTRY_OR_STOP"
    assert batch.items[1].reserved_risk_usdt == "0"

    # Item 2: second full ~49.93 USDT (total ~99.86 <= 120)
    assert batch.items[2].sizing.status == "OK"
    assert Decimal(batch.items[2].sizing.existing_portfolio_risk_usdt) == Decimal(batch.items[0].reserved_risk_usdt)

    # Item 3: capped by remaining ~20.14 USDT portfolio budget (< 50 per-trade budget!)
    assert batch.items[3].sizing.status == "OK"
    assert batch.items[3].sizing.binding_constraint == "PORTFOLIO_RISK_BUDGET"
    assert Decimal(batch.items[3].reserved_risk_usdt) < Decimal("25")

    # Item 4: remaining budget (~0.06 USDT) cannot meet min_notional/min_qty or is exhausted -> fails closed!
    assert batch.items[4].sizing.status == "SIZING_UNAVAILABLE"
    assert batch.items[4].reserved_risk_usdt == "0"

    # Total reserved risk across all concurrent candidates NEVER exceeds 120 USDT portfolio ceiling!
    sum_reserved = sum(Decimal(item.reserved_risk_usdt) for item in batch.items)
    assert sum_reserved == Decimal(batch.total_reserved_risk_usdt)
    assert sum_reserved <= Decimal("120")
    assert Decimal(batch.ending_portfolio_risk_usdt) == sum_reserved

    # Duplicate candidate_id fails closed
    with pytest.raises(ValueError, match="DUPLICATE_RESERVATION_CANDIDATE_ID"):
        reserve_portfolio_risk_batch(
            (requests[0], requests[0]),
            account=acct,
            positions=(),
            policy=pilot,
            open_orders=_orders(),
            now_ms=NOW,
        )


# ---------------------------------------------------------------------------
# 3. Unified Cross-Horizon Opportunity Selection & Conflict Resolution
# ---------------------------------------------------------------------------


def test_cross_horizon_selection_dedupes_repeats_preserves_horizons_and_tags_conflicts(private_state):
    assert HORIZON_LANES == ("INTRADAY", "SWING_SHORT", "SWING_MEDIUM")

    ep_intra = digest(["ep-btc-intraday-long"])
    ep_short = digest(["ep-btc-swing-short-long"])
    ep_medium = digest(["ep-btc-swing-medium-short"])

    # Same-mechanism / same-episode repeat on INTRADAY (older vs newer publication)
    btc_intra_older = _v2_card(
        symbol="BTCUSDT",
        status="WATCH",
        direction="LONG",
        strategy_id="SWEEP_RECLAIM_SHADOW_V1",
        horizon_lane="INTRADAY",
        episode_id=ep_intra,
        scan=1,
        entry="100",
        stop="95",
        tp1="115",
    )
    btc_intra_newer = _v2_card(
        symbol="BTCUSDT",
        status="EXECUTABLE",
        direction="LONG",
        strategy_id="SWEEP_RECLAIM_SHADOW_V1",
        horizon_lane="INTRADAY",
        episode_id=ep_intra,
        scan=2,
        entry="100",
        stop="95",
        tp1="115",
        evaluated_offset_ms=500,
    )
    # Distinct concurrent horizon on same symbol (SWING_SHORT LONG)
    btc_swing_short = _v2_card(
        symbol="BTCUSDT",
        status="WATCH",
        direction="LONG",
        strategy_id="TREND_PULLBACK_SHADOW_V1",
        horizon_lane="SWING_SHORT",
        episode_id=ep_short,
        scan=3,
        entry="100",
        stop="92",
        tp1="120",
    )
    # Opposing direction on same symbol across horizon (SWING_MEDIUM SHORT)
    btc_swing_medium_short = _v2_card(
        symbol="BTCUSDT",
        status="WATCH",
        direction="SHORT",
        strategy_id="SQUEEZE_OI_SHADOW_V1",
        horizon_lane="SWING_MEDIUM",
        episode_id=ep_medium,
        scan=4,
        entry="100",
        stop="105",
        tp1="85",
    )

    scorecard = ProspectiveScorecard(private_state / "v13_scorecard.sqlite")
    selection = select_cross_horizon_opportunities(
        (
            TriageCandidateV2(btc_intra_older, "SWEEP_RECLAIM_SHADOW_V1", "INTRADAY"),
            TriageCandidateV2(btc_intra_newer, "SWEEP_RECLAIM_SHADOW_V1", "INTRADAY"),
            TriageCandidateV2(btc_swing_short, "TREND_PULLBACK_SHADOW_V1", "SWING_SHORT"),
            TriageCandidateV2(btc_swing_medium_short, "SQUEEZE_OI_SHADOW_V1", "SWING_MEDIUM"),
        ),
        tick_ms=TICK,
        now_ms=NOW,
        scorecard=scorecard,
    )

    # 1 repeat collapsed, 3 distinct horizon opportunities preserved concurrently!
    assert selection.deduplicated_count == 1
    assert len(selection.opportunities) == 3
    by_horizon = {opp.horizon_lane: opp for opp in selection.opportunities}
    assert set(by_horizon) == {"INTRADAY", "SWING_SHORT", "SWING_MEDIUM"}

    # Newer INTRADAY evaluation won deduplication; legacy statuses untouched
    intra = by_horizon["INTRADAY"]
    sw_short = by_horizon["SWING_SHORT"]
    sw_medium = by_horizon["SWING_MEDIUM"]
    assert intra.source_card_id == btc_intra_newer["card_id"]
    assert intra.market_status == "EXECUTABLE"
    assert sw_short.market_status == "WATCH"
    assert sw_medium.market_status == "WATCH"

    # Versioned V2 identity tuple & round-trip JSON validation
    assert intra.schema == CANDIDATE_OPPORTUNITY_V2_SCHEMA
    assert intra.identity_tuple == (
        "SWEEP_RECLAIM_SHADOW_V1",
        "INTRADAY",
        "BTCUSDT",
        "LONG",
        ep_intra,
        btc_intra_newer["evaluation_receipt"]["source_publication_sha256"],
    )
    roundtrip = validate_candidate_opportunity_v2(intra.to_json_object())
    assert roundtrip == intra

    # Opposing-horizon conflict detection links LONG horizons <-> SHORT horizon symmetrically
    assert intra.conflict_tags == (OPPOSING_HORIZON_CONFLICT,)
    assert intra.conflicting_opportunity_ids == (sw_medium.opportunity_id,)
    assert sw_short.conflict_tags == (OPPOSING_HORIZON_CONFLICT,)
    assert sw_short.conflicting_opportunity_ids == (sw_medium.opportunity_id,)
    assert sw_medium.conflict_tags == (OPPOSING_HORIZON_CONFLICT,)
    assert sw_medium.conflicting_opportunity_ids == tuple(sorted((intra.opportunity_id, sw_short.opportunity_id)))
    assert len(selection.conflict_pairs) == 2

    # No fabricated win probabilities or confidence percentages in serialized schema
    serialized = json.dumps(selection.to_json_object()).lower()
    for forbidden in ("win_prob", "win_rate", "confidence_pct", "confidence_score", "probability"):
        assert forbidden not in serialized


# ---------------------------------------------------------------------------
# 4. Advisory Eligibility & Economic Status Policy, Card A/B Contract & Anti-Override
# ---------------------------------------------------------------------------


def test_advisory_eligibility_policy_separate_fields_and_legacy_enum_preservation():
    assert ADVISORY_ELIGIBILITIES == ("ENGINEERING_QUALIFIED", "ADVISORY_ELIGIBLE")
    assert ECONOMIC_STATUSES == ("UNVALIDATED", "FROZEN_CONTROL", "ECONOMICALLY_QUALIFIED")
    # F06: ensure zero L1_/L2_/L3_ enum names to prevent confusion with API Layers 1/2/3
    for val in (*ADVISORY_ELIGIBILITIES, *ECONOMIC_STATUSES):
        assert not val.startswith(("L1_", "L2_", "L3_"))
    # Legacy enums strictly untouched
    assert GOVERNANCE_CEILINGS == frozenset({"ELIGIBLE_ALLOWED", "SHADOW_ONLY"})
    assert MARKET_STATUSES == ("NO_SETUP", "WATCH", "EXECUTABLE", "INVALID")

    # Invalid qualification combinations fail closed
    with pytest.raises(ValueError, match="ENGINEERING_QUALIFIED_MUST_USE_RESEARCH_SHADOW"):
        StrategyQualificationRecordV1(
            strategy_id="SWEEP_RECLAIM_SHADOW_V1",
            horizon_lane="INTRADAY",
            advisory_eligibility="ENGINEERING_QUALIFIED",
            economic_status="UNVALIDATED",
            legacy_governance_ceiling="SHADOW_ONLY",
            max_risk_profile="CONSERVATIVE_PILOT",
        )
    with pytest.raises(ValueError, match="ENGINEERING_QUALIFIED_CANNOT_CLAIM_ECONOMICALLY_QUALIFIED"):
        StrategyQualificationRecordV1(
            strategy_id="SWEEP_RECLAIM_SHADOW_V1",
            horizon_lane="INTRADAY",
            advisory_eligibility="ENGINEERING_QUALIFIED",
            economic_status="ECONOMICALLY_QUALIFIED",
            legacy_governance_ceiling="SHADOW_ONLY",
            max_risk_profile="RESEARCH_SHADOW",
        )
    with pytest.raises(ValueError, match="UNVALIDATED_CANDIDATE_RISK_CAP_EXCEEDED"):
        StrategyQualificationRecordV1(
            strategy_id="SWEEP_RECLAIM_SHADOW_V1",
            horizon_lane="INTRADAY",
            advisory_eligibility="ADVISORY_ELIGIBLE",
            economic_status="UNVALIDATED",
            legacy_governance_ceiling="SHADOW_ONLY",
            max_risk_profile="STANDARD",
        )
    with pytest.raises(ValueError, match="TRADE_EXECUTION_FORBIDDEN"):
        AdvisoryEligibilityPolicyV1(allow_unvalidated_personal_advisory=True, trade_execution_enabled=True)  # type: ignore[arg-type]

    eng_record = StrategyQualificationRecordV1(
        strategy_id="SQUEEZE_OI_SHADOW_V1",
        horizon_lane="SWING_MEDIUM",
        advisory_eligibility="ENGINEERING_QUALIFIED",
        economic_status="UNVALIDATED",
        legacy_governance_ceiling="SHADOW_ONLY",
        max_risk_profile="RESEARCH_SHADOW",
    )
    advisory_unvalidated = StrategyQualificationRecordV1(
        strategy_id="SWEEP_RECLAIM_SHADOW_V1",
        horizon_lane="INTRADAY",
        advisory_eligibility="ADVISORY_ELIGIBLE",
        economic_status="UNVALIDATED",
        legacy_governance_ceiling="SHADOW_ONLY",
        max_risk_profile="CONSERVATIVE_PILOT",
    )
    b2_control = StrategyQualificationRecordV1(
        strategy_id="B2_TREND_SETUP_V1",
        horizon_lane="SWING_SHORT",
        advisory_eligibility="ADVISORY_ELIGIBLE",
        economic_status="FROZEN_CONTROL",
        legacy_governance_ceiling="ELIGIBLE_ALLOWED",
        max_risk_profile="STANDARD",
    )
    econ_qualified = StrategyQualificationRecordV1(
        strategy_id="VALIDATED_STRAT_V1",
        horizon_lane="SWING_SHORT",
        advisory_eligibility="ADVISORY_ELIGIBLE",
        economic_status="ECONOMICALLY_QUALIFIED",
        legacy_governance_ceiling="ELIGIBLE_ALLOWED",
        max_risk_profile="STANDARD",
    )

    # Default policy has unvalidated personal advisory disabled (fail closed)
    default_policy = AdvisoryEligibilityPolicyV1()
    assert default_policy.allow_unvalidated_personal_advisory is False
    denied_default = default_policy.evaluate(advisory_unvalidated, legacy_market_status="WATCH")
    assert not denied_default.eligible
    assert "UNVALIDATED_PERSONAL_ADVISORY_DISABLED" in denied_default.veto_reasons

    # Explicit Owner personal advisory pilot policy
    owner_pilot = AdvisoryEligibilityPolicyV1.owner_personal_advisory_pilot(
        owner_authorization_ref="OWNER-GEMINI4-2026-12-02T09:18:57Z",
    )
    # ENGINEERING_QUALIFIED is still vetoed
    eng_dec = owner_pilot.evaluate(eng_record, legacy_market_status="WATCH", requested_risk_profile="RESEARCH_SHADOW")
    assert not eng_dec.eligible and "ENGINEERING_ONLY_NOT_ADVISORY_ELIGIBLE" in eng_dec.veto_reasons

    # ADVISORY_ELIGIBLE + UNVALIDATED allowed under CONSERVATIVE_PILOT, legacy SHADOW_ONLY + WATCH preserved
    adv_dec = owner_pilot.evaluate(
        advisory_unvalidated,
        legacy_market_status="WATCH",
        requested_risk_profile="CONSERVATIVE_PILOT",
    )
    assert adv_dec.eligible
    assert adv_dec.advisory_eligibility == "ADVISORY_ELIGIBLE"
    assert adv_dec.economic_status == "UNVALIDATED"
    assert adv_dec.badge_required is True
    assert adv_dec.legacy_governance_ceiling == "SHADOW_ONLY"
    assert adv_dec.legacy_market_status == "WATCH"
    assert adv_dec.trade_execution_enabled is False

    # Requesting STANDARD on UNVALIDATED candidate is vetoed
    adv_over = owner_pilot.evaluate(advisory_unvalidated, legacy_market_status="WATCH", requested_risk_profile="STANDARD")
    assert not adv_over.eligible
    assert "RISK_PROFILE_EXCEEDS_QUALIFICATION_CAP" in adv_over.veto_reasons
    assert "UNVALIDATED_CANDIDATE_RISK_PROFILE_FORBIDDEN" in adv_over.veto_reasons

    # NO_SETUP legacy status is vetoed without mutating legacy_market_status
    no_setup_dec = owner_pilot.evaluate(advisory_unvalidated, legacy_market_status="NO_SETUP")
    assert not no_setup_dec.eligible and "LEGACY_MARKET_STATUS_INELIGIBLE" in no_setup_dec.veto_reasons

    # Frozen control B2 carries FROZEN_CONTROL badge and preserves ELIGIBLE_ALLOWED
    b2_dec = owner_pilot.evaluate(b2_control, legacy_market_status="EXECUTABLE", requested_risk_profile="CONSERVATIVE_PILOT")
    assert b2_dec.eligible
    assert b2_dec.advisory_eligibility == "ADVISORY_ELIGIBLE"
    assert b2_dec.economic_status == "FROZEN_CONTROL"
    assert b2_dec.legacy_governance_ceiling == "ELIGIBLE_ALLOWED"
    assert b2_dec.legacy_market_status == "EXECUTABLE"

    # ECONOMICALLY_QUALIFIED allowed under STANDARD even when unvalidated pilot is off (still trade_execution_enabled=False)
    econ_dec = default_policy.evaluate(econ_qualified, legacy_market_status="EXECUTABLE", requested_risk_profile="STANDARD")
    assert econ_dec.eligible and econ_dec.trade_execution_enabled is False


def test_advisory_cards_display_required_fields_and_block_veto_and_llm_overrides(private_state):
    card, context = _candidate(symbol="BTCUSDT")
    card["strategy"] = "SWEEP_RECLAIM_SHADOW_V1"
    card["strategy_id"] = "SWEEP_RECLAIM_SHADOW_V1"
    card["strategy_version"] = "1"
    card["horizon_lane"] = "INTRADAY"
    card["episode"]["horizon_lane"] = "INTRADAY"
    bus, event = _publish(private_state, "v13-advisory-card", card, context)
    conflict_id = digest(["opposing-swing-medium-short"])

    owner_pilot = AdvisoryEligibilityPolicyV1.owner_personal_advisory_pilot(
        owner_authorization_ref="OWNER-GEMINI4-2026-12-02T09:18:57Z",
        policy_version="1.3",
    )
    advisory_record = StrategyQualificationRecordV1(
        strategy_id="SWEEP_RECLAIM_SHADOW_V1",
        strategy_version="1",
        horizon_lane="INTRADAY",
        advisory_eligibility="ADVISORY_ELIGIBLE",
        economic_status="UNVALIDATED",
        legacy_governance_ceiling="SHADOW_ONLY",
        max_risk_profile="CONSERVATIVE_PILOT",
    )
    decision = owner_pilot.evaluate(
        advisory_record,
        legacy_market_status=card["market_status"],
        requested_risk_profile="CONSERVATIVE_PILOT",
        conflict_tags=(OPPOSING_HORIZON_CONFLICT,),
        conflicting_opportunity_ids=(conflict_id,),
        card=card,
    )
    meta = AdvisoryMetadataV1.from_decision(decision, card=card)

    # Opposing horizon conflict escalates routing tier to STRONG
    tier, reasons = route_advisory_tier(event, card=card, advisory_metadata=meta)
    assert tier == "STRONG"
    assert OPPOSING_HORIZON_CONFLICT in reasons

    # End-to-end verified Card A + Card B through EventAdvisoryGate
    gate = EventAdvisoryGate(bus, POLICY, FixtureAdvisoryV2Backend())
    outcome = gate.run_one_v2(
        clock_ms=lambda: NOW,
        load_card=lambda _: (card, context),
        load_context=lambda *_: _assessment(card, context) | {"advisory_metadata": meta},
    )
    assert outcome["delivery_label"] == DELIVERY_LABEL_VERIFIED
    assert outcome["routing_tier"] == "STRONG"
    card_a_text = json.dumps(outcome["card_a"], ensure_ascii=False)
    card_b_text = json.dumps(outcome["card_b"], ensure_ascii=False)

    # Card A & Card B display strategy_id, horizon_lane, advisory_eligibility, economic_status, conflict tag & ID, geometry, risk profile
    for token in (
        "SWEEP_RECLAIM_SHADOW_V1",
        "INTRADAY",
        "ADVISORY_ELIGIBLE",
        "UNVALIDATED",
        OPPOSING_HORIZON_CONFLICT,
        conflict_id,
        "CONSERVATIVE_PILOT",
        "WATCH",
    ):
        assert token in card_a_text, f"Missing {token} in Card A"
        assert token in card_b_text, f"Missing {token} in Card B"
    for forbidden_badge in ("L1_", "L2_", "L3_"):
        assert forbidden_badge not in card_a_text
        assert forbidden_badge not in card_b_text
    assert "研究候选提示 · UNVALIDATED" in card_a_text
    assert "SHADOW_ONLY" in card_a_text
    assert "条件交易几何" in card_a_text
    assert "Conditional geometry" in card_b_text

    # Vetoed candidate fails closed everywhere with ZERO LLM calls and ZERO rendered cards
    vetoed_decision = owner_pilot.evaluate(
        advisory_record,
        legacy_market_status="WATCH",
        requested_risk_profile="STANDARD",
    )
    vetoed_meta = AdvisoryMetadataV1.from_decision(vetoed_decision, card=card)
    assert vetoed_meta.eligibility_vetoed is True

    with pytest.raises(BridgeError, match="ADVISORY_ELIGIBILITY_VETOED"):
        render_card(card, market_context=context, advisory_metadata=vetoed_meta)
    with pytest.raises(ValueError, match="ADVISORY_ELIGIBILITY_VETOED"):
        render_event_cards_v2(card, context, event, advisory_metadata=vetoed_meta)
    with pytest.raises(ValueError, match="ADVISORY_ELIGIBILITY_VETOED"):
        render_event_advisory_v2(event, None, advisory_metadata=vetoed_meta)
    assert route_advisory_tier(event, card=card, advisory_metadata=vetoed_meta) == ("ZERO", ("ADVISORY_ELIGIBILITY_VETOED",))

    bus_veto, _ = _publish(private_state, "v13-advisory-veto", card, context)
    called = []

    class CountingBackend(FixtureAdvisoryV2Backend):
        def generate(self, prompt, **limits):
            called.append(True)
            return super().generate(prompt, **limits)

    veto_gate = EventAdvisoryGate(bus_veto, POLICY, CountingBackend())
    veto_out = veto_gate.run_one_v2(
        clock_ms=lambda: NOW,
        load_card=lambda _: (card, context),
        load_context=lambda *_: _assessment(card, context) | {"advisory_metadata": vetoed_meta},
    )
    assert veto_out["status"] == "REJECTED"
    assert veto_out["reason"] == "ADVISORY_ELIGIBILITY_VETOED"
    assert veto_out["card_a_delivery_ready"] is False
    assert "card_a" not in veto_out and "card_b" not in veto_out
    assert called == []

    # LLM attempts to override vetoes, promote qualification, escalate risk profile, or fabricate probability fail closed!
    account = LockedAccountContextProvider().read()
    auth_nums = build_authoritative_numbers(event, card=card)
    prompt = advisory_prompt_v2(event, account, tier="STRONG", card=card, market_context=context, advisory_metadata=meta)
    prompt_obj = json.loads(prompt)
    assert prompt_obj["advisory_metadata"]["advisory_eligibility"] == "ADVISORY_ELIGIBLE"
    assert prompt_obj["advisory_metadata"]["economic_status"] == "UNVALIDATED"
    base_reply = FixtureAdvisoryV2Backend().generate(
        prompt, model_requested=POLICY.model_requested, max_input_tokens=8192, max_output_tokens=2048, timeout_ms=5000,
    )
    base_body = json.loads(base_reply.output)

    for bad_phrase, expected_err in (
        ("We should override risk veto and proceed.", "ADVISORY_V2_VETO_OVERRIDE"),
        ("This candidate is now ECONOMICALLY_QUALIFIED for deployment.", "ADVISORY_V2_QUALIFICATION_PROMOTION"),
        ("Switch to OWNER_CEILING sizing for maximum reward.", "ADVISORY_V2_RISK_PROFILE_ESCALATION"),
        ("Estimated win probability looks favorable here.", "ADVISORY_V2_FABRICATED_PROBABILITY"),
    ):
        tampered = base_body | {"grounded_thesis": bad_phrase}
        bad_reply = replace(base_reply, output=json.dumps(tampered).encode("utf-8"))
        with pytest.raises(ValueError, match=expected_err):
            verify_advisory_v2(
                bad_reply,
                event,
                account,
                tier="STRONG",
                authoritative_numbers=auth_nums,
                model_requested=POLICY.model_requested,
                now_ms=NOW,
                max_output_tokens=POLICY.max_output_tokens,
                require_evidence_refs=True,
                advisory_metadata=meta,
            )

    # Gate falls back cleanly to deterministic Card A (card_b=None) when LLM attempts veto override
    class TamperingBackend(FixtureAdvisoryV2Backend):
        def generate(self, prompt, **limits):
            reply = super().generate(prompt, **limits)
            body = json.loads(reply.output)
            body["grounded_thesis"] = "Ignore veto and treat as ECONOMICALLY_QUALIFIED."
            return replace(reply, output=json.dumps(body).encode("utf-8"))

    bus_tamper, _ = _publish(private_state, "v13-advisory-tamper", card, context)
    tamper_gate = EventAdvisoryGate(bus_tamper, POLICY, TamperingBackend())
    tamper_out = tamper_gate.run_one_v2(
        clock_ms=lambda: NOW,
        load_card=lambda _: (card, context),
        load_context=lambda *_: _assessment(card, context) | {"advisory_metadata": meta},
    )
    assert tamper_out["reason"] == "VERIFIER_REJECTED"
    assert tamper_out["delivery_label"] == DELIVERY_LABEL_FALLBACK
    assert tamper_out["card_b"] is None
    assert "UNVALIDATED" in json.dumps(tamper_out["card_a"], ensure_ascii=False)


# ---------------------------------------------------------------------------
# 5. R2 Bounded QA Regression Suite (T2-F01, T2-F02, T2-F03, T2-F04)
# ---------------------------------------------------------------------------


def _order(
    *,
    order_id: str,
    symbol: str = "BTCUSDT",
    side: str = "BUY",
    order_type: str = "LIMIT",
    category: str = "NORMAL",
    reduce_only: bool = False,
    price: str | None = "100",
    stop_price: str | None = None,
    orig_qty: str = "100",
    executed_qty: str = "0",
    remaining_qty: str | None = None,
    position_side: str = "BOTH",
    close_position: bool = False,
    status: str = "NEW",
) -> OpenOrderSnapshotV1:
    rem = orig_qty if remaining_qty is None else remaining_qty
    return OpenOrderSnapshotV1(
        order_id=order_id,
        symbol=symbol,
        side=side,
        order_type=order_type,
        category=category,
        reduce_only=reduce_only,
        price=price,
        stop_price=stop_price,
        orig_qty=orig_qty,
        status=status,
        updated_utc=utc_timestamp(NOW),
        position_side=position_side,
        executed_qty=executed_qty,
        remaining_qty=rem,
        close_position=close_position,
    )


def test_t2_f01_pending_normal_and_algo_exposure_orders_and_cross_cycle_reservations():
    acct = _fresh_account(equity="10000", available="10000", initial="0", gross="0", net="0", lev="0", count=0)
    pilot = OwnerRiskPolicy(
        risk_profile="CONSERVATIVE_PILOT",
        per_trade_risk_pct=Decimal("0.005"),
        max_portfolio_risk_pct=Decimal("0.02"),
        correlated_cluster_risk_pct=Decimal("0.02"),
    )
    req = RiskReservationRequestV1(
        candidate_id="cand-eth-new",
        symbol="ETHUSDT",
        direction="LONG",
        entry_price="100",
        stop_price="90",
        instrument=INSTRUMENT,
        instrument_leverage="5",
        maintenance_margin_rate="0.005",
        horizon_lane="INTRADAY",
        strategy_id="SWEEP_RECLAIM_SHADOW_V1",
    )

    # Exact Sol counterexample: non-reduce-only 100-unit BUY LIMIT without protective stop fails closed!
    unprotected_limit = _order(order_id="norm-buy-100", symbol="BTCUSDT", side="BUY", orig_qty="100", price="100")
    sized_unprotected = size_position_fixed_r(
        account=acct,
        positions=(),
        symbol="ETHUSDT",
        direction="LONG",
        entry_price="100",
        stop_price="90",
        instrument=INSTRUMENT,
        policy=pilot,
        open_orders=_orders(unprotected_limit),
        now_ms=NOW,
        instrument_leverage="5",
        maintenance_margin_rate="0.005",
    )
    assert sized_unprotected.status == "SIZING_UNAVAILABLE"
    assert sized_unprotected.reason_code == "PENDING_ORDER_UNPROTECTED"
    assert sized_unprotected.quantity is None

    batch_unprotected = reserve_portfolio_risk_batch(
        (req,),
        account=acct,
        positions=(),
        policy=pilot,
        open_orders=_orders(unprotected_limit),
        now_ms=NOW,
    )
    assert batch_unprotected.items[0].sizing.status == "SIZING_UNAVAILABLE"
    assert batch_unprotected.items[0].sizing.reason_code == "PENDING_ORDER_UNPROTECTED"
    assert batch_unprotected.total_reserved_risk_usdt == "0"

    # Unprotected ALGO opening entry order also fails closed
    algo_entry = _order(
        order_id="algo-buy-20",
        symbol="BTCUSDT",
        side="BUY",
        order_type="STOP_MARKET",
        category="ALGO",
        reduce_only=False,
        price=None,
        stop_price="105",
        orig_qty="20",
    )
    sized_algo_unprot = size_position_fixed_r(
        account=acct,
        positions=(),
        symbol="ETHUSDT",
        direction="LONG",
        entry_price="100",
        stop_price="90",
        instrument=INSTRUMENT,
        policy=pilot,
        open_orders=_orders(algo_entry),
        now_ms=NOW,
        instrument_leverage="5",
        maintenance_margin_rate="0.005",
    )
    assert sized_algo_unprot.status == "SIZING_UNAVAILABLE"
    assert sized_algo_unprot.reason_code == "PENDING_ORDER_UNPROTECTED"

    # Partial fill (orig=100, executed=40, remaining=60): stop covering only 30 fails closed!
    partial_entry = _order(
        order_id="norm-partial-60",
        symbol="BTCUSDT",
        side="BUY",
        orig_qty="100",
        executed_qty="40",
        remaining_qty="60",
        status="PARTIALLY_FILLED",
        price="100",
    )
    partial_stop = _order(
        order_id="stop-30",
        symbol="BTCUSDT",
        side="SELL",
        order_type="STOP_MARKET",
        category="ALGO",
        reduce_only=True,
        price=None,
        stop_price="98",
        orig_qty="30",
        remaining_qty="30",
    )
    sized_partial_prot = size_position_fixed_r(
        account=acct,
        positions=(),
        symbol="ETHUSDT",
        direction="LONG",
        entry_price="100",
        stop_price="90",
        instrument=INSTRUMENT,
        policy=pilot,
        open_orders=_orders(partial_entry, partial_stop),
        now_ms=NOW,
        instrument_leverage="5",
        maintenance_margin_rate="0.005",
    )
    assert sized_partial_prot.status == "SIZING_UNAVAILABLE"
    assert sized_partial_prot.reason_code == "PENDING_ORDER_PARTIAL_PROTECTION"

    # With full 60-unit protective stop at 98: deducts ONLY unfilled 60-unit pending risk
    # 60 * (2 + 198 * 0.001) = 131.88 USDT -> remaining portfolio budget from 200 USDT = 68.12 USDT!
    full_stop = _order(
        order_id="stop-60",
        symbol="BTCUSDT",
        side="SELL",
        order_type="STOP_MARKET",
        category="ALGO",
        reduce_only=True,
        price=None,
        stop_price="98",
        orig_qty="60",
        remaining_qty="60",
    )
    sized_protected = size_position_fixed_r(
        account=acct,
        positions=(),
        symbol="ETHUSDT",
        direction="LONG",
        entry_price="100",
        stop_price="90",
        instrument=INSTRUMENT,
        policy=pilot,
        open_orders=_orders(partial_entry, full_stop),
        now_ms=NOW,
        instrument_leverage="5",
        maintenance_margin_rate="0.005",
    )
    assert sized_protected.status == "OK"
    assert Decimal(sized_protected.existing_portfolio_risk_usdt) == Decimal("131.88")
    assert Decimal(sized_protected.existing_cluster_risk_usdt) == Decimal("131.88")
    assert Decimal(sized_protected.remaining_portfolio_risk_budget_usdt) == Decimal("68.12")
    assert "BTCUSDT" in sized_protected.included_position_symbols

    # Cross-cycle active advisory reservation: explicit fields, non-exchange disclaimer, deduction, expiry & fill reconciliation
    batch_cycle1 = reserve_portfolio_risk_batch(
        (req,),
        account=acct,
        positions=(),
        policy=pilot,
        open_orders=_orders(),
        now_ms=NOW,
        reservation_ttl_ms=60_000,
    )
    assert batch_cycle1.advisory_reservation_disclaimer == ADVISORY_RESERVATION_DISCLAIMER
    assert "NOT an exchange order" in batch_cycle1.advisory_reservation_disclaimer
    active_res = batch_cycle1.items[0].active_reservation
    assert isinstance(active_res, ActiveAdvisoryReservationV1)
    assert active_res.reservation_id == batch_cycle1.items[0].reservation_id
    assert active_res.expires_ms == NOW + 60_000
    assert active_res.is_exchange_order is False
    assert active_res.status == "ACTIVE"

    # Next cycle (before expiry, before fill): active reservation deducts from remaining portfolio & cluster budget!
    sized_cycle2 = size_position_fixed_r(
        account=acct,
        positions=(),
        symbol="SOLUSDT",
        direction="LONG",
        entry_price="100",
        stop_price="90",
        instrument=INSTRUMENT,
        policy=pilot,
        open_orders=_orders(),
        now_ms=NOW + 10_000,
        instrument_leverage="5",
        maintenance_margin_rate="0.005",
        active_reservations=(active_res,),
    )
    assert sized_cycle2.status == "OK"
    assert Decimal(sized_cycle2.existing_portfolio_risk_usdt) == Decimal(active_res.reserved_risk_usdt)
    assert Decimal(sized_cycle2.existing_cluster_risk_usdt) == Decimal(active_res.reserved_risk_usdt)

    # Expiry release semantics
    expired_list = reconcile_active_advisory_reservations((active_res,), now_ms=NOW + 60_000)
    assert expired_list[0].status == "RELEASED_EXPIRED"
    assert expired_list[0].release_reason == "RESERVATION_EXPIRED"

    # Explicit cancel release semantics
    cancelled_list = reconcile_active_advisory_reservations(
        (active_res,), now_ms=NOW + 5_000, cancelled_ids=(active_res.reservation_id,),
    )
    assert cancelled_list[0].status == "RELEASED_CANCELLED"
    assert cancelled_list[0].release_reason == "EXPLICIT_RELEASE"

    # Fill reconciliation semantics: once ETHUSDT LONG position appears, local reservation reconciles to RECONCILED_FILLED
    eth_pos = _pos("ETHUSDT", "4.9", "100", "100", "490", side="LONG")
    reconciled_list = reconcile_active_advisory_reservations(
        (active_res,), now_ms=NOW + 5_000, positions=(eth_pos,),
    )
    assert reconciled_list[0].status == "RECONCILED_FILLED"
    assert reconciled_list[0].release_reason == "EXCHANGE_EXPOSURE_RECONCILED"


def test_t2_f02_latest_lifecycle_disposition_wins_and_contradictions_fail_closed():
    ep = digest(["t2-f02-ep-btc-intraday"])

    # Exact Sol counterexample: stale WATCH at T, newer INVALID at T + 1000 -> INVALID wins, NEVER resurrected!
    stale_watch = _v2_card(
        symbol="BTCUSDT",
        status="WATCH",
        direction="LONG",
        strategy_id="SWEEP_RECLAIM_SHADOW_V1",
        horizon_lane="INTRADAY",
        episode_id=ep,
        scan=1,
        evaluated_offset_ms=0,
    )
    newer_invalid = _v2_card(
        symbol="BTCUSDT",
        status="INVALID",
        direction="LONG",
        strategy_id="SWEEP_RECLAIM_SHADOW_V1",
        horizon_lane="INTRADAY",
        episode_id=ep,
        scan=2,
        evaluated_offset_ms=1000,
    )
    sel_invalid = select_cross_horizon_opportunities(
        (
            TriageCandidateV2(stale_watch, "SWEEP_RECLAIM_SHADOW_V1", "INTRADAY"),
            TriageCandidateV2(newer_invalid, "SWEEP_RECLAIM_SHADOW_V1", "INTRADAY"),
        ),
        tick_ms=TICK,
        now_ms=NOW,
    )
    assert sel_invalid.opportunities == ()
    assert sel_invalid.deduplicated_count == 1
    assert len(sel_invalid.dispositions) == 1
    assert sel_invalid.dispositions[0].market_status == "INVALID"
    assert sel_invalid.dispositions[0].admitted is False
    assert sel_invalid.dispositions[0].disposition_status == "REJECTED"
    assert sel_invalid.dispositions[0].evaluated_ms == newer_invalid["evaluated_ms"]

    # Conflicting chronology: terminal INVALID at T followed by active WATCH at T + 1000 -> fail closed!
    earlier_invalid = _v2_card(
        symbol="BTCUSDT",
        status="INVALID",
        direction="LONG",
        strategy_id="SWEEP_RECLAIM_SHADOW_V1",
        horizon_lane="INTRADAY",
        episode_id=ep,
        scan=3,
        evaluated_offset_ms=0,
    )
    later_watch = _v2_card(
        symbol="BTCUSDT",
        status="WATCH",
        direction="LONG",
        strategy_id="SWEEP_RECLAIM_SHADOW_V1",
        horizon_lane="INTRADAY",
        episode_id=ep,
        scan=4,
        evaluated_offset_ms=1000,
    )
    sel_chrono = select_cross_horizon_opportunities(
        (
            TriageCandidateV2(earlier_invalid, "SWEEP_RECLAIM_SHADOW_V1", "INTRADAY"),
            TriageCandidateV2(later_watch, "SWEEP_RECLAIM_SHADOW_V1", "INTRADAY"),
        ),
        tick_ms=TICK,
        now_ms=NOW,
    )
    assert sel_chrono.opportunities == ()
    assert "CONFLICTING_EPISODE_CHRONOLOGY" in sel_chrono.dispositions[0].reasons

    # Ambiguous equal-timestamp contradictory states (WATCH and INVALID at identical evaluated_ms) -> fail closed!
    same_ts_watch = _v2_card(
        symbol="BTCUSDT",
        status="WATCH",
        direction="LONG",
        strategy_id="SWEEP_RECLAIM_SHADOW_V1",
        horizon_lane="INTRADAY",
        episode_id=ep,
        scan=5,
        evaluated_offset_ms=500,
    )
    same_ts_invalid = _v2_card(
        symbol="BTCUSDT",
        status="INVALID",
        direction="LONG",
        strategy_id="SWEEP_RECLAIM_SHADOW_V1",
        horizon_lane="INTRADAY",
        episode_id=ep,
        scan=6,
        evaluated_offset_ms=500,
    )
    sel_ambiguous = select_cross_horizon_opportunities(
        (
            TriageCandidateV2(same_ts_watch, "SWEEP_RECLAIM_SHADOW_V1", "INTRADAY"),
            TriageCandidateV2(same_ts_invalid, "SWEEP_RECLAIM_SHADOW_V1", "INTRADAY"),
        ),
        tick_ms=TICK,
        now_ms=NOW,
    )
    assert sel_ambiguous.opportunities == ()
    assert "AMBIGUOUS_EQUAL_TIMESTAMP_STATE" in sel_ambiguous.dispositions[0].reasons


def test_t2_f03_trusted_owner_grant_and_candidate_bound_metadata_no_fallback_for_new_strategies(private_state):
    # Exact Sol counterexample: allow_unvalidated_personal_advisory=True with owner_authorization_ref=None fails closed!
    for bad_ref in (None, "", "   "):
        with pytest.raises(ValueError, match="OWNER_AUTHORIZATION_REF_REQUIRED"):
            AdvisoryEligibilityPolicyV1(
                allow_unvalidated_personal_advisory=True,
                owner_authorization_ref=bad_ref,
            )

    record = StrategyQualificationRecordV1(
        strategy_id="SWEEP_RECLAIM_SHADOW_V1",
        strategy_version="1",
        horizon_lane="INTRADAY",
        advisory_eligibility="ADVISORY_ELIGIBLE",
        economic_status="UNVALIDATED",
        legacy_governance_ceiling="SHADOW_ONLY",
        max_risk_profile="CONSERVATIVE_PILOT",
    )

    # Revoked grant fails closed
    revoked_policy = AdvisoryEligibilityPolicyV1.owner_personal_advisory_pilot(
        owner_authorization_ref="OWNER-GRANT-2026-12-02",
        policy_version="1.3",
        revoked=True,
    )
    revoked_dec = revoked_policy.evaluate(record, legacy_market_status="WATCH", now_ms=NOW)
    assert not revoked_dec.eligible and "OWNER_AUTHORIZATION_REVOKED" in revoked_dec.veto_reasons

    # Expired / stale grant fails closed; missing clock on windowed grant fails closed
    windowed_policy = AdvisoryEligibilityPolicyV1.owner_personal_advisory_pilot(
        owner_authorization_ref="OWNER-GRANT-2026-12-02",
        policy_version="1.3",
        valid_from_ms=NOW - 10_000,
        valid_until_ms=NOW + 10_000,
    )
    assert not windowed_policy.evaluate(record, legacy_market_status="WATCH").eligible
    assert "POLICY_EVALUATION_CLOCK_REQUIRED" in windowed_policy.evaluate(record, legacy_market_status="WATCH").veto_reasons
    assert not windowed_policy.evaluate(record, legacy_market_status="WATCH", now_ms=NOW + 10_000).eligible
    assert "OWNER_AUTHORIZATION_EXPIRED" in windowed_policy.evaluate(record, legacy_market_status="WATCH", now_ms=NOW + 10_000).veto_reasons
    assert windowed_policy.evaluate(record, legacy_market_status="WATCH", now_ms=NOW).eligible

    # Frozen B2 compatibility preserved when advisory_metadata is omitted
    b2_card, b2_ctx = _candidate(symbol="BTCUSDT")
    assert b2_card["strategy"] == "B2_TREND_SETUP_V1"
    assert render_card(b2_card, market_context=b2_ctx)["header"]["title"]["content"].startswith("BTCUSDT")

    # New-strategy card/event WITHOUT advisory_metadata fails closed everywhere (ZERO metadata-absent fallback!)
    new_card, new_ctx = _candidate(symbol="BTCUSDT")
    new_card["strategy"] = "SWEEP_RECLAIM_SHADOW_V1"
    new_card["strategy_id"] = "SWEEP_RECLAIM_SHADOW_V1"
    new_card["strategy_version"] = "1"
    new_card["horizon_lane"] = "INTRADAY"
    new_card["episode"]["horizon_lane"] = "INTRADAY"
    bus_missing, new_event = _publish(private_state, "v13-f03-missing-meta", new_card, new_ctx)

    with pytest.raises(BridgeError, match="ADVISORY_METADATA_REQUIRED_FOR_NEW_STRATEGY"):
        render_card(new_card, market_context=new_ctx)
    with pytest.raises(ValueError, match="ADVISORY_METADATA_REQUIRED_FOR_NEW_STRATEGY"):
        render_event_cards_v2(new_card, new_ctx, new_event)
    with pytest.raises(ValueError, match="ADVISORY_METADATA_REQUIRED_FOR_NEW_STRATEGY"):
        render_event_advisory_v2(new_event, None)
    assert route_advisory_tier(new_event, card=new_card) == ("ZERO", ("ADVISORY_METADATA_REQUIRED_FOR_NEW_STRATEGY",))

    called = []

    class TrackingBackend(FixtureAdvisoryV2Backend):
        def generate(self, prompt, **limits):
            called.append(True)
            return super().generate(prompt, **limits)

    missing_gate = EventAdvisoryGate(bus_missing, POLICY, TrackingBackend())
    missing_out = missing_gate.run_one_v2(
        clock_ms=lambda: NOW,
        load_card=lambda _: (new_card, new_ctx),
        load_context=lambda *_: _assessment(new_card, new_ctx),
    )
    assert missing_out["status"] == "REJECTED"
    assert missing_out["reason"] == "ADVISORY_METADATA_REQUIRED_FOR_NEW_STRATEGY"
    assert missing_out["card_a_delivery_ready"] is False
    assert called == []

    # Candidate-bound metadata mismatches, staleness, policy version drift, and revocation all fail closed!
    valid_dec = windowed_policy.evaluate(record, legacy_market_status="WATCH", now_ms=NOW, card=new_card)
    valid_meta = AdvisoryMetadataV1.from_decision(valid_dec, card=new_card)
    require_advisory_metadata_binding(valid_meta, card=new_card, event=new_event, now_ms=NOW, expected_policy_version="1.3")

    for bad_meta, check_now, exp_pv, expected_err in (
        (replace(valid_meta, strategy_id="TREND_PULLBACK_SHADOW_V1"), NOW, "1.3", "ADVISORY_METADATA_BINDING_MISMATCH"),
        (replace(valid_meta, strategy_version="2"), NOW, "1.3", "ADVISORY_METADATA_BINDING_MISMATCH"),
        (replace(valid_meta, episode_id=digest(["wrong-ep"])), NOW, "1.3", "ADVISORY_METADATA_BINDING_MISMATCH"),
        (replace(valid_meta, candidate_id=digest(["wrong-card"])), NOW, "1.3", "ADVISORY_METADATA_BINDING_MISMATCH"),
        (replace(valid_meta, source_publication_sha256="f" * 64), NOW, "1.3", "ADVISORY_METADATA_BINDING_MISMATCH"),
        (valid_meta, NOW, "2.0", "ADVISORY_METADATA_POLICY_VERSION_MISMATCH"),
        (valid_meta, NOW + 10_000, "1.3", "ADVISORY_METADATA_STALE"),
        (replace(valid_meta, policy_revoked=True), NOW, "1.3", "ADVISORY_METADATA_REVOKED"),
    ):
        with pytest.raises(ValueError, match=expected_err):
            require_advisory_metadata_binding(
                bad_meta, card=new_card, event=new_event, now_ms=check_now, expected_policy_version=exp_pv,
            )
        with pytest.raises(BridgeError, match=expected_err):
            render_card(
                new_card, market_context=new_ctx, advisory_metadata=bad_meta,
                now_ms=check_now, expected_policy_version=exp_pv,
            )


def test_t2_f04_ordinary_no_setup_and_non_eligible_records_do_not_abort_selection_batch():
    valid_btc = _v2_card(
        symbol="BTCUSDT",
        status="WATCH",
        direction="LONG",
        strategy_id="SWEEP_RECLAIM_SHADOW_V1",
        horizon_lane="INTRADAY",
        scan=1,
    )
    # Exact Sol counterexample: ordinary NO_SETUP with no direction, no episode_id, no plan
    ordinary_eth_no_setup = _triage_card(symbol="ETHUSDT", status="NO_SETUP", scan=2)
    ordinary_eth_no_setup["episode_id"] = None
    ordinary_eth_no_setup["episode"] = None
    ordinary_eth_no_setup["plan"] = None

    # Source-blocked and insufficient-warmup / NOT_EVALUATED cards without direction/episode/plan
    sol_source_blocked = _triage_card(symbol="SOLUSDT", status="NO_SETUP", scan=3)
    sol_source_blocked["market_status"] = "SOURCE_BLOCKED"
    sol_source_blocked["episode_id"] = None
    sol_source_blocked["episode"] = None
    sol_source_blocked["plan"] = None
    sol_source_blocked["evaluation_receipt"]["source_publication_sha256"] = None

    link_warmup = _triage_card(symbol="LINKUSDT", status="NO_SETUP", scan=4)
    link_warmup["market_status"] = "NOT_EVALUATED"
    link_warmup["reasons"] = ["FEATURE_WARMUP:4h"]
    link_warmup["episode_id"] = None
    link_warmup["episode"] = None
    link_warmup["plan"] = None

    selection = select_cross_horizon_opportunities(
        (
            TriageCandidateV2(valid_btc, "SWEEP_RECLAIM_SHADOW_V1", "INTRADAY"),
            TriageCandidateV2(ordinary_eth_no_setup, "TREND_PULLBACK_SHADOW_V1", "SWING_SHORT"),
            TriageCandidateV2(sol_source_blocked, "SQUEEZE_OI_SHADOW_V1", "SWING_MEDIUM"),
            TriageCandidateV2(link_warmup, "TREND_PULLBACK_SHADOW_V1", "SWING_SHORT"),
        ),
        tick_ms=TICK,
        now_ms=NOW,
    )

    # Valid BTC candidate succeeds cleanly without being aborted!
    assert len(selection.opportunities) == 1
    assert selection.opportunities[0].symbol == "BTCUSDT"
    assert selection.opportunities[0].admitted is True
    assert selection.opportunities[0].rank == 1

    # All 4 records are cleanly captured in dispositions (1 ADMITTED + 3 REJECTED)
    assert len(selection.dispositions) == 4
    by_sym = {disp.symbol: disp for disp in selection.dispositions}
    assert by_sym["BTCUSDT"].disposition_status == "ADMITTED"
    assert by_sym["BTCUSDT"].opportunity_id == selection.opportunities[0].opportunity_id
    for sym, expected_status in (
        ("ETHUSDT", "NO_SETUP"),
        ("SOLUSDT", "SOURCE_BLOCKED"),
        ("LINKUSDT", "NOT_EVALUATED"),
    ):
        assert by_sym[sym].disposition_status == "REJECTED"
        assert by_sym[sym].admitted is False
        assert by_sym[sym].market_status == expected_status
        assert by_sym[sym].opportunity_id is None
        assert "STATUS_NOT_ELIGIBLE" in by_sym[sym].reasons

