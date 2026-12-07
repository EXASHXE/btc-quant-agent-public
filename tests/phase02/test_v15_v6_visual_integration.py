from __future__ import annotations

from test_v15_client05_sol import _overview, _overview_cards, _text
from test_v15_client05_premium import _illustration
from quant_agent_bridge.client05_cards import render_overview, render_opportunity
from quant_agent_bridge.client05_interaction import overview_binding
from quant_agent_bridge.unified_opportunity_view import build_unified_opportunity_view
from quant_agent_bridge.feishu_payload import native_payload_within_limits
from quant_agent_bridge import v6_visual_ui as v6


def _has_tag(node, tag):
    if isinstance(node, dict):
        if node.get("tag") == tag:
            return True
        return any(_has_tag(value, tag) for value in node.values())
    if isinstance(node, list):
        return any(_has_tag(value, tag) for value in node)
    return False


def _overview_action(view):
    from test_v15_client05_sol import _bind
    return _bind("overview", overview_binding(view), "BTCUSDT")


def test_v6_overview_uses_adaptive_terminal_hierarchy_and_native_shell():
    view = _overview(_overview_cards())
    card = render_overview(view, selected="BTCUSDT", action=_overview_action(view))
    text = _text(card)

    assert card["schema"] == "2.0"
    assert card["header"]["title"]["content"] == "QUANT · 市场全景"
    assert card["header"]["padding"] == "12px 14px"
    assert card["body"]["padding"] == "10px 14px"
    assert "市场体制" in text
    assert "策略机会矩阵" in text
    assert "B2_TREND_SETUP_V1" in text
    assert "候选观察" in text and "H3" in text
    assert "AI 自动市场摘要当前未启用" in text
    assert "模拟行情" in text
    assert _has_tag(card, "select_static")
    assert native_payload_within_limits(card)


def test_v6_opportunity_card_surfaces_plan_risk_and_target_kpis():
    raw = _illustration("LONG")
    raw["historical_demo"] = True
    view = build_unified_opportunity_view(raw)
    card = render_opportunity(view, raw, ai_state="UNAVAILABLE")
    text = _text(card)

    assert card["header"]["title"]["content"].endswith("做多")
    assert card["header"]["padding"] == "12px 14px"
    assert "计划入场区间" in text
    assert "标记价" in text
    assert "硬止损" in text
    assert "TP1 目标价" in text
    assert "分批止盈与减仓计划" in text
    assert "净 R" in text
    assert "减仓" in text
    assert "多周期结构" in text
    assert native_payload_within_limits(card)


def test_v6_primary_callout_and_compact_regime_segments_are_supported():
    callout = v6.callout("生产基线 B2", "primary", icon="activity")
    assert callout["tag"] == "column_set"
    assert "生产基线 B2" in str(callout)
    assert _has_tag(callout, "standard_icon")
    segments = v6.market_structure_rows(type("Distribution", (), {
        "up_symbols": 2, "down_symbols": 1, "range_symbols": 1, "transition_symbols": 1,
        "unavailable_symbols": 0,
    })())
    assert len(segments) == 1 and segments[0]["tag"] == "column_set"
    assert len(segments[0]["columns"]) == 4
    assert all(segment["tag"] == "column" for segment in segments[0]["columns"])
