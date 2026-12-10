"""Pure offline unit tests for portfolio_risk, opportunity_triage, and position_guardian."""

from __future__ import annotations

import sqlite3
from dataclasses import FrozenInstanceError, replace
from decimal import Decimal

import pytest
from test_i1_monitoring import TICK, genuine_card, radar_response

from quant_core.account_context import (
    RISK_SCHEMA,
    SINGLE_ASSET,
    AccountRiskSnapshotV1,
    OpenOrderSnapshotV1,
    OpenOrdersSnapshotV1,
    PositionSnapshotV1,
)
from quant_core.model import digest
from quant_core.monitoring_contracts import utc_timestamp
from quant_core.opportunity_triage import (
    CANDIDATE_OPPORTUNITY_V2_SCHEMA,
    HORIZON_LANES,
    OPPORTUNITY_ASSESSMENT_V1_JSON_SCHEMA,
    OPPOSING_HORIZON_CONFLICT,
    OpportunityTriagePolicy,
    TriageCandidate,
    TriageCandidateV2,
    select_cross_horizon_opportunities,
    triage_opportunities,
    validate_candidate_opportunity_v2,
    validate_opportunity_assessment_v1,
)
from quant_core.portfolio_risk import (
    MAX_PER_TRADE_RISK_PCT,
    MAX_PORTFOLIO_RISK_PCT,
    PILOT_MAX_PER_TRADE_RISK_PCT,
    PILOT_MAX_PORTFOLIO_RISK_PCT,
    PILOT_MIN_PER_TRADE_RISK_PCT,
    PILOT_MIN_PORTFOLIO_RISK_PCT,
    RISK_PROFILES,
    InstrumentConstraints,
    OwnerRiskPolicy,
    RiskReservationRequestV1,
    reserve_portfolio_risk_batch,
    size_position_fixed_r,
)
from quant_core.position_guardian import (
    DELIVERY_LABEL_NO_LLM,
    CachedStructuralContext,
    GuardianQuote,
    ManualTradePlan,
    PositionGuardian,
    PositionGuardianPolicy,
)
from quant_core.prospective_scorecard import SIGNALS, TRADES, ProspectiveScorecard

NOW = TICK + 60_000
INSTRUMENT = InstrumentConstraints(
    step_size=Decimal("0.01"),
    tick_size=Decimal("0.1"),
    min_qty=Decimal("0.01"),
    min_notional=Decimal(10),
)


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
        plan["targets"] = [{"label": "TP1", "price": tp1, "net_r": "2.8"}] if tp1 is not None else []
        card["plan"] = plan
    return card


def _v2_card(
    *,
    symbol="BTCUSDT",
    status="WATCH",
    direction="LONG",
    strategy_id="SWEEP_RECLAIM_SHADOW_V1",
    horizon_lane="INTRADAY",
    episode_id=None,
    scan=1,
    entry="100",
    stop="95",
    tp1="115",
    evaluated_offset_ms=0,
):
    card = _triage_card(symbol=symbol, status=status, direction=direction, entry=entry, stop=stop, tp1=tp1, scan=scan)
    ep = episode_id or digest(["core-risk-ep", strategy_id, horizon_lane, symbol, direction])
    card["episode_id"] = ep
    card["episode"]["episode_id"] = ep
    card["episode"]["horizon_lane"] = horizon_lane
    card["strategy_id"] = strategy_id
    card["horizon_lane"] = horizon_lane
    if evaluated_offset_ms:
        card["evaluated_ms"] += evaluated_offset_ms
        card["card_id"] = digest(["core-risk-card", symbol, strategy_id, horizon_lane, ep, scan, evaluated_offset_ms])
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


