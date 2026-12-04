"""Offline tests for C3 four-hour ALL-SYMBOL unified V4 Premium market summary."""

from __future__ import annotations

from decimal import Decimal
import hashlib
import json

import pytest

from quant_agent_bridge.facade import AgentFacade, BridgeError
from quant_agent_bridge.feishu_card import render_market_summary_card
from quant_agent_bridge.feishu_sender import FeishuSender
from quant_agent_bridge.hermes_adapter import HOME_CHAT
from quant_agent_bridge.market_summary_view import (
    SUMMARY_CADENCE_MS,
    build_market_summary_view,
    extract_causal_4h_change_from_bars,
)
from quant_agent_bridge.outbox import SummaryDeliveryKey, SummaryDeliveryOutbox
from quant_agent_bridge.proactive_analysis import SUMMARY_MS, delivery_selection, plan_scan
from quant_core.collector import GENUINE, ORIGIN_GENUINE
from quant_core.model import CARD, digest
from quant_core.rolling_cache import WriteBar
from quant_transport.routes import DAILY_USE_SYMBOLS, SYMBOLS, scan_request_limit

DAY_4H = 1_735_689_600_000  # Exact 4H boundary (00:00 UTC / 08:00 UTC+8)
PUB_SHA = "a" * 64
PUB_SHA_2 = "b" * 64
CFG_SHA = "c" * 64


def _card(
    symbol: str,
    tick_ms: int,
    *,
    status: str = "NO_SETUP",
    evaluated: bool = True,
    pub_sha: str = PUB_SHA,
    scan_id: int = 42,
    price: str = "100.50",
    reasons: list[str] | None = None,
    regime_state: str = "UP",
    evidence: str = GENUINE,
    origin: str = ORIGIN_GENUINE,
    as_of_offset: int = 15_000,
    cutoff_offset: int = 10_000,
    episode_id: str | None = None,
) -> dict:
    cid = digest(["summary-card", symbol, tick_ms, status, pub_sha, price])
    ep = episode_id if episode_id is not None else (digest(["ep", symbol, tick_ms]) if status in ("WATCH", "EXECUTABLE", "INVALID") else None)
    return {
        "schema": CARD,
        "card_id": cid,
        "symbol": symbol,
        "strategy": "B2_TREND_SETUP_V1",
        "episode_id": ep,
        "evaluated_ms": tick_ms + as_of_offset,
        "market_status": status,
        "strategy_evaluated": evaluated,
        "evidence": evidence,
        "reasons": reasons if reasons is not None else (["NO_SETUP_CLEAN"] if status == "NO_SETUP" else ["WAITING_TRIGGER"]),
        "current_regime_4h": {"state": regime_state, "direction": 1 if regime_state == "UP" else (-1 if regime_state == "DOWN" else 0)},
        "card_context": {
            "mark": {"values": {"markPrice": price, "lastFundingRate": "0.0001"}, "age_ms": 100},
            "quote": {"values": {"bidPrice": price, "askPrice": price}, "age_ms": 100},
        },
        "evaluation_receipt": {
            "source_lane": evidence,
            "source_origin": origin,
            "source_published_venue_ms": tick_ms + as_of_offset,
            "bar_cutoff_venue_ms": tick_ms + cutoff_offset,
            "source_scan_id": scan_id,
            "source_publication_sha256": pub_sha,
            "source_lineage": "d" * 64,
        },
    }


def _bar_4h(symbol: str, close_ms: int, open_p: str, close_p: str, *, avail_ms: int | None = None) -> WriteBar:
    return WriteBar(
        symbol=symbol,
        frame="4h",
        open_ms=close_ms - SUMMARY_CADENCE_MS,
        close_ms=close_ms,
        available_ms=close_ms if avail_ms is None else avail_ms,
        open=Decimal(open_p),
        high=max(Decimal(open_p), Decimal(close_p)),
        low=min(Decimal(open_p), Decimal(close_p)),
        close=Decimal(close_p),
        volume=Decimal("10"),
        quote_volume=Decimal("1000"),
        trade_count=10,
        taker_buy_volume=Decimal("5"),
        taker_buy_quote_volume=Decimal("500"),
        basis="DURABLE_PUBLICATION",
        receipt_ms=close_ms,
        source_sha="1" * 64,
        row_sha="2" * 64,
    )


