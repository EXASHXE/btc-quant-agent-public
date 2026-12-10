"""Presentation-only regressions for the native V5.2.2 cards."""

import json
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace

from test_v15_client05_premium import _assert_native
from test_v15_client05_sol import (
    NOW,
    PLAN,
    TICK,
    _bind,
    _buttons,
    _export,
    _illustration,
    _overview,
    _overview_cards,
    _payloads,
    _render_scenario,
    _text,
    _verified_advisory,
    _watch_card_unestablished_tp1,
)

from quant_agent_bridge.advisory_types import DELIVERY_LABEL_FALLBACK, EventAdvisoryPolicy
from quant_agent_bridge.client05_interaction import Client05Interaction
from quant_agent_bridge.feishu_environment import overview_binding
from quant_agent_bridge.v6_cards import (
    render_inspection,
    render_opportunity,
    render_overview,
)
from quant_agent_bridge.v6_opportunity_view import build_unified_opportunity_view
from quant_agent_bridge.v6_ui import semantic_icon
from quant_core.opportunity_triage import TriageCandidate, triage_opportunities


def _budget(card):
    _assert_native(card)
    components = sum("tag" in node for node in _payloads(card))
    native_json = json.dumps(card, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    envelope = json.dumps({
        "receive_id": "oc_" + "f" * 32, "msg_type": "interactive", "content": native_json, "uuid": "f" * 36,
    }, ensure_ascii=False, separators=(",", ":"))
    assert len(envelope.encode()) <= 30_000 and components <= 200


def test_overview_fifteen_covered_rows_preserve_detail_and_budget(monkeypatch):
    view = _overview(_overview_cards(mixed=True), mixed=True)
    symbols = view.configured_symbols + (
        "ADAUSDT", "DOGEUSDT", "XRPUSDT", "LTCUSDT", "TRXUSDT",
        "BNBUSDT", "AVAXUSDT", "ATOMUSDT", "SUIUSDT", "OPUSDT",
    )
    detail = "等待十五分钟收盘确认回踩条件，同时复核流动性与标记价是否有效"
    rows = [
        replace(view.rows[index % len(view.rows)], symbol=symbol, latest_price="12345678901.123456",
                funding_rate="+0.000012345678%", dominant_blocker_zh=detail,
                direction="LONG", atr_4h="12.123456789")
        for index, symbol in enumerate(symbols)
    ]
    view = replace(view, configured_symbols=symbols, rows=tuple(rows))
    binder = _bind("overview", overview_binding(view), symbols[-1])
    card = render_overview(view, action=binder, selected=symbols[-1])
    _budget(card)
    visible = card["body"]["elements"]
    assert all("<br>" not in node.get("content", "") for node in _payloads(card))
    assert len([node for node in visible if detail in node.get("content", "")]) == 15
    assert not any(node.get("background_style") == "bg-white" for node in _payloads(card))
    assert "源阻断" in _text(card) and "已失效" in _text(card)
    assert not _buttons(card)
    live = render_overview(replace(view, evidence_lane="GENUINE"), action=binder, selected=symbols[-1])
    _budget(live)
    assert _buttons(live) == {name: binder(name) for name in ("select", "inspect", "market_ai", "refresh")}
    monkeypatch.setenv("QUANT_FEISHU_TREND_LONG_IMAGE_KEY", "img_v2_00000000-0000-4000-8000-000000000001")
    all_watch = replace(view, evidence_lane="GENUINE", rows=tuple(
        replace(row, disposition="WATCH", observed_oi_base="10330564.07", observed_spread_usdt="0.01")
        for row in rows
    ))
    max_icons = render_overview(all_watch, action=binder, selected=symbols[-1], ai_state="COMPLETE",
                                review=("市场观察" * 40, "反向证据" * 30), notice="已切换至最新发布")
    _budget(max_icons)
    _export("client06b_15_full.json", {"overview_15_full": card, "overview_15_watch": max_icons})


def test_signed_actions_and_financial_evidence_on_normal_opportunity():
    source = _illustration()
    original = deepcopy(source)
    view = build_unified_opportunity_view(source, now_ms=PLAN)
    simulated = _render_scenario(source)
    tiles = next(
        item for item in simulated["body"]["elements"]
        if item.get("tag") == "column_set" and len(item["columns"]) == 2
        and "硬止损" in str(item)
    )
    stop, tp1 = (column["elements"] for column in tiles["columns"])
    assert "42,980.00" in stop[1]["content"] and "44,150.00" in tp1[1]["content"]
    assert stop[1]["text_size"] == tp1[1]["text_size"] == "heading-2"
    assert "1.18R · 50%" in tp1[2]["content"]
    assert "**44,150.00**" in _text(simulated, expanded=False)
    assert all(f"**{price}**" in _text(simulated)
               for price in ("44,150.00", "44,462.00", "44,852.00"))
    assert "exit_scenarios" not in [item.get("element_id") for item in simulated["body"]["elements"]]
    assert "+1.63" in _text(simulated)
    binder = _bind("candidate", source["card_id"], source["symbol"])
    live = render_opportunity(replace(view, evidence_lane="GENUINE"), source, action=binder)
    assert _buttons(live) == {name: binder(name) for name in ("track", "fast", "skip_menu", "deep")}
    assert source == original
    _budget(live)


def test_advisory_eligibility_and_bound_completion():
    source, context = _watch_card_unestablished_tp1("SOLUSDT")
    event, advisory = _verified_advisory(source, context)
    assessment, = triage_opportunities((TriageCandidate(source, context),), tick_ms=TICK, now_ms=NOW)
    bridge = SimpleNamespace(v3_backend=lambda *args, **kwargs: None, policy=EventAdvisoryPolicy())
    assert Client05Interaction._candidate_eligibility(bridge, event, source, assessment, NOW) == "AVAILABLE"
    assert Client05Interaction._candidate_eligibility(bridge, None, source, assessment, NOW) == "NO_EVENT"
    assert Client05Interaction._candidate_eligibility(bridge, event, source, assessment, NOW + 600_000) == "INELIGIBLE"
    del bridge.v3_backend
    assert Client05Interaction._candidate_eligibility(bridge, event, source, assessment, NOW) == "UNAVAILABLE"

    projection = build_unified_opportunity_view(source, market_context=context, now_ms=NOW)
    claimed = render_opportunity(projection, source, ai_state="COMPLETE")
    assert "已完成" not in _text(claimed) and "状态待核实" in _text(claimed)
    binder = _bind("candidate", source["card_id"], source["symbol"])
    cases = {
        "watch_manual_eligible": render_opportunity(projection, source, action=binder,
                                                     manual_eligibility="AVAILABLE", watch_eligibility="AVAILABLE"),
        "watch_manual_ineligible": render_opportunity(projection, source, action=binder,
                                                       manual_eligibility="INELIGIBLE", watch_eligibility="INELIGIBLE"),
    }
    assert "通过前置检查 · 仅 FAST" in _text(cases["watch_manual_eligible"])
    assert "结构符合 FAST" in _text(cases["watch_manual_eligible"])
    assert "当前条件不符" in _text(cases["watch_manual_ineligible"])
    assert "观察条件不符" in _text(cases["watch_manual_ineligible"])
    assert "deep" not in _buttons(cases["watch_manual_eligible"])
    assert all("已完成" not in _text(card) for card in cases.values())
    bound = build_unified_opportunity_view(source, market_context=context, event=event, advisory=advisory, now_ms=NOW)
    assert "自动 AI 研判" in _text(render_opportunity(bound, source))
    assert "已完成" in _text(render_opportunity(bound, source))
    for label, copy in (("AI_UNAVAILABLE", "暂不可用"), ("AI_DISABLED", "未启用"),
                        ("DETERMINISTIC_CORE_ONLY", "策略跳过")):
        view = build_unified_opportunity_view(source, market_context=context, delivery_label=label,
                                              advisory_note="POLICY_SKIPPED", now_ms=NOW)
        rendered = render_opportunity(view, source)
        assert copy in _text(rendered) and "已完成" not in _text(rendered)
        cases[label.lower()] = rendered
    failed = build_unified_opportunity_view(source, market_context=context, delivery_label=DELIVERY_LABEL_FALLBACK,
                                            advisory_note="BACKEND_TIMEOUT", now_ms=NOW)
    assert "研判失败" in _text(render_opportunity(failed, source))
    # These source fixtures have genuine schemas. The evidence serializer
    # labels them simulated and strips their fixture callbacks for preview.
    _export("client06b_advisory.json", cases)


def test_shared_bound_assets_render_in_real_surfaces(monkeypatch):
    keys = {
        "BRAIN": "img_v2_00000000-0000-4000-8000-000000000003",
        "CHART_CANDLESTICK": "img_v2_00000000-0000-4000-8000-000000000004",
        "ACTIVITY": "img_v2_00000000-0000-4000-8000-000000000005",
    }
    for name, key in keys.items():
        monkeypatch.setenv(f"QUANT_FEISHU_{name}_IMAGE_KEY", key)
    cards = _overview_cards()
    summary = render_overview(_overview(cards))
    source = cards["BTCUSDT"]
    inspection = render_inspection(build_unified_opportunity_view(source), source)
    assert summary["header"]["icon"]["img_key"] == keys["CHART_CANDLESTICK"]
    assert {node["img_key"] for node in _payloads(inspection) if node.get("tag") == "custom_icon"} >= {
        keys["BRAIN"], keys["ACTIVITY"],
    }
    for card in (summary, inspection):
        _budget(card)
    monkeypatch.setenv("QUANT_FEISHU_ACTIVITY_IMAGE_KEY", keys["BRAIN"])
    assert semantic_icon("activity")["token"] == "signal_outlined"
    assert semantic_icon("ai")["token"] == "robot_outlined"
    _export("client06b_custom_icons.json", {"overview_icon_binding": summary, "inspection_icon_binding": inspection})