def test_risk_profiles_defaults_bounds_and_fail_closed_validation():
    assert RISK_PROFILES == ("RESEARCH_SHADOW", "CONSERVATIVE_PILOT", "STANDARD", "OWNER_CEILING")
    shadow = OwnerRiskPolicy.from_profile("RESEARCH_SHADOW")
    assert shadow.per_trade_risk_pct == Decimal(0)
    assert shadow.max_portfolio_risk_pct == Decimal(0)

    pilot = OwnerRiskPolicy.from_profile("CONSERVATIVE_PILOT")
    assert pilot.per_trade_risk_pct == PILOT_MIN_PER_TRADE_RISK_PCT == Decimal("0.0025")
    assert pilot.max_portfolio_risk_pct == PILOT_MIN_PORTFOLIO_RISK_PCT == Decimal("0.01")

    pilot_upper = OwnerRiskPolicy(
        risk_profile="CONSERVATIVE_PILOT",
        per_trade_risk_pct=PILOT_MAX_PER_TRADE_RISK_PCT,
        max_portfolio_risk_pct=PILOT_MAX_PORTFOLIO_RISK_PCT,
        correlated_cluster_risk_pct=Decimal("0.015"),
    )
    assert pilot_upper.per_trade_risk_pct == Decimal("0.005")

    ceiling = OwnerRiskPolicy.from_profile("OWNER_CEILING")
    assert ceiling.per_trade_risk_pct == MAX_PER_TRADE_RISK_PCT == Decimal("0.04")
    assert ceiling.max_portfolio_risk_pct == MAX_PORTFOLIO_RISK_PCT == Decimal("0.10")

    for bad in (
        {"risk_profile": "UNKNOWN"},
        {"risk_profile": "RESEARCH_SHADOW", "per_trade_risk_pct": Decimal("0.0025")},
        {"risk_profile": "CONSERVATIVE_PILOT", "per_trade_risk_pct": Decimal("0.0024")},
        {"risk_profile": "CONSERVATIVE_PILOT", "per_trade_risk_pct": Decimal("0.0051")},
        {"risk_profile": "STANDARD", "per_trade_risk_pct": Decimal("0.0401")},
        {"risk_profile": "OWNER_CEILING", "max_portfolio_risk_pct": Decimal("0.101")},
        {"risk_profile": "CONSERVATIVE_PILOT", "fee_bps": None},
    ):
        with pytest.raises(ValueError):
            OwnerRiskPolicy(**bad)