@pytest.mark.parametrize("universe", [SYMBOLS, DAILY_USE_SYMBOLS])
def test_c3_3sym_and_5sym_all_no_setup_b2_only_vs_multi_horizon(universe):
    """3/5 symbol regression: every configured symbol appears once; B2-only vs multi-horizon coverage explicit."""
    cards = [_card(sym, DAY_4H, status="NO_SETUP", price=str(100 + i)) for i, sym in enumerate(universe)]
    changes = {
        sym: extract_causal_4h_change_from_bars(
            (_bar_4h(sym, DAY_4H, "100", "102"),),
            bar_cutoff_ms=DAY_4H + 10_000,
            as_of_ms=DAY_4H + 15_000,
            source_publication_sha256=PUB_SHA,
        )
        for sym in universe
    }

    # Without horizon_assessment -> explicitly B2_ONLY (coverage incomplete)
    view_b2 = build_market_summary_view(
        configured_symbols=universe,
        tick_ms=DAY_4H,
        now_ms=DAY_4H + 20_000,
        cards=cards,
        causal_4h_change_by_symbol=changes,
        horizon_assessment=None,
        config_sha256=CFG_SHA,
    )
    assert view_b2.configured_symbols == universe
    assert [r.symbol for r in view_b2.rows] == list(universe)
    assert view_b2.coverage_status == "COMPLETE"
    assert view_b2.no_setup_count == len(universe)
    assert view_b2.horizon_counts.coverage_status == "B2_ONLY"
    assert view_b2.horizon_counts.intraday_candidates is None
    assert view_b2.deliverable_publication_ready is True
    assert view_b2.ai_summary_enabled is False
    assert all(r.change_4h_pct == "+2.00%" for r in view_b2.rows)

    rendered = render_market_summary_card(view_b2)
    assert rendered["schema"] == "2.0"
    assert rendered["config"]["update_multi"] is True
    assert rendered["header"]["title"]["content"] == "QUANT · 市场全景"
    assert f"{len(universe)}/{len(universe)}" in rendered["header"]["subtitle"]["content"]
    panels = [el for el in rendered["body"]["elements"] if el.get("tag") == "collapsible_panel"]
    assert len(panels) == 2 and all(p["expanded"] is False for p in panels)
    blob = json.dumps(rendered, ensure_ascii=False)
    for sym in universe:
        assert sym in blob
    assert "仅基础 B2" in blob
    assert "4–12h" in blob and "24–48h" in blob and "72–120h" in blob
    assert "AI汇总 OFF" in blob
    # Repetitive units dropped from main view; TRADE=DISABLED & raw metadata live in collapsed details
    main_elements = [el for el in rendered["body"]["elements"] if el.get("tag") != "collapsible_panel"]
    main_blob = json.dumps(main_elements, ensure_ascii=False)
    assert "个标的" not in main_blob
    assert "单位：条候选" not in main_blob
    assert "TRADE=DISABLED" not in main_blob
    assert "TRADE=DISABLED" in json.dumps(panels, ensure_ascii=False)

    # With complete multi-horizon assessment -> MULTI_HORIZON_COMPLETE
    hz = {
        "coverage_status": "MULTI_HORIZON_COMPLETE",
        "evaluated_symbols": list(universe),
        "source_publication_sha256": PUB_SHA,
        "lane_counts": {"INTRADAY": 1, "SWING_SHORT": 2, "SWING_MEDIUM": 0},
        "by_symbol": {sym: {"candidates": []} for sym in universe},
    }
    view_mh = build_market_summary_view(
        configured_symbols=universe,
        tick_ms=DAY_4H,
        now_ms=DAY_4H + 20_000,
        cards=cards,
        horizon_assessment=hz,
        config_sha256=CFG_SHA,
    )
    assert view_mh.horizon_counts.coverage_status == "MULTI_HORIZON_COMPLETE"
    assert (
        view_mh.horizon_counts.intraday_candidates,
        view_mh.horizon_counts.swing_short_candidates,
        view_mh.horizon_counts.swing_medium_candidates,
    ) == (1, 2, 0)


