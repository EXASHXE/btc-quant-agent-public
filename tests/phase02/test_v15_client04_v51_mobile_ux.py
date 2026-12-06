"""Offline regressions for V5.1 mobile-first Feishu card presentation (CLIENT-04).

Covers all six confirmed mobile UX defects while preserving exact internal
Decimals, Option B G1–G6 separation, delivery identity determinism, and zero
live network access.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
import json
import re

import pytest

from quant_agent_bridge.event_advisory import DELIVERY_LABEL_FALLBACK
from quant_agent_bridge.facade import BridgeError
from quant_agent_bridge.feishu_card import (
    render_market_summary_card,
    render_opportunity_candidate,
    render_unified_opportunity_card,
    with_unified_review_buttons,
)
from quant_agent_bridge.market_summary_view import build_market_summary_view
from quant_agent_bridge.proactive_analysis import delivery_selection, plan_scan
from quant_agent_bridge.unified_opportunity_view import (
    DELIVERY_LABEL_AI_DISABLED,
    DELIVERY_LABEL_AI_UNAVAILABLE,
    DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY,
    build_unified_opportunity_view,
    format_analytical_decimal,
)
from quant_core.model import digest
from quant_transport.routes import DAILY_USE_SYMBOLS

from test_i1_monitoring import TICK, radar_response
from test_v13_client01_unified_feishu import _verified_advisory
from test_v13_market_summary import DAY_4H, PUB_SHA, _card as _summary_card
from test_v14_client02_v4_polish import _genuine_watch_card
from test_v15_client03a_mobile_v5 import _layers, _walk

ATR_4H_LONG = "2472.712345678901234567890123456789"
ATR_1H_LONG = "1557.334567890123456789012345678901"
OI_DELTA_LONG = "-18.456789012345678901234567890123"
LONG_DECIMAL_RE = re.compile(r"\d+\.\d{7,}")


def _card(status: str = "NO_SETUP", **kwargs) -> dict:
    return _genuine_watch_card(
        "BTCUSDT",
        tick_ms=TICK,
        scan_id=42,
        pub_sha=PUB_SHA,
        status=status,
        price=kwargs.pop("price", "95420.50000000"),
        **kwargs,
    )


def _context_with_long_atr(
    card: dict,
    *,
    tick_ms: int = TICK,
    atr_4h: str = ATR_4H_LONG,
    atr_1h: str = ATR_1H_LONG,
) -> dict:
    ctx_resp = radar_response(card, tick_ms)
    ctx = ctx_resp["context"]
    end_ms = ctx["end_ms"]
    avail_ms = ctx["available_at_ms"]
    ctx_resp["context_extensions"] = {
        "atr_v1": {
            "schema": "QUANT_CAUSAL_ATR_EXT_V1",
            "symbol": ctx["symbol"],
            "namespace": ctx["namespace"],
            "basis": ctx["basis"],
            "as_of_ms": ctx["as_of_ms"],
            "end_ms": end_ms,
            "source_sha": ctx["source_sha"],
            "generation": ctx["generation"],
            "frames": {
                "4h": {
                    "frame": "4h",
                    "period": 14,
                    "unit": "QUOTE_PRICE_USDT",
                    "basis": "ESTIMATED_OHLCV_PROXY",
                    "status": "OK",
                    "reason": "",
                    "event_ms": end_ms,
                    "available_ms": avail_ms,
                    "bar_count": 20,
                    "value": atr_4h,
                },
                "1h": {
                    "frame": "1h",
                    "period": 14,
                    "unit": "QUOTE_PRICE_USDT",
                    "basis": "ESTIMATED_OHLCV_PROXY",
                    "status": "OK",
                    "reason": "",
                    "event_ms": end_ms,
                    "available_ms": avail_ms,
                    "bar_count": 20,
                    "value": atr_1h,
                },
            },
        }
    }
    return ctx_resp


def _assert_collapsible_schema_v2(card: dict) -> list[dict]:
    assert card["schema"] == "2.0"
    assert card["config"]["update_multi"] is True
    panels = [el for el in card["body"]["elements"] if el.get("tag") == "collapsible_panel"]
    assert len(panels) == 2
    seen_ids: set[str] = set()
    for index, panel in enumerate(panels, start=1):
        assert panel["tag"] == "collapsible_panel"
        assert panel["expanded"] is False
        assert type(panel["expanded"]) is bool
        eid = panel.get("element_id")
        assert isinstance(eid, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,19}", eid)
        assert eid not in seen_ids
        seen_ids.add(eid)
        assert panel.get("border", {}).get("color") == "grey"
        assert panel.get("padding")
        assert panel.get("vertical_spacing")
        header = panel["header"]
        assert header["title"]["tag"] == "plain_text"
        assert header["title"]["content"].startswith(f"L{index} · ")
        assert header["vertical_align"] == "center"
        assert header["padding"]
        icon = header["icon"]
        assert icon["tag"] == "standard_icon"
        assert icon["token"] == "down-small-ccm_outlined"
        assert icon["size"] == "16px 16px"
        assert header["icon_position"] == "right"
        assert header["icon_expanded_angle"] in (-180, -90, 90, 180)
        for nested in _walk(panel["elements"]):
            assert nested["tag"] not in ("collapsible_panel", "form")
    return panels


# ---------------------------------------------------------------------------
# Defect 1: ATR 30+ decimal leak & field-aware display precision
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "signed", "grouping", "expected"),
    [
        (ATR_4H_LONG, False, True, "2,472.71"),
        (ATR_4H_LONG, False, False, "2472.71"),
        (ATR_1H_LONG, False, True, "1,557.33"),
        (ATR_1H_LONG, False, False, "1557.33"),
        ("181.25", False, True, "181.25"),
        ("0.45234567890123456789", False, True, "0.4523"),
        ("0.05", False, True, "0.05"),
        ("0.00425123456789012345", False, True, "0.004251"),
        (OI_DELTA_LONG, True, True, "−18.46"),
        ("12.34567890123456789", True, True, "+12.35"),
        ("0.00000000001", True, True, "+<0.000001"),
        ("0", False, True, "0"),
        (None, False, True, "暂不可用"),
    ],
)
def test_v51_format_analytical_decimal_precision(raw, signed, grouping, expected):
    assert format_analytical_decimal(raw, signed=signed, grouping=grouping) == expected


@pytest.mark.parametrize("raw", ["9" * 79, "9" * 96, "-" + "9" * 95, "9" * 78 + ".995", "9" * 97])
def test_v51_format_analytical_decimal_rejects_oversized_display_values(raw):
    assert format_analytical_decimal(raw, unavailable="unavailable") == "unavailable"
    assert format_analytical_decimal("9" * 78, grouping=False) == "9" * 78 + ".00"
    assert format_analytical_decimal("1." + "2" * 94) == "1.22"


@pytest.mark.parametrize("explicit_spread", [True, False])
def test_v51_no_setup_projects_quote_spread_and_exchange_oi_without_certifying_them(explicit_spread):
    card = _summary_card("BTCUSDT", DAY_4H, status="NO_SETUP", price="95420.50")
    card["plan"] = None
    quote = {"spread": "0.07"} if explicit_spread else {"bidPrice": "95420.45", "askPrice": "95420.52"}
    card["card_context"]["quote"]["values"] = quote
    card["card_context"]["depth"] = {"values": {"bids": [], "asks": []}}
    card["card_context"]["oi"] = {"values": {"openInterest": "9123.1234", "delta_base": "8.25"}}

    opportunity = build_unified_opportunity_view(card)
    summary = build_market_summary_view(
        configured_symbols=DAILY_USE_SYMBOLS, tick_ms=DAY_4H, now_ms=DAY_4H + 20_000, cards=[card],
    )
    for projection in (opportunity.market_state, summary.rows[0]):
        assert projection.spread_usdt == "0.07"
        assert projection.liquidity_source == "QUOTE_OBSERVED_ONLY"
        assert projection.oi_base == "9123.1234"
        assert projection.oi_provenance == "EXCHANGE_REPORTED_POINT_IN_TIME"
        assert projection.oi_delta_base is None

    assert "流动性未证" in opportunity.market_state.orderbook_label
    for rendered in (render_unified_opportunity_card(opportunity), render_market_summary_card(summary)):
        _, l1, _ = _layers(rendered)
        assert "报价样本价差" in l1 and "0.07 USDT" in l1
        assert "交易所时点" in l1 and "9,123.12 BTC" in l1
        assert "8.25" not in l1


def test_v51_atr_30_decimal_leak_fixed_while_preserving_exact_internal_decimals():
    card = _card("NO_SETUP", reasons=["NO_FAMILY_MATCH"])
    ctx = _context_with_long_atr(card)
    original_card = deepcopy(card)

    view = build_unified_opportunity_view(card, market_context=ctx)
    assert view.market_state.atr_4h == ATR_4H_LONG
    assert view.market_state.atr_1h == ATR_1H_LONG
    assert card == original_card

    rendered = render_unified_opportunity_card(view)
    l0, l1, l2 = _layers(rendered)
    assert "2,472.71" in l0 and "1,557.33" in l0
    assert "2,472.71 USDT" in l1 and "1,557.33 USDT" in l1
    assert LONG_DECIMAL_RE.search(l0) is None
    assert LONG_DECIMAL_RE.search(l1) is None
    # Exact raw ATR retained in collapsed L2 audit for verification.
    assert ATR_4H_LONG in l2 and ATR_1H_LONG in l2


def test_v51_executable_keeps_tick_precision_while_formatting_derived_metrics():
    card = _card("EXECUTABLE", price="0.004250")
    card["episode"]["horizon_lane"] = "INTRADAY"
    card["plan"].update(
        direction="LONG",
        entry_low="0.004200",
        entry_high="0.004250",
        hard_stop="0.004100",
        invalidation_price="0.004050",
        atr_4h="0.000182345678901234567890123456",
        spread_usdt="0.000012345678901234567890",
        open_interest_base="12345.678901234567890123456789",
        first_obstacle_after_cost_r="1.8765432109876543210987654321",
        obstacles={"first": {"frame": "4h", "price": "0.004600"}},
        targets=[
            {"label": "TP1", "price": "0.004550", "net_r": "1.92345678901234567890123456", "exit_fraction": "0.5"},
            {"label": "TP2", "price": "0.004850", "net_r": "3.12345678901234567890123456", "exit_fraction": "0.5"},
        ],
    )
    view = build_unified_opportunity_view(card)
    rendered = render_unified_opportunity_card(view)
    l0, l1, l2 = _layers(rendered)

    # Exact tick prices preserved verbatim on executable card.
    for tick_price in ("0.004200", "0.004250", "0.004100", "0.004050", "0.004550", "0.004850"):
        assert tick_price in (l0 + l1)
    # No 30-decimal leaks in L0/L1.
    assert LONG_DECIMAL_RE.search(l0) is None
    assert LONG_DECIMAL_RE.search(l1) is None
    assert "12,345.68 BTC" in l1
    assert "净 1.92R" in l1 and "净 3.12R" in l1
    # Exact Decimal strings preserved on view and in collapsed L2 audit.
    assert view.targets[0].net_r == "1.92345678901234567890123456"
    assert "1.92345678901234567890123456" in l2


def test_v51_market_summary_l1_formats_atr_and_oi_delta_cleanly():
    cards = [_summary_card(sym, DAY_4H, status="NO_SETUP", price="95420.50") for sym in DAILY_USE_SYMBOLS]
    btc_ctx = _context_with_long_atr(cards[0], tick_ms=DAY_4H)
    btc_ctx["context"]["features"]["oi"]["values"]["lag5"]["delta_base"] = OI_DELTA_LONG
    view = build_market_summary_view(
        configured_symbols=DAILY_USE_SYMBOLS,
        tick_ms=DAY_4H,
        now_ms=DAY_4H + 20_000,
        cards=cards,
        contexts_by_symbol={"BTCUSDT": btc_ctx},
    )
    assert view.rows[0].atr_4h == ATR_4H_LONG
    assert view.rows[0].atr_1h == ATR_1H_LONG

    rendered = render_market_summary_card(view)
    l0, l1, l2 = _layers(rendered)
    panels = _assert_collapsible_schema_v2(rendered)
    assert any(el.get("tag") == "column_set" for el in panels[0]["elements"])
    assert "4H ATR 2,472.71 · 1H 1,557.33 USDT" in l1
    assert "OI变化 −18.46 BTC" in l1
    assert "价差 未提供 USDT" not in l1
    assert LONG_DECIMAL_RE.search(l0) is None
    assert LONG_DECIMAL_RE.search(l1) is None
    assert ATR_4H_LONG in l2 and ATR_1H_LONG in l2


# ---------------------------------------------------------------------------
# Defect 2 & 3: Structured L1 column_set, clean L2 audit, compact missing data
# ---------------------------------------------------------------------------


def test_v51_l1_uses_native_column_set_and_hides_irrelevant_unavailable_fields():
    card = _card("NO_SETUP", reasons=["NO_FAMILY_MATCH"])
    ctx = _context_with_long_atr(card)
    ctx["context"]["context_status"] = "PARTIAL"
    oi_blk = ctx["context"]["features"]["oi"]
    oi_blk["status"] = "DATA_UNAVAILABLE"
    oi_blk["reason"] = "MISSING"
    oi_blk["available_ms"] = None
    for lag in ("lag5", "lag15"):
        oi_blk["values"][lag].update(status="MISSING", delta_base=None, age_ms=None, available_ms=None)
    fund_blk = ctx["context"]["features"]["funding"]
    fund_blk["status"] = "DATA_UNAVAILABLE"
    fund_blk["reason"] = "NO_SETTLED_FUNDING"
    fund_blk["available_ms"] = None
    fund_blk["values"] = None
    card["card_context"]["mark"]["values"].pop("lastFundingRate", None)

    view = build_unified_opportunity_view(card, market_context=ctx)
    rendered = render_unified_opportunity_card(view)
    panels = _assert_collapsible_schema_v2(rendered)
    l0, l1, l2 = _layers(rendered)

    l1_column_sets = [el for el in panels[0]["elements"] if el.get("tag") == "column_set"]
    assert len(l1_column_sets) >= 2
    for cs in l1_column_sets:
        assert 1 <= len(cs["columns"]) <= 2

    # Irrelevant unavailable plan/OI/spread fields do not clutter L0 or L1.
    for noisy in ("OI 未提供", "OI变化 未提供", "价差 未提供 USDT", "周期暂不可用"):
        assert noisy not in (l0 + l1)
    # Material missing inputs grouped into one compact data-quality indicator.
    assert "数据完整度 · 部分缺口" in l1
    assert "资金费率" in l1 and "OI" in l1
    assert "UTC+8" in l1

    # Noisy UNAVAILABLE candidate/episode/advisory lines omitted from NO_SETUP L2 audit,
    # while preserving real audit metadata.
    for noisy_audit in ("候选到期 UNAVAILABLE", "Episode ID UNAVAILABLE", "止损语义 UNAVAILABLE", "Advisory ID UNAVAILABLE"):
        assert noisy_audit not in l2
    for required_audit in (
        f"Card ID {view.card_id}",
        f"Publication SHA-256 {PUB_SHA}",
        "NO_FAMILY_MATCH",
        "TRADE=DISABLED",
        "UTC+8",
    ):
        assert required_audit in l2


# ---------------------------------------------------------------------------
# Defect 4: Rich NO_SETUP above-the-fold utility & truthful AI states
# ---------------------------------------------------------------------------


def test_v51_no_setup_above_the_fold_utility_and_viewport_budget():
    card = _card("NO_SETUP", reasons=["REGIME_NOT_DIRECTIONAL"])
    ctx = _context_with_long_atr(card)
    view = build_unified_opportunity_view(card, market_context=ctx)
    rendered = render_unified_opportunity_card(view)
    l0, l1, l2 = _layers(rendered, line_budget=14)
    _assert_collapsible_schema_v2(rendered)

    assert rendered["header"]["title"]["content"] == "BTCUSDT · 无入场形态"
    assert "周期暂不可用" not in rendered["header"]["subtitle"]["content"]
    assert "常规巡检" in rendered["header"]["subtitle"]["content"]
    assert "UTC+8" in rendered["header"]["subtitle"]["content"]

    for expected in (
        "最新标记价 (USDT)",
        "95,420.50",
        "趋势结构",
        "ATR 波动参考 (USDT)",
        "2,472.71",
        "1,557.33",
        "数据完整度",
        "无入场原因 · 4H 方向不明",
        "下次评估 · 等待 4H 方向确立（下一根4H收盘）",
        "仅观察 / 未执行",
        "AI · 无触发事件（确定性核心模式）",
    ):
        assert expected in l0
    assert "TRADE=DISABLED" not in l0 and "TRADE=DISABLED" in l2


@pytest.mark.parametrize(
    ("status", "delivery_label", "advisory_note", "expected_l0", "expected_l2_label"),
    [
        (
            "NO_SETUP",
            DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY,
            None,
            "AI · 无触发事件（确定性核心模式）",
            DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY,
        ),
        (
            "WATCH",
            DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY,
            "EVENT_BUS_COOLDOWN",
            "AI · 按策略跳过（确定性核心模式）",
            DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY,
        ),
        (
            "NO_SETUP",
            DELIVERY_LABEL_AI_DISABLED,
            None,
            "AI 研判未启用",
            DELIVERY_LABEL_AI_DISABLED,
        ),
        (
            "WATCH",
            DELIVERY_LABEL_AI_UNAVAILABLE,
            "BACKEND_TIMEOUT",
            "AI 研判暂不可用",
            DELIVERY_LABEL_AI_UNAVAILABLE,
        ),
        (
            "WATCH",
            DELIVERY_LABEL_FALLBACK,
            "VALIDATION_FAILED",
            "AI 研判暂不可用",
            DELIVERY_LABEL_FALLBACK,
        ),
    ],
)
def test_v51_truthful_ai_state_distinction(status, delivery_label, advisory_note, expected_l0, expected_l2_label):
    card = _card(status)
    view = build_unified_opportunity_view(card, delivery_label=delivery_label, advisory_note=advisory_note)
    l0, _, l2 = _layers(render_unified_opportunity_card(view))
    assert expected_l0 in l0
    assert f"AI {expected_l2_label}" in l2
    if advisory_note:
        assert advisory_note in l2
    if delivery_label == DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY:
        assert "AI 研判暂不可用" not in l0
        assert DELIVERY_LABEL_AI_UNAVAILABLE not in l2


# ---------------------------------------------------------------------------
# Defect 5: State-adaptive cards & 5-symbol periodic summary as default surface
# ---------------------------------------------------------------------------


def test_v51_executable_puts_plan_and_risk_before_ai():
    card = _card("EXECUTABLE")
    card["episode"]["horizon_lane"] = "SWING_SHORT"
    card["plan"]["partial_exit_fractions"] = ["0.5", "0.3", "0.2"]
    card["plan"]["schema"] = "B2_MARKET_PLAN_V1"
    card["plan"]["targets"].append({"label": "TP3", "price": "54200.00", "net_r": "2.85"})
    ctx = _context_with_long_atr(card)
    now = card["evaluated_ms"] + 1_000
    event, advisory = _verified_advisory(card, ctx, now_ms=now)
    view = build_unified_opportunity_view(card, market_context=ctx, event=event, advisory=advisory, now_ms=now)
    rendered = render_unified_opportunity_card(view)
    l0, l1, _ = _layers(rendered)

    assert rendered["header"]["subtitle"]["content"] == "B2_TREND_SETUP_V1 · 短波段 24–48h"
    ai_pos = l0.index("AI · ")
    for plan_marker in ("计划入场区间", "计划止损价", "TP1", "净盈亏比", "仓位", "退出分配"):
        assert l0.index(plan_marker) < ai_pos
    assert "AI 研判详情" in l1


def test_v51_invalid_and_expired_omit_obsolete_trade_plans():
    active_plan = _card("WATCH")["plan"]
    for status, is_demo in (("INVALID", False), ("WATCH", True)):
        card = _card(status, reasons=["STRUCTURAL_INVALIDATION"] if status == "INVALID" else ["INDEPENDENT_15M_PENDING"])
        card["plan"] = deepcopy(active_plan)
        view = build_unified_opportunity_view(card, is_historical_demo=is_demo)
        rendered = render_unified_opportunity_card(view)
        l0, l1, _ = _layers(rendered)
        _assert_collapsible_schema_v2(rendered)
        assert "周期暂不可用" not in rendered["header"]["subtitle"]["content"]
        assert "终态复核" in rendered["header"]["subtitle"]["content"]
        for obsolete in ("51,100.00", "50,200.00", "TP1", "计划止损价", "退出分配", "交易几何与风控"):
            assert obsolete not in (l0 + l1)
        with pytest.raises(BridgeError):
            with_unified_review_buttons(
                rendered,
                card,
                chat_id="oc_fixture",
                sender_open_id="ou_fixture",
                signing_key=b"01234567890123456789012345678901",
                view=view,
                is_historical_demo=is_demo,
            )


@pytest.mark.parametrize("status", ["SOURCE_BLOCKED", "NOT_EVALUATED"])
def test_v51_source_blocked_and_not_evaluated_distinct_from_no_setup(status):
    card = _card(status, reasons=["COLLECT_TIMEOUT" if status == "SOURCE_BLOCKED" else "EXPLICIT_STRATEGY_EVALUATION_REQUIRED"])
    card["plan"] = _card("WATCH")["plan"]
    view = build_unified_opportunity_view(card)
    rendered = render_unified_opportunity_card(view)
    l0, l1, l2 = _layers(rendered)
    _assert_collapsible_schema_v2(rendered)

    title = rendered["header"]["title"]["content"]
    subtitle = rendered["header"]["subtitle"]["content"]
    assert "无入场形态" not in title
    assert "多" not in title and "空" not in title
    assert "周期暂不可用" not in subtitle
    assert "不可视为无入场形态" in l0
    assert "暂无有效形态" not in l0
    for stale in ("51,100.00", "50,200.00", "TP1", "计划止损价"):
        assert stale not in (l0 + l1)
    assert status in l2


def test_v51_five_symbol_periodic_summary_remains_default_routine_no_setup_surface(tmp_path):
    cards = [_summary_card(sym, DAY_4H, status="NO_SETUP", price="100.50") for sym in DAILY_USE_SYMBOLS]
    plan = plan_scan(
        tmp_path,
        previous={},
        cards=cards,
        tick_ms=DAY_4H,
        summary=True,
        now_ms=DAY_4H + 20_000,
        symbols=DAILY_USE_SYMBOLS,
    )
    selected = delivery_selection(plan, cards, aggregate_summary=True)
    # Routine NO_SETUP emits zero per-symbol alerts when aggregate_summary=True.
    assert selected == []

    # 5-symbol periodic summary renders cleanly; individual NO_SETUP inspection remains available on demand.
    summary_view = build_market_summary_view(
        configured_symbols=DAILY_USE_SYMBOLS, tick_ms=DAY_4H, now_ms=DAY_4H + 20_000, cards=cards,
    )
    summary_card = render_market_summary_card(summary_view)
    _layers(summary_card)
    _assert_collapsible_schema_v2(summary_card)

    indiv = render_opportunity_candidate(cards[0])
    assert indiv["card_unified"] is not None
    _layers(indiv["card_unified"])
    _assert_collapsible_schema_v2(indiv["card_unified"])


# ---------------------------------------------------------------------------
# Determinism, long-content safety & delivery identity stability
# ---------------------------------------------------------------------------


def test_v51_rendering_is_deterministic_and_handles_long_untrusted_text():
    card = _card("WATCH")
    card["episode"]["horizon_lane"] = "INTRADAY"
    ctx = _context_with_long_atr(card)
    now = card["evaluated_ms"] + 1_000
    event, advisory = _verified_advisory(card, ctx, now_ms=now)
    long_note = "A" * 500 + "\n*markdown* [link](https://example.com) <script>"
    view = build_unified_opportunity_view(
        card,
        market_context=ctx,
        event=event,
        advisory=advisory,
        runner_note=long_note,
        now_ms=now,
    )
    first = render_unified_opportunity_card(view)
    second = render_unified_opportunity_card(view)
    assert first == second
    assert digest(first) == digest(second)
    blob = json.dumps(first, ensure_ascii=False)
    assert "<script>" not in blob
    assert "https://example.com" not in blob or "\\(" in blob
