from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from test_v15_client05_premium import _illustration
from test_v15_client05_sol import _overview, _overview_cards, _text

from quant_agent_bridge import v6_ui as v6
from quant_agent_bridge.feishu_environment import overview_binding
from quant_agent_bridge.feishu_payload import native_payload_within_limits
from quant_agent_bridge.v6_cards import (
    render_opportunity,
    render_overview,
)
from quant_agent_bridge.v6_opportunity_view import build_unified_opportunity_view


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
    assert "padding" not in card["header"]
    assert card["body"]["padding"] == "10px 14px 10px 14px"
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

    assert card["header"]["title"]["content"] == "BTCUSDT"
    assert any(tag.get("text", {}).get("content") == "做多" for tag in card["header"].get("text_tag_list", ()))
    assert "padding" not in card["header"]
    assert "计划入场区间" in text
    assert "标记价" in text
    assert "硬止损" in text
    assert "TP1 目标价" in text
    assert "分批止盈" in text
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


def _plain_text_leaks(node, path="$"):
    """Inspect every nested plain_text node, including collapsed content."""
    if isinstance(node, dict):
        if node.get("tag") == "plain_text":
            content = node.get("content")
            if isinstance(content, str) and any(
                marker in content.lower() for marker in ("<font", "**", "`")
            ):
                yield path, content
        for key, value in node.items():
            yield from _plain_text_leaks(value, f"{path}.{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _plain_text_leaks(value, f"{path}[{index}]")


def test_v6_primary_callout_preserves_markdown_and_icon():
    text = "**单笔风险预算** 2%  \n<font color='cus-1'>固定 R</font> `R`"
    callout = v6.callout(text, "primary", icon="allocation")
    label = callout["columns"][0]["elements"][0]
    assert label["tag"] == "markdown"
    assert label["content"] == text
    assert label["icon"] == v6.semantic_icon("allocation", "primary", custom=False)
    assert not list(_plain_text_leaks(callout))


def test_v6_all_gallery_cards_have_no_plain_text_markup_leaks(tmp_path):
    # Run the real gallery builder in a separate process, keeping its fixture
    # imports and temporary state isolated from the rest of the test suite.
    builder = Path(__file__).resolve().parents[1] / "qa" / "build_v6_gallery.py"
    child_env = os.environ.copy()
    child_paths = [item for item in sys.path if item]
    inherited = child_env.get("PYTHONPATH", "")
    if inherited:
        child_paths.append(inherited)
    child_env["PYTHONPATH"] = os.pathsep.join(child_paths)
    subprocess.run([sys.executable, str(builder), "--out-dir", str(tmp_path)], check=True, env=child_env)
    payload = json.loads((tmp_path / "SIMULATED_NON_SENDABLE.json").read_text())
    cards = payload["cards"]
    assert payload["non_sendable"] is True and payload["synthetic_only"] is True
    assert set(cards) == {
        "market_overview", "overview_15", "long_opportunity", "short_opportunity",
        "single_coin_inspection", "v6_center", "decision_journal",
        "risk_center_unavailable", "risk_center_partial", "guardian_incident_detail",
        "mtf_regime_full",
    }
    # Positive control ensures the recursive guard really detects each marker.
    for markup in ("<font color='cus-1'>x</font>", "**x**", "`x`"):
        nested = {"elements": [{"text": {"tag": "plain_text", "content": markup}}]}
        assert list(_plain_text_leaks(nested))
    leaks = [
        (name, path, content)
        for name, card in cards.items()
        for path, content in _plain_text_leaks(card)
    ]
    assert not leaks, leaks
    risk = cards["risk_center_partial"]
    assert "单笔风险预算" in _text(risk) and "组合总风险预算" in _text(risk)

def test_v6_native_finalize_preserves_columns_and_repairs_late_palette():
    from copy import deepcopy

    original = v6.native_card(v6._native_header("native"), [
        v6.panel("详情", "detail", v6.caption("detail"), icon="audit"),
        v6.metrics(v6.metric("KPI", "1")),
    ])
    original["body"]["elements"].append(v6.callout("late warning", "warn"))
    before = deepcopy(original)
    normalized = v6.finalize_native_card(original)
    assert original == before
    assert "padding" not in normalized["header"]
    assert normalized["body"]["padding"] == "10px 14px 10px 14px"
    panel = normalized["body"]["elements"][0]
    assert "padding" not in panel and "padding" not in panel["header"]
    assert normalized["body"]["elements"][1] == before["body"]["elements"][1]
    used = set()
    v6._used_colors(normalized, used)
    assert used <= set(normalized["config"]["style"]["color"])
    assert v6.finalize_native_card(normalized) == normalized
    assert native_payload_within_limits(normalized)