def test_c3_mixed_status_partial_missing_invalid_data_and_zero_valid_facts():
    """Mixed dispositions, partial missing, invalid/stale data, and zero valid facts (never deliverable)."""
    cards = [
        _card("BTCUSDT", DAY_4H, status="EXECUTABLE", price="65000.5", regime_state="UP"),
        _card("ETHUSDT", DAY_4H, status="WATCH", price="3200.25", reasons=["REFERENCE_DEPTH_INSUFFICIENT"], regime_state="RANGE"),
        _card("SOLUSDT", DAY_4H, status="INVALID", price="180.10", reasons=["STRUCTURAL_INVALIDATION"], regime_state="DOWN"),
        _card("HYPEUSDT", DAY_4H, status="NOT_EVALUATED", evaluated=False, price="24.50", regime_state="TRANSITION"),
        # LINKUSDT absent + reported error -> SOURCE_BLOCKED
    ]
    view = build_market_summary_view(
        configured_symbols=DAILY_USE_SYMBOLS,
        tick_ms=DAY_4H,
        now_ms=DAY_4H + 20_000,
        cards=cards,
        symbol_errors={"LINKUSDT": "COLLECT_TIMEOUT"},
        config_sha256=CFG_SHA,
    )
    assert [r.symbol for r in view.rows] == list(DAILY_USE_SYMBOLS)
    by_sym = {r.symbol: r for r in view.rows}
    assert by_sym["BTCUSDT"].disposition == "EXECUTABLE"
    assert by_sym["ETHUSDT"].disposition == "WATCH"
    assert by_sym["ETHUSDT"].dominant_blocker == "REFERENCE_DEPTH_INSUFFICIENT"
    assert by_sym["SOLUSDT"].disposition == "INVALID"
    assert by_sym["HYPEUSDT"].disposition == "NOT_EVALUATED"
    assert by_sym["LINKUSDT"].disposition == "SOURCE_BLOCKED"
    assert by_sym["LINKUSDT"].valid_fact is False
    assert by_sym["LINKUSDT"].latest_price is None  # Never carries forward stale price
    assert view.coverage_status == "PARTIAL"
    assert view.valid_fact_count == 4
    assert view.deliverable_publication_ready is True

    # Stale card (older than tick_ms / MAX_AGE_MS) -> INVALID_DATA, NOT NO_SETUP
    stale_card = _card("BTCUSDT", DAY_4H - 600_000, status="NO_SETUP")
    zero_view = build_market_summary_view(
        configured_symbols=SYMBOLS,
        tick_ms=DAY_4H,
        now_ms=DAY_4H + 20_000,
        cards=[stale_card],
        config_sha256=CFG_SHA,
    )
    assert zero_view.coverage_status == "ZERO_VALID_FACTS"
    assert zero_view.valid_fact_count == 0
    assert zero_view.deliverable_publication_ready is False
    assert zero_view.rows[0].disposition == "INVALID_DATA"
    assert zero_view.rows[1].disposition == "MISSING_DATA"
    assert zero_view.rows[2].disposition == "MISSING_DATA"
    assert all(r.latest_price is None for r in zero_view.rows)
    # Rendering works for audit inspection, but zero valid facts is explicitly non-deliverable.
    rendered_zero = render_market_summary_card(zero_view)
    assert "零有效事实" in json.dumps(rendered_zero, ensure_ascii=False)