def test_fixed_r_sizing_math_off_universe_r01_and_fail_closed():
    policy = OwnerRiskPolicy(
        per_trade_risk_pct=Decimal("0.02"),
        max_portfolio_risk_pct=Decimal("0.06"),
        correlated_cluster_risk_pct=Decimal("0.04"),
        fee_bps=Decimal(5),
        slippage_bps=Decimal(5),
        max_leverage_cap=Decimal(5),
    )
    clean_acct = _fresh_account(equity="10000", available="10000", initial="0")
    sized = size_position_fixed_r(
        account=clean_acct, positions=(), symbol="BTCUSDT", direction="LONG",
        entry_price="100", stop_price="90", instrument=INSTRUMENT, policy=policy,
        open_orders=_orders(), now_ms=NOW, instrument_leverage="3", maintenance_margin_rate="0.005",
    )
    assert sized.status == "OK" and sized.quantity == "19.62"
    assert Decimal(sized.actual_risk_usdt) <= Decimal(200)

    off_pos = _pos("PEPEUSDT", "10000", "0.50", "0.50", "5000", side="LONG")
    off_stop = OpenOrderSnapshotV1(
        "algo-901", "PEPEUSDT", "SELL", "STOP_MARKET", "ALGO", True, None, "0.45", "10000",
        "NEW", utc_timestamp(NOW), "LONG", "0", "10000", False,
    )
    acct_with_off = _fresh_account(equity="10000", available="8000", initial="1000", gross="5000", net="5000", lev="0.5", count=1)
    sized_r01 = size_position_fixed_r(
        account=acct_with_off, positions=(off_pos,), symbol="BTCUSDT", direction="LONG",
        entry_price="100", stop_price="90", instrument=INSTRUMENT,
        policy=OwnerRiskPolicy(per_trade_risk_pct=Decimal("0.02"), max_portfolio_risk_pct=Decimal("0.06"), correlated_cluster_risk_pct=Decimal("0.06")),
        open_orders=_orders(off_stop), now_ms=NOW, instrument_leverage="3", maintenance_margin_rate="0.005",
        cluster_map={"BTCUSDT": "MAJORS", "PEPEUSDT": "MEMES"},
    )
    assert sized_r01.status == "OK" and "PEPEUSDT" in sized_r01.included_position_symbols
    assert sized_r01.binding_constraint == "PORTFOLIO_RISK_BUDGET"

    shadow_res = size_position_fixed_r(
        account=clean_acct, positions=(), symbol="BTCUSDT", direction="LONG",
        entry_price="100", stop_price="90", instrument=INSTRUMENT,
        policy=OwnerRiskPolicy.from_profile("RESEARCH_SHADOW"),
        open_orders=_orders(), now_ms=NOW, instrument_leverage="5", maintenance_margin_rate="0.005",
    )
    assert shadow_res.status == "SIZING_UNAVAILABLE" and shadow_res.reason_code == "RESEARCH_SHADOW_ZERO_EXPOSURE"

    locked = AccountRiskSnapshotV1(RISK_SCHEMA, None, "UNAVAILABLE_LOCKED", SINGLE_ASSET, None, None, None, None, None, None, None)
    stale = replace(clean_acct, freshness="STALE")
    for overrides, reason in (
        ({"account": locked}, "ACCOUNT_UNAVAILABLE_LOCKED"),
        ({"account": stale}, "ACCOUNT_STALE"),
        ({"stop_price": None}, "MISSING_ENTRY_OR_STOP"),
        ({"stop_price": "105"}, "INVALID_STOP_SIDE"),
    ):
        base = {
            "account": clean_acct, "positions": (), "symbol": "BTCUSDT", "direction": "LONG",
            "entry_price": "100", "stop_price": "90", "instrument": INSTRUMENT, "policy": policy,
            "open_orders": _orders(), "now_ms": NOW, "instrument_leverage": "3", "maintenance_margin_rate": "0.005",
        }
        res = size_position_fixed_r(**(base | overrides))
        assert res.status == "SIZING_UNAVAILABLE" and res.reason_code == reason


def test_sequential_batch_risk_reservation_prevents_double_spend():
    acct = _fresh_account(equity="10000", available="10000", initial="0")
    pilot = OwnerRiskPolicy(
        risk_profile="CONSERVATIVE_PILOT",
        per_trade_risk_pct=Decimal("0.005"),
        max_portfolio_risk_pct=Decimal("0.012"),
        correlated_cluster_risk_pct=Decimal("0.012"),
    )
    reqs = tuple(
        RiskReservationRequestV1(
            candidate_id=f"cand-{idx}", symbol=sym, direction="LONG",
            entry_price="100", stop_price=stop, instrument=INSTRUMENT,
            instrument_leverage="5", maintenance_margin_rate="0.005",
            horizon_lane="INTRADAY", strategy_id="SWEEP_RECLAIM_SHADOW_V1",
        )
        for idx, (sym, stop) in enumerate([
            ("BTCUSDT", "90"),
            ("BTCUSDT", None),
            ("ETHUSDT", "90"),
            ("SOLUSDT", "90"),
            ("BNBUSDT", "90"),
        ])
    )
    batch = reserve_portfolio_risk_batch(reqs, account=acct, positions=(), policy=pilot, open_orders=_orders(), now_ms=NOW)
    assert batch.items[0].sizing.status == "OK"
    assert batch.items[1].sizing.status == "SIZING_UNAVAILABLE" and batch.items[1].reserved_risk_usdt == "0"
    assert batch.items[2].sizing.status == "OK"
    assert batch.items[3].sizing.binding_constraint == "PORTFOLIO_RISK_BUDGET"
    assert batch.items[4].sizing.status == "SIZING_UNAVAILABLE"
    assert Decimal(batch.total_reserved_risk_usdt) <= Decimal(120)


