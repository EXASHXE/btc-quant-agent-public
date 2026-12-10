"""Self-contained deterministic V6.11 7-Card Golden Snapshot Capturer (R3 Core)."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal

from quant_agent_bridge.feishu_environment import bind_actions, overview_binding
from quant_agent_bridge.guardian_incidents import (
    GuardianIncidentRecord,
    IncidentTransition,
    incident_fingerprint,
    render_guardian_incident_card,
    sanitized_account_scope_digest,
)
from quant_agent_bridge.hermes_adapter import HOME_CHAT
from quant_agent_bridge.market_summary_view import (
    SUMMARY_CADENCE_MS,
    build_market_summary_view,
    extract_causal_4h_change_from_bars,
)
from quant_agent_bridge.mtf_regime_view import build_mtf_regime_view, render_mtf_regime_card
from quant_agent_bridge.opportunity_center import (
    DecisionJournalItem,
    OpportunityEntry,
    render_center,
    render_decision_journal,
)
from quant_agent_bridge.risk_center import (
    build_risk_center_view,
    render_incident_detail,
    render_risk_center,
)
from quant_agent_bridge.v6_cards import (
    render_guardian_alert_card,
    render_inspection,
    render_opportunity,
    render_overview,
    render_skip_confirmation,
)
from quant_agent_bridge.v6_opportunity_view import build_unified_opportunity_view
from quant_core.account_context import (
    RISK_SCHEMA,
    SINGLE_ASSET,
    AccountRiskSnapshotV1,
    OpenOrderSnapshotV1,
    OpenOrdersSnapshotV1,
    PositionSnapshotV1,
)
from quant_core.collection_primitives import GENUINE, ORIGIN_GENUINE
from quant_core.model import CARD, DEFAULT_POLICY, digest
from quant_core.monitoring_contracts import utc_timestamp
from quant_core.portfolio_risk import OwnerRiskPolicy
from quant_core.position_guardian import (
    DELIVERY_LABEL_NO_LLM,
    GuardianAlertV1,
    PositionGuardian,
)
from quant_core.rolling_cache import WriteBar
from quant_transport.routes import DAILY_USE_SYMBOLS

OVERVIEW_MS = int(datetime(2026, 12, 6, 0, 0, tzinfo=UTC).timestamp() * 1000)
PLAN_MS = OVERVIEW_MS + 2 * 3_600_000
SIGNING_KEY = b"r3-golden-signing-key-32-bytes!!"
SENDER = "ou_r3_golden_owner"
PUB_SHA = "a" * 64

MARKET = (
    ("BTCUSDT", "43092.80", "-0.00003", "114641.72", "0.10"),
    ("ETHUSDT", "1328.95", "0.000028", "2583105.22", "0.01"),
    ("SOLUSDT", "56.592", "-0.000011", "10330564.07", "0.01"),
    ("HYPEUSDT", "58.832", "0.00005", "5123747.46", "0.001"),
    ("LINKUSDT", "7.265", "0.00010", "7140124.93", "0.001"),
)


def _make_card(
    symbol: str,
    tick_ms: int,
    *,
    status: str = "NO_SETUP",
    regime_state: str = "UP",
    price: str = "100.50",
    reasons: list[str] | None = None,
) -> dict:
    cid = digest(["golden-card", symbol, tick_ms, status, PUB_SHA, price])
    ep = digest(["golden-ep", symbol, tick_ms]) if status in ("WATCH", "EXECUTABLE", "INVALID") else None
    return {
        "schema": CARD,
        "card_id": cid,
        "symbol": symbol,
        "strategy": "B2_TREND_SETUP_V1",
        "episode_id": ep,
        "evaluated_ms": tick_ms,
        "market_status": status,
        "strategy_evaluated": status != "SOURCE_BLOCKED",
        "evidence": GENUINE,
        "reasons": reasons if reasons is not None else ["NO_SETUP_CLEAN"],
        "current_regime_4h": {
            "state": regime_state,
            "direction": 1 if regime_state == "UP" else (-1 if regime_state == "DOWN" else 0),
        },
        "card_context": {
            "mark": {"values": {"markPrice": price, "lastFundingRate": "0.00005"}, "age_ms": 100},
            "quote": {"values": {"bidPrice": price, "askPrice": price}, "age_ms": 100},
            "oi": {"values": {"openInterest": "115032.68"}, "age_ms": 100},
        },
        "evaluation_receipt": {
            "source_lane": GENUINE,
            "source_origin": ORIGIN_GENUINE,
            "source_published_venue_ms": tick_ms,
            "bar_cutoff_venue_ms": tick_ms,
            "source_scan_id": 42,
            "source_publication_sha256": PUB_SHA,
            "source_lineage": "d" * 64,
        },
    }


def _with_obs(card: dict, price: str, funding: str, oi: str, spread: str) -> dict:
    card["card_context"].update(
        mark={"values": {"markPrice": price, "lastFundingRate": funding}, "age_ms": 100},
        quote={"values": {"bidPrice": str(Decimal(price) - Decimal(spread)), "askPrice": price}, "age_ms": 100},
        oi={"values": {"openInterest": oi}, "age_ms": 100},
    )
    return card


def _make_overview_cards() -> dict[str, dict]:
    cards: dict[str, dict] = {}
    for sym, price, funding, oi, spread in MARKET:
        state, reason = {
            "ETHUSDT": ("WATCH", "INDEPENDENT_15M_PENDING"),
            "SOLUSDT": ("EXECUTABLE", "SETUP_FOUND"),
            "HYPEUSDT": ("SOURCE_BLOCKED", "COLLECT_TIMEOUT"),
            "LINKUSDT": ("INVALID", "STRUCTURAL_INVALIDATION"),
        }.get(sym, ("NO_SETUP", "NO_FAMILY_MATCH"))
        card = _make_card(sym, OVERVIEW_MS, status=state, regime_state="UP" if sym == "BTCUSDT" else "UNCLEAR",
                          price=price, reasons=[reason])
        if state != "SOURCE_BLOCKED":
            _with_obs(card, price, funding, oi, spread)
        else:
            card["card_context"] = {}
        cards[sym] = card
    cards["BTCUSDT"]["features_view"] = {"background_1d": {"tone": "ABOVE_EMA"}}
    return cards


def _make_executable_card(direction: str = "LONG") -> dict:
    is_long = direction == "LONG"
    card = _make_card("BTCUSDT", PLAN_MS, status="EXECUTABLE", regime_state="UP" if is_long else "DOWN",
                      price="43503.00", reasons=[])
    card["episode"] = {
        "episode_id": card["episode_id"],
        "direction": direction,
        "family": "TREND_PULLBACK",
        "horizon_lane": "INTRADAY",
        "expires_at_ms": PLAN_MS + 45 * 60_000,
    }
    card["policy"] = DEFAULT_POLICY.data()
    card["plan"] = {
        "schema": "CLIENT05_ILLUSTRATIVE_COST_V1",
        "direction": direction,
        "entry_fill": "43500",
        "entry_low": "43425.1" if is_long else "43444.4",
        "entry_high": "43555.6" if is_long else "43574.9",
        "hard_stop": "42980" if is_long else "44020",
        "atr_4h": "1087.58",
        "spread_usdt": "0.10",
        "open_interest_base": "115032.68",
        "illustrative_cost_r": "0.07",
        "targets": [
            {"label": f"TP{i}", "price": p, "net_r": nr, "exit_fraction": ef}
            for i, (p, nr, ef) in enumerate(
                zip(
                    ("44150", "44462", "44852") if is_long else ("42850", "42538", "42148"),
                    ("1.18", "1.78", "2.53"),
                    ("0.50", "0.30", "0.20"),
                    strict=True,
                ),
                1,
            )
        ],
    }
    return _with_obs(card, "43503.00", "0.00005", "115032.68", "0.10")


def _make_watch_card() -> dict:
    card = _make_card("ETHUSDT", PLAN_MS, status="WATCH", regime_state="UP",
                      price="1328.95", reasons=["INDEPENDENT_15M_PENDING"])
    card["episode"] = {
        "episode_id": card["episode_id"],
        "direction": "LONG",
        "family": "TREND_PULLBACK",
        "horizon_lane": "INTRADAY",
        "expires_at_ms": PLAN_MS + 45 * 60_000,
    }
    card["policy"] = DEFAULT_POLICY.data()
    card["plan"] = {
        "schema": "CLIENT05_ILLUSTRATIVE_COST_V1",
        "direction": "LONG",
        "entry_fill": "1325.00",
        "entry_low": "1318.00",
        "entry_high": "1332.00",
        "hard_stop": "1295.00",
        "atr_4h": "42.50",
        "spread_usdt": "0.01",
        "open_interest_base": "2583105.22",
        "illustrative_cost_r": "0.05",
        "targets": [],
    }
    return _with_obs(card, "1328.95", "0.000028", "2583105.22", "0.01")


def capture_all() -> dict:
    cards = _make_overview_cards()
    bar_4h = WriteBar(
        symbol="BTCUSDT",
        frame="4h",
        open_ms=OVERVIEW_MS - SUMMARY_CADENCE_MS,
        close_ms=OVERVIEW_MS,
        available_ms=OVERVIEW_MS,
        open=Decimal("43000"),
        high=Decimal("43150"),
        low=Decimal("42950"),
        close=Decimal("43092.80"),
        volume=Decimal("1000"),
        quote_volume=Decimal("43000000"),
        trade_count=500,
        taker_buy_volume=Decimal("500"),
        taker_buy_quote_volume=Decimal("21500000"),
        basis="DURABLE_PUBLICATION",
        receipt_ms=OVERVIEW_MS,
        source_sha="1" * 64,
        row_sha="2" * 64,
    )
    btc_change = extract_causal_4h_change_from_bars(
        (bar_4h,),
        bar_cutoff_ms=OVERVIEW_MS,
        as_of_ms=OVERVIEW_MS,
        source_publication_sha256=PUB_SHA,
    )
    overview_view = build_market_summary_view(
        configured_symbols=DAILY_USE_SYMBOLS,
        tick_ms=OVERVIEW_MS,
        now_ms=OVERVIEW_MS,
        cards=list(cards.values()),
        allow_synthetic=False,
        causal_4h_change_by_symbol={"BTCUSDT": btc_change},
    )
    overview_action = bind_actions(
        "overview",
        overview_binding(overview_view),
        chat_id=HOME_CHAT,
        sender_open_id=SENDER,
        signing_key=SIGNING_KEY,
        symbol="BTCUSDT",
    )
    review_tuple = (
        "BTC 4H结构偏强，保持观察。",
        "若跌破42980则结构失效。",
        OVERVIEW_MS,
        "完整AI研判：BTC处于日线EMA上方，4H动能温和扩张，关注回踩支撑确认。",
    )
    # 1. Market Overview
    card_overview = render_overview(
        overview_view,
        action=overview_action,
        selected="BTCUSDT",
        ai_state="COMPLETE",
        review=review_tuple,
        center=True,
        risk=True,
    )

    # 2. Symbol Inspection + MTF Regime
    btc_card = cards["BTCUSDT"]
    btc_view = build_unified_opportunity_view(btc_card, now_ms=OVERVIEW_MS)
    inspect_action = bind_actions(
        "inspection",
        btc_card["card_id"],
        chat_id=HOME_CHAT,
        sender_open_id=SENDER,
        signing_key=SIGNING_KEY,
        symbol="BTCUSDT",
    )
    card_inspection = render_inspection(
        btc_view,
        btc_card,
        action=inspect_action,
        summary_row=overview_view.rows[0],
        ai_state="COMPLETE",
        review=review_tuple,
    )
    mtf_view = build_mtf_regime_view(btc_card, now_ms=OVERVIEW_MS)
    mtf_action = bind_actions(
        "mtf",
        btc_card["card_id"],
        chat_id=HOME_CHAT,
        sender_open_id=SENDER,
        signing_key=SIGNING_KEY,
        symbol="BTCUSDT",
    )
    card_mtf_regime = render_mtf_regime_card(mtf_view, action=mtf_action, simulation=False)

    # 3. Opportunity Card (LONG EXECUTABLE & WATCH) + Skip Confirmation
    exec_card = _make_executable_card("LONG")
    exec_view = build_unified_opportunity_view(exec_card, now_ms=PLAN_MS)
    exec_action = bind_actions(
        "opportunity",
        exec_card["card_id"],
        chat_id=HOME_CHAT,
        sender_open_id=SENDER,
        signing_key=SIGNING_KEY,
        symbol="BTCUSDT",
    )
    card_opportunity_long = render_opportunity(
        exec_view,
        exec_card,
        action=exec_action,
        ai_state="PENDING",
    )

    watch_card = _make_watch_card()
    watch_view = build_unified_opportunity_view(watch_card, now_ms=PLAN_MS)
    watch_action = bind_actions(
        "opportunity",
        watch_card["card_id"],
        chat_id=HOME_CHAT,
        sender_open_id=SENDER,
        signing_key=SIGNING_KEY,
        symbol="ETHUSDT",
    )
    card_opportunity_watch = render_opportunity(
        watch_view,
        watch_card,
        action=watch_action,
        ai_state="UNKNOWN",
    )
    card_skip_confirmation = render_skip_confirmation(exec_action, simulation=False)

    # 4. Opportunity Center / Watchlist
    center_entries = (
        OpportunityEntry(
            exec_card["episode_id"],
            exec_card,
            "OBSERVING",
            None,
            PLAN_MS,
            "UNTRACKED",
        ),
        OpportunityEntry(
            watch_card["episode_id"],
            watch_card,
            "OBSERVING",
            "WATCHING",
            PLAN_MS,
            "WATCHING",
        ),
    )
    center_action = bind_actions(
        "center",
        "c" * 64,
        chat_id=HOME_CHAT,
        sender_open_id=SENDER,
        signing_key=SIGNING_KEY,
    )
    card_opportunity_center = render_center(
        center_entries,
        symbols=DAILY_USE_SYMBOLS,
        action=center_action,
        simulation=False,
        v6_nav=True,
    )

    # 5. Manual Decision Journal
    journal_items = (
        DecisionJournalItem(
            timestamp_ms=PLAN_MS,
            episode_id=exec_card["episode_id"],
            symbol="BTCUSDT",
            action="MARK_WATCHING",
            source="FEISHU_CALLBACK",
            provenance_label="飞书按钮",
            note="等待15m确认",
            ref_id="ref_0001",
        ),
        DecisionJournalItem(
            timestamp_ms=PLAN_MS + 60_000,
            episode_id=watch_card["episode_id"],
            symbol="ETHUSDT",
            action="SKIP",
            source="FEISHU_CALLBACK",
            provenance_label="飞书按钮",
            note="波动偏大",
            ref_id="ref_0002",
        ),
    )
    journal_action = bind_actions(
        "journal",
        "j" * 64,
        chat_id=HOME_CHAT,
        sender_open_id=SENDER,
        signing_key=SIGNING_KEY,
    )
    card_decision_journal = render_decision_journal(
        journal_items,
        symbols=DAILY_USE_SYMBOLS,
        action=journal_action,
        simulation=False,
    )

    # 6. Risk Center + Incident Detail
    account = AccountRiskSnapshotV1(
        schema=RISK_SCHEMA,
        captured_utc=utc_timestamp(PLAN_MS),
        freshness="FRESH",
        margin_mode=SINGLE_ASSET,
        total_equity_usdt="10000",
        available_margin_usdt="8000",
        initial_margin_usdt="1000",
        gross_exposure_usdt="5000",
        net_exposure_usdt="5000",
        effective_leverage="0.5",
        open_position_count=1,
    )
    pos = PositionSnapshotV1(
        symbol="BTCUSDT",
        side="BOTH",
        position_qty="0.1",
        entry_price="43500",
        mark_price="43503",
        notional_usdt="4350.3",
        unrealized_pnl_usdt="0.3",
        margin_mode=SINGLE_ASSET,
        liquidation_price="36000",
    )
    stop_order = OpenOrderSnapshotV1(
        order_id="ord_golden_1",
        symbol="BTCUSDT",
        side="SELL",
        order_type="STOP_MARKET",
        category="NORMAL",
        reduce_only=True,
        price=None,
        stop_price="42980",
        orig_qty="0.1",
        status="NEW",
        updated_utc=utc_timestamp(PLAN_MS),
        position_side="BOTH",
        executed_qty="0",
        remaining_qty="0.1",
        close_position=False,
    )
    open_orders = OpenOrdersSnapshotV1(
        captured_utc=utc_timestamp(PLAN_MS),
        orders=(stop_order,),
        normal_orders_status="OK",
        algo_orders_status="OK",
    )
    guardian_alert = GuardianAlertV1(
        alert_id="ga_golden_0001",
        symbol="BTCUSDT",
        is_off_universe=False,
        alert_type="MISSING_EXCHANGE_STOP",
        severity="CRITICAL",
        protection_status="UNPROTECTED",
        delivery_label=DELIVERY_LABEL_NO_LLM,
        bypass_llm=True,
        mark_price="43503",
        liquidation_price="36000",
        exchange_observed_stops=(),
        exchange_observed_order_categories=(),
        manual_plan_stop="42980",
        reason_codes=("NO_EXCHANGE_REDUCE_ONLY_STOP",),
        message="BTCUSDT 缺少交易所保护性止损挂单，请立即核查。",
        advisory_only_disclaimer="仅供参考，无自动执行能力。",
        generated_utc=utc_timestamp(PLAN_MS),
    )
    guardian_report = PositionGuardian().evaluate(
        now_ms=PLAN_MS,
        account=account,
        positions=(pos,),
        open_orders=open_orders,
    )
    scope_digest = sanitized_account_scope_digest("golden-account-scope")
    fp = incident_fingerprint(
        account_scope_digest=scope_digest,
        symbol="BTCUSDT",
        position_side="BOTH",
        direction="LONG",
        alert_type="MISSING_EXCHANGE_STOP",
        source_position_key="BTCUSDT:BOTH:LONG",
    )
    incident = GuardianIncidentRecord(
        incident_id="inc_golden_0001",
        fingerprint=fp,
        episode_seq=1,
        account_scope_digest=scope_digest,
        symbol="BTCUSDT",
        position_side="BOTH",
        direction="LONG",
        alert_type="MISSING_EXCHANGE_STOP",
        source_position_key="BTCUSDT:BOTH:LONG",
        is_off_universe=False,
        first_seen_ms=PLAN_MS - 120_000,
        last_seen_ms=PLAN_MS,
        occurrence_count=2,
        current_severity="CRITICAL",
        max_severity="CRITICAL",
        state="ACTIVE",
        last_notified_ms=PLAN_MS - 120_000,
        next_reminder_ms=PLAN_MS + 900_000,
        reminder_count=0,
        recovered_ms=None,
        reopened_ms=None,
        evidence_freshness="FRESH",
        last_protection_status="UNPROTECTED",
        last_distance_to_stop_pct=None,
        last_distance_to_liquidation_pct="17.25",
        last_alert_id="ga_golden_0001",
        reopened_from_incident_id=None,
    )
    risk_view = build_risk_center_view(
        now_ms=PLAN_MS,
        account=account,
        positions=(pos,),
        open_orders=open_orders,
        guardian_report=guardian_report,
        incidents=(incident,),
        owner_policy=OwnerRiskPolicy(),
        universe_symbols=DAILY_USE_SYMBOLS,
    )
    risk_action = bind_actions(
        "risk",
        "r" * 64,
        chat_id=HOME_CHAT,
        sender_open_id=SENDER,
        signing_key=SIGNING_KEY,
    )
    card_risk_center = render_risk_center(risk_view, action=risk_action, simulation=False)
    incident_action = bind_actions(
        "incident",
        incident.incident_id,
        chat_id=HOME_CHAT,
        sender_open_id=SENDER,
        signing_key=SIGNING_KEY,
        symbol="BTCUSDT",
    )
    card_incident_detail = render_incident_detail(
        incident,
        notifications=(
            {"time_ms": PLAN_MS - 120_000, "trigger_reason": "INITIAL_CRITICAL", "state": "ACTIVE"},
        ),
        action=incident_action,
        simulation=False,
    )

    # 7. Guardian Alert Card (native=True) + Guardian Incident Card
    card_guardian_alert = render_guardian_alert_card(
        guardian_alert,
        include_private_levels=True,
        native=True,
    )
    transition = IncidentTransition(
        incident=incident,
        action="OPENED",
        should_notify=True,
        notify_reason="INITIAL_CRITICAL",
        alert=guardian_alert,
    )
    card_guardian_incident = render_guardian_incident_card(
        transition,
        include_private_levels=True,
        native=True,
    )

    return {
        "schema": "QUANT_R3_V611_7CARD_GOLDEN_V1",
        "cards": {
            "01_market_overview": card_overview,
            "02a_symbol_inspection": card_inspection,
            "02b_mtf_regime": card_mtf_regime,
            "03a_opportunity_long_executable": card_opportunity_long,
            "03b_opportunity_watch": card_opportunity_watch,
            "03c_skip_confirmation": card_skip_confirmation,
            "04_opportunity_center": card_opportunity_center,
            "05_decision_journal": card_decision_journal,
            "06a_risk_center": card_risk_center,
            "06b_incident_detail": card_incident_detail,
            "07a_guardian_alert_native": card_guardian_alert,
            "07b_guardian_incident_native": card_guardian_incident,
        },
    }


def canonical_snapshot(payload):
    return (json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


def test_v611_golden_snapshots(monkeypatch):
    from quant_agent_bridge import v6_ui
    from quant_agent_bridge.feishu_payload import native_payload_within_limits

    for name in (v6_ui.ICON_REGISTRY_ENV, *v6_ui._IMAGE_ENV.values()):
        monkeypatch.delenv(name, raising=False)
    payload = capture_all()
    assert len(payload["cards"]) == 12
    assert all(native_payload_within_limits(card) for card in payload["cards"].values())
    assert hashlib.sha256(canonical_snapshot(payload)).hexdigest() == (
        "b289f2af8ed258d0580a2add8e06389dd85b1f7417401b92bf104ce7924daa6e"
    )