def test_c3_mixed_publication_ai_default_off_and_stale_4h_change_rejected():
    """Mixed scan/publication fails closed; AI summary OFF by default; stale 4H bar returns None."""
    c1 = _card("BTCUSDT", DAY_4H, pub_sha=PUB_SHA, scan_id=1)
    c2 = _card("ETHUSDT", DAY_4H, pub_sha=PUB_SHA_2, scan_id=2)
    with pytest.raises(BridgeError, match="SUMMARY_MIXED_PUBLICATION"):
        build_market_summary_view(
            configured_symbols=SYMBOLS, tick_ms=DAY_4H, now_ms=DAY_4H + 20_000, cards=[c1, c2],
        )
    with pytest.raises(BridgeError, match="MARKET_SUMMARY_AI_DEFAULT_OFF"):
        build_market_summary_view(
            configured_symbols=SYMBOLS, tick_ms=DAY_4H, now_ms=DAY_4H + 20_000,
            cards=[c1], ai_summary_enabled=True,
        )
    # Bar from previous 4H window is NOT accepted as fresh 4H change for current tick
    stale_bar = _bar_4h("BTCUSDT", DAY_4H - SUMMARY_CADENCE_MS, "100", "110")
    assert extract_causal_4h_change_from_bars(
        (stale_bar,), bar_cutoff_ms=DAY_4H + 10_000, as_of_ms=DAY_4H + 15_000, source_publication_sha256=PUB_SHA,
    ) is None


def test_c3_six_aggregate_summaries_per_day_for_five_symbol_quiet_day_and_same_tick_transition(private_state):
    """Full 5-symbol quiet synthetic day (96 normal 15m ticks) produces 6 aggregate summaries (NOT 30); same-tick transition stays deliverable."""
    previous = []
    aggregate_summaries = 0
    per_symbol_cards_unified = 0
    per_symbol_cards_legacy = 0
    for idx in range(96):
        tick = DAY_4H + idx * 900_000
        is_4h = tick % SUMMARY_MS == 0
        cards = [_card(sym, tick, status="NO_SETUP") for sym in DAILY_USE_SYMBOLS]
        plan = plan_scan(
            private_state, previous=previous, cards=cards, tick_ms=tick,
            summary=is_4h, now_ms=tick + 18_000, symbols=DAILY_USE_SYMBOLS,
        )
        per_symbol_cards_unified += len(delivery_selection(plan, cards, aggregate_summary=True))
        per_symbol_cards_legacy += len(delivery_selection(plan, cards, aggregate_summary=False))
        if is_4h:
            view = build_market_summary_view(
                configured_symbols=DAILY_USE_SYMBOLS, tick_ms=tick, now_ms=tick + 18_000,
                cards=cards, config_sha256=CFG_SHA,
            )
            assert len(view.rows) == 5 and view.deliverable_publication_ready
            aggregate_summaries += 1
        previous = cards
    assert aggregate_summaries == 6
    assert per_symbol_cards_unified == 0
    assert per_symbol_cards_legacy == 30  # Legacy rollback preserved

    # Same 4H tick transition: BTCUSDT transitions to FIRST_EXECUTABLE while 4H summary coincides
    tick_overlap = DAY_4H + SUMMARY_MS
    exec_btc = _card("BTCUSDT", tick_overlap, status="EXECUTABLE", episode_id="ep-btc-exec")
    quiet_rest = [_card(sym, tick_overlap, status="NO_SETUP") for sym in DAILY_USE_SYMBOLS[1:]]
    overlap_cards = [exec_btc, *quiet_rest]
    overlap_plan = plan_scan(
        private_state, previous=previous, cards=overlap_cards, tick_ms=tick_overlap,
        summary=True, now_ms=tick_overlap + 18_000, symbols=DAILY_USE_SYMBOLS,
    )
    selected_unified = delivery_selection(overlap_plan, overlap_cards, aggregate_summary=True)
    # Independent candidate event remains selected while quiet symbols do NOT get per-symbol summary cards
    assert len(selected_unified) == 1
    assert selected_unified[0][0]["symbol"] == "BTCUSDT"
    assert [e["code"] for e in selected_unified[0][1]] == ["FIRST_EXECUTABLE"]
    # Budget parity: zero extra collection requests for 4H summary
    assert scan_request_limit(SYMBOLS) == 39
    assert scan_request_limit(DAILY_USE_SYMBOLS) == 63