def test_opportunity_triage_admission_scorecard_and_cross_horizon_selection(private_state):
    scorecard = ProspectiveScorecard(private_state / "scorecard.sqlite")
    eth_card = _triage_card(symbol="ETHUSDT", status="EXECUTABLE", entry="100", stop="95", tp1="120", scan=1)
    eth_ctx = radar_response(eth_card, TICK, regime="1D_UP|4H_UP")
    btc_card = _triage_card(symbol="BTCUSDT", status="WATCH", entry="100", stop="95", tp1="112", scan=2)
    btc_ctx = radar_response(btc_card, TICK, regime="1D_UP|4H_RANGE")
    sol_card = _triage_card(symbol="SOLUSDT", status="WATCH", entry="100", stop=None, tp1="115", scan=3)
    ada_card = _triage_card(symbol="ADAUSDT", status="NO_SETUP", scan=4)

    assessments = triage_opportunities(
        [
            TriageCandidate(btc_card, btc_ctx, relative_strength=Decimal("0.2")),
            TriageCandidate(eth_card, eth_ctx, relative_strength=Decimal("0.8")),
            TriageCandidate(sol_card, radar_response(sol_card, TICK)),
            TriageCandidate(ada_card, None),
        ],
        tick_ms=TICK, now_ms=NOW, policy=OpportunityTriagePolicy(max_spread_bps=Decimal(50)),
        scorecard=scorecard,
    )
    by_sym = {row.symbol: row for row in assessments}
    for row in assessments:
        assert validate_opportunity_assessment_v1(row.to_json_object()) == row
        assert set(row.to_json_object()) == set(OPPORTUNITY_ASSESSMENT_V1_JSON_SCHEMA["required"])
    with pytest.raises(FrozenInstanceError):
        by_sym["ETHUSDT"].admitted = False  # type: ignore[misc]
    assert by_sym["ETHUSDT"].admitted is True and by_sym["ETHUSDT"].rank == 1
    assert by_sym["BTCUSDT"].admitted is True and by_sym["BTCUSDT"].market_status == "WATCH"
    assert by_sym["SOLUSDT"].admitted is False and "MISSING_OR_INVALID_INVALIDATION" in by_sym["SOLUSDT"].admission_reasons
    assert by_sym["ADAUSDT"].admitted is False

    with sqlite3.connect(scorecard.path) as db:
        captured = {row[0] for row in db.execute(f"SELECT symbol FROM {SIGNALS}").fetchall()}
        actual = db.execute(f"SELECT count(*) FROM {TRADES}").fetchone()[0]
    assert captured == {"ETHUSDT", "BTCUSDT", "SOLUSDT"} and actual == 0

    c_intra = _v2_card(symbol="BTCUSDT", status="EXECUTABLE", direction="LONG", horizon_lane="INTRADAY", scan=10)
    c_swing = _v2_card(
        symbol="BTCUSDT", status="WATCH", direction="SHORT", strategy_id="TREND_PULLBACK_SHADOW_V1",
        horizon_lane="SWING_SHORT", entry="100", stop="105", tp1="85", scan=11,
    )
    v2_sel = select_cross_horizon_opportunities(
        [
            TriageCandidateV2(card=c_intra, market_context=radar_response(c_intra, TICK), strategy_id="SWEEP_RECLAIM_SHADOW_V1", horizon_lane="INTRADAY"),
            TriageCandidateV2(card=c_swing, market_context=radar_response(c_swing, TICK), strategy_id="TREND_PULLBACK_SHADOW_V1", horizon_lane="SWING_SHORT"),
        ],
        tick_ms=TICK, now_ms=NOW,
    )
    assert len(v2_sel.opportunities) == 2
    for row in v2_sel.opportunities:
        assert row.schema == CANDIDATE_OPPORTUNITY_V2_SCHEMA
        assert row.horizon_lane in HORIZON_LANES
        assert validate_candidate_opportunity_v2(row.to_json_object()) == row
        assert OPPOSING_HORIZON_CONFLICT in row.conflict_tags


def test_position_guardian_full_portfolio_protection_and_truthfulness():
    guardian = PositionGuardian(
        policy=PositionGuardianPolicy(stop_proximity_pct=Decimal("0.02"), liquidation_proximity_pct=Decimal("0.06")),
        universe_symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
    )
    acct = _fresh_account(equity="10000", available="6000", initial="1000", gross="3500", net="3500", lev="0.35", count=3)
    btc_pos = _pos("BTCUSDT", "1", "100", "96.5", "96.5", side="LONG", liq="50")
    doge_pos = _pos("DOGEUSDT", "10000", "0.22", "0.205", "2050", side="LONG", liq="0.195")
    pepe_pos = _pos("PEPEUSDT", "1000", "1.30", "1.35", "1350", side="LONG", liq="0.80")

    btc_stop = OpenOrderSnapshotV1("norm-1", "BTCUSDT", "SELL", "STOP_MARKET", "NORMAL", True, None, "95", "1", "NEW", utc_timestamp(NOW), "LONG", "0", "1", False)
    doge_stop = OpenOrderSnapshotV1("algo-1", "DOGEUSDT", "SELL", "STOP_MARKET", "ALGO", True, None, "0.198", "10000", "WORKING", utc_timestamp(NOW), "LONG", "0", "10000", False)

    report = guardian.evaluate(
        now_ms=NOW, account=acct, positions=(btc_pos, doge_pos, pepe_pos),
        open_orders=OpenOrdersSnapshotV1(utc_timestamp(NOW), "OK", "OK", (btc_stop, doge_stop)),
        quotes={"BTCUSDT": GuardianQuote("BTCUSDT", "96.0", utc_timestamp(NOW - 5000))},
        manual_plans={"BTCUSDT": ManualTradePlan("BTCUSDT", "LONG", stop_price="98.0", invalidation_level="96.2")},
        cached_structural_context={"BTCUSDT": CachedStructuralContext("BTCUSDT", utc_timestamp(NOW - 60_000), regime_1d_4h="1D_UP|4H_DOWN")},
    )
    assert report.bypass_llm is True and report.delivery_label == DELIVERY_LABEL_NO_LLM
    by_sym = {row.symbol: row for row in report.evaluated_positions}
    assert by_sym["BTCUSDT"].protection_status == "EXCHANGE_PROTECTED"
    assert by_sym["DOGEUSDT"].is_off_universe is True and by_sym["DOGEUSDT"].protection_status == "EXCHANGE_PROTECTED"
    assert by_sym["PEPEUSDT"].is_off_universe is True and by_sym["PEPEUSDT"].protection_status == "UNPROTECTED"
    pairs = {(a.symbol, a.alert_type) for a in report.alerts}
    assert ("BTCUSDT", "STOP_LOSS_PROXIMITY") in pairs
    assert ("BTCUSDT", "PROTECTION_MISMATCH") in pairs
    assert ("BTCUSDT", "STRUCTURAL_INVALIDATION") in pairs
    assert ("DOGEUSDT", "LIQUIDATION_PROXIMITY") in pairs
    assert ("PEPEUSDT", "MISSING_PROTECTIVE_STOP") in pairs

    for incomplete in (
        OpenOrdersSnapshotV1(utc_timestamp(NOW), "OK", "UNSUPPORTED", (btc_stop,)),
        OpenOrdersSnapshotV1(utc_timestamp(NOW - 300_000), "OK", "OK", (btc_stop,)),
        None,
    ):
        rep = guardian.evaluate(now_ms=NOW, account=acct, positions=(pepe_pos,), open_orders=incomplete)
        assert rep.evaluated_positions[0].protection_status == "PROTECTION_UNKNOWN"
        assert "MISSING_PROTECTIVE_STOP" not in {a.alert_type for a in rep.alerts}