def test_c3_summary_delivery_outbox_idempotency_conflict_lost_ack_and_revocation(private_state, monkeypatch):
    """At-most-one summary per (destination, 4H tick, config), replay idempotency, conflict, lost ACK stop, zero-valid refusal, revoked policy."""
    feishu_cfg = {
        "app_id": "cli_sum_c3", "app_secret": "secret_sum_c3_only",
        "receive_id": HOME_CHAT, "receive_id_type": "chat_id",
    }
    feishu_raw = json.dumps(feishu_cfg).encode()
    feishu_path = private_state / "feishu.json"
    feishu_path.write_bytes(feishu_raw)
    feishu_path.chmod(0o600)
    feishu_sha = hashlib.sha256(feishu_raw).hexdigest()

    cards = [_card(sym, DAY_4H, status="NO_SETUP") for sym in DAILY_USE_SYMBOLS]
    view = build_market_summary_view(
        configured_symbols=DAILY_USE_SYMBOLS, tick_ms=DAY_4H, now_ms=DAY_4H + 18_000,
        cards=cards, config_sha256=CFG_SHA,
    )
    sender = FeishuSender(AgentFacade(private_state))

    # Zero valid facts MUST be refused before any network/outbox call
    zero_view = build_market_summary_view(
        configured_symbols=DAILY_USE_SYMBOLS, tick_ms=DAY_4H, now_ms=DAY_4H + 18_000,
        cards=[], config_sha256=CFG_SHA,
    )
    with pytest.raises(BridgeError, match="SUMMARY_PUBLICATION_NOT_DELIVERABLE"):
        sender.send_market_summary(
            zero_view, config_identity_sha256=CFG_SHA, expected_receive_id=HOME_CHAT,
            expected_config_sha256=feishu_sha, authorized=lambda: True,
            clock_ms=lambda: DAY_4H + 20_000, deadline_ms=DAY_4H + 240_000,
        )

    # Revoked policy refuses delivery
    with pytest.raises(BridgeError, match="SUMMARY_DELIVERY_NOT_AUTHORIZED"):
        sender.send_market_summary(
            view, config_identity_sha256=CFG_SHA, expected_receive_id=HOME_CHAT,
            expected_config_sha256=feishu_sha, authorized=lambda: False,
            clock_ms=lambda: DAY_4H + 20_000, deadline_ms=DAY_4H + 240_000,
        )

    # First delivery succeeds; replay returns ALREADY_SENT with zero second POST
    posts = []

    def ok_post(host, port, ctx, path, body, *, token=None):
        if "tenant_access_token" in path:
            return 200, {"code": 0, "tenant_access_token": "tok_sum_c3_0001"}
        posts.append(body)
        return 200, {"code": 0, "data": {"message_id": "om_summary_001"}}

    monkeypatch.setattr("quant_agent_bridge.feishu_sender.post_json", ok_post)
    first = sender.send_market_summary(
        view, config_identity_sha256=CFG_SHA, expected_receive_id=HOME_CHAT,
        expected_config_sha256=feishu_sha, authorized=lambda: True,
        clock_ms=lambda: DAY_4H + 20_000, deadline_ms=DAY_4H + 240_000,
    )
    assert first["status"] == "SENT" and first["message_id"] == "om_summary_001"
    replay = sender.send_market_summary(
        view, config_identity_sha256=CFG_SHA, expected_receive_id=HOME_CHAT,
        expected_config_sha256=feishu_sha, authorized=lambda: True,
        clock_ms=lambda: DAY_4H + 25_000, deadline_ms=DAY_4H + 240_000,
    )
    assert replay["status"] == "ALREADY_SENT" and len(posts) == 1

    # Different publication on the same (destination, 4H tick, config) raises slot conflict
    cards_pub2 = [_card(sym, DAY_4H, status="NO_SETUP", pub_sha=PUB_SHA_2) for sym in DAILY_USE_SYMBOLS]
    view_pub2 = build_market_summary_view(
        configured_symbols=DAILY_USE_SYMBOLS, tick_ms=DAY_4H, now_ms=DAY_4H + 18_000,
        cards=cards_pub2, config_sha256=CFG_SHA,
    )
    with pytest.raises(BridgeError, match="SUMMARY_DELIVERY_SLOT_CONFLICT"):
        sender.send_market_summary(
            view_pub2, config_identity_sha256=CFG_SHA, expected_receive_id=HOME_CHAT,
            expected_config_sha256=feishu_sha, authorized=lambda: True,
            clock_ms=lambda: DAY_4H + 30_000, deadline_ms=DAY_4H + 240_000,
        )

    # Loss of ACK on next 4H tick records UNKNOWN_DELIVERY and stops uncontrolled resend
    next_tick = DAY_4H + SUMMARY_MS
    next_cards = [_card(sym, next_tick, status="NO_SETUP") for sym in DAILY_USE_SYMBOLS]
    next_view = build_market_summary_view(
        configured_symbols=DAILY_USE_SYMBOLS, tick_ms=next_tick, now_ms=next_tick + 18_000,
        cards=next_cards, config_sha256=CFG_SHA,
    )
    lost_posts = []

    def lost_ack_post(host, port, ctx, path, body, *, token=None):
        if "tenant_access_token" in path:
            return 200, {"code": 0, "tenant_access_token": "tok_sum_c3_0002"}
        lost_posts.append(body)
        return None, {}

    monkeypatch.setattr("quant_agent_bridge.feishu_sender.post_json", lost_ack_post)
    ambig = sender.send_market_summary(
        next_view, config_identity_sha256=CFG_SHA, expected_receive_id=HOME_CHAT,
        expected_config_sha256=feishu_sha, authorized=lambda: True,
        clock_ms=lambda: next_tick + 20_000, deadline_ms=next_tick + 240_000,
    )
    assert ambig["status"] == "UNKNOWN_DELIVERY" and ambig["confirmation_status"] == "AMBIGUOUS"
    # Second call stops without resending!
    ambig_retry = sender.send_market_summary(
        next_view, config_identity_sha256=CFG_SHA, expected_receive_id=HOME_CHAT,
        expected_config_sha256=feishu_sha, authorized=lambda: True,
        clock_ms=lambda: next_tick + 25_000, deadline_ms=next_tick + 240_000,
    )
    assert ambig_retry["status"] == "UNKNOWN_DELIVERY"
    assert len(lost_posts) == 1

    # Explicit audited reconciliation marks slot SENT
    ledger = SummaryDeliveryOutbox(private_state)
    rendered_next = render_market_summary_card(next_view)
    reconcile_key = SummaryDeliveryKey(
        receive_id=HOME_CHAT, tick_ms=next_tick, config_sha256=CFG_SHA,
        source_publication_sha256=next_view.source_publication_sha256,
        summary_id=next_view.summary_id, universe_digest=next_view.universe_digest,
        payload_digest=digest(rendered_next),
    )
    rec = ledger.acknowledge_reconciled(reconcile_key, "om_summary_reconciled_002")
    assert rec["status"] == "SENT" and ledger.delivery_state(reconcile_key) == "SENT"
