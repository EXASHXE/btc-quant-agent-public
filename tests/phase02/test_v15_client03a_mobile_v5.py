"""Offline regressions for the V5 JSON 2.0 decision viewport."""

import json
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal

import pytest

from quant_agent_bridge.facade import BridgeError
from quant_agent_bridge.feishu_card import (
    render_market_summary_card,
    render_unified_opportunity_card,
    review_action_id,
    with_unified_review_buttons,
)
from quant_agent_bridge.hermes_adapter import HOME_CHAT
from quant_agent_bridge.market_summary_view import build_market_summary_view
from quant_agent_bridge.unified_opportunity_view import (
    DELIVERY_LABEL_AI_DISABLED,
    DELIVERY_LABEL_AI_UNAVAILABLE,
    build_unified_opportunity_view,
)
from quant_transport.routes import DAILY_USE_SYMBOLS

from test_v13_client01_unified_feishu import _verified_advisory
from test_v13_market_summary import PUB_SHA, _card
from test_v14_client02_v4_polish import _genuine_watch_card
from test_i1_monitoring import TICK, radar_response


def _opportunity(status="WATCH", **kwargs):
    return _genuine_watch_card(
        "BTCUSDT", tick_ms=TICK, scan_id=42, pub_sha=PUB_SHA, status=status, **kwargs,
    )


def _walk(elements):
    for element in elements:
        yield element
        yield from _walk(element.get("columns", ()))
        yield from _walk(element.get("elements", ()))


def _line_count(element):
    tag = element["tag"]
    if tag == "column_set":
        return max(sum(map(_line_count, column["elements"])) for column in element["columns"])
    if tag in ("collapsible_panel", "button"):
        return 1
    assert tag == "markdown"
    return len(element["content"].splitlines())


def _layers(card, *, line_budget=14):
    assert card["schema"] == "2.0" and card["config"]["update_multi"] is True
    elements = card["body"]["elements"]
    assert len(elements) <= 6
    assert 2 + sum(map(_line_count, elements)) <= line_budget  # Includes header and panel titles.
    panels = [element for element in elements if element["tag"] == "collapsible_panel"]
    assert len(panels) == 2
    for index, panel in enumerate(panels, start=1):
        assert panel["expanded"] is False
        assert panel["header"]["title"]["content"].startswith(f"L{index} · ")
        assert panel["elements"]

    visible = [element for element in elements if element["tag"] != "collapsible_panel"]
    for element in _walk(visible):
        assert "background_style" not in element
        if element["tag"] == "column_set":
            assert 1 <= len(element["columns"]) <= 3
    assert sum(e["tag"] == "collapsible_panel" for e in _walk(elements)) == 2
    l0, l1, l2 = (
        "\n".join(element["content"] for element in _walk(layer) if element["tag"] == "markdown")
        for layer in (visible, panels[0]["elements"], panels[1]["elements"])
    )
    for forbidden in ("TRADE=DISABLED", "AI_UNAVAILABLE", "成交入场价", "硬止损", "模型估计止损", "未标注周期"):
        assert forbidden not in l0
    assert "TRADE=DISABLED" in l2
    return l0, l1, l2


def test_watch_consolidates_targets_and_sizing_and_reports_authoritative_blocker():
    reason = "TARGET_BEYOND_FIRST_OBSTACLE"
    card = _opportunity(reasons=["FIRST_OBSTACLE_ROOM_INSUFFICIENT", "REFERENCE_DEPTH_INSUFFICIENT"])
    card["episode"]["horizon_lane"] = "INTRADAY"
    card["plan"].update(
        obstacles={"first": {"frame": "4h", "price": "51855.00"}, "4h": {"price": "51855.00"}},
        first_obstacle_after_cost_r="0.731234567899",
        targets=[{"label": f"TP{i}", "reason": reason} for i in range(1, 4)],
        atr_4h="181.25", spread_usdt="0.05", open_interest_base="99.18",
    )
    original = deepcopy(card)
    view = build_unified_opportunity_view(card, delivery_label=DELIVERY_LABEL_AI_UNAVAILABLE)
    rendered = render_unified_opportunity_card(view)
    l0, l1, l2 = _layers(rendered)
    assert rendered["header"]["title"]["content"] == "BTCUSDT · 多 · 观察中"
    assert rendered["header"]["subtitle"]["content"] == "B2_TREND_SETUP_V1 · 日内 4–12h"
    assert l0.splitlines() == [
        "参考入场区间 (USDT)", "**51,100.00–51,200.00**", "计划止损价", "**50,200.00** · −1.95%",
        "TP1/TP2/TP3 未建立（目标超出首道障碍）", "仓位暂不可用",
        "主阻塞 · 首障碍净空间不足", "净 约 0.731235R / 门槛 0.85R · 首障碍 51,855.00",
        "下一触发 · 复核首障碍净空间", "仅观察 / 未执行", "AI 研判暂不可用",
    ]
    assert all(detail in l1 for detail in ("参考深度不足", "181.25", "OI 99.18", "价差 0.05", "51,855.00"))
    assert all(code in l2 and code not in l0 for code in (*view.reasons, reason))
    assert card == original and view.blocker_actual_r == "0.731234567899"
    assert render_unified_opportunity_card(view) == rendered


def test_watch_missing_features_and_thresholds_remain_unavailable():
    card = _opportunity(reasons=["FIRST_OBSTACLE_ROOM_INSUFFICIENT"])
    card["plan"] = {}
    card["policy"] = {}
    card["card_context"] = {}
    view = build_unified_opportunity_view(card)
    rendered = render_unified_opportunity_card(view)
    l0, l1, _ = _layers(rendered)
    assert "周期暂不可用" in rendered["header"]["subtitle"]["content"]
    assert "净 未建立 / 门槛 暂不可用" in l0
    assert "首障碍 " not in l0
    assert "资金费率" in l1 and "数据完整度" in l1
    assert view.risk.quantity is None and view.market_state.atr_4h is None

    card["reasons"] = ["INDEPENDENT_15M_PENDING"]
    card["episode"]["confirmation_line"] = "51201.50"
    l0, _, _ = _layers(render_unified_opportunity_card(build_unified_opportunity_view(card)))
    assert "下一触发 · 15m 收盘确认 · 确认线 51,201.50" in l0


def test_executable_uses_complete_ladder_and_retains_exact_plan_values():
    card = _opportunity("EXECUTABLE")
    card["plan"]["direction"] = "SHORT"
    card["plan"].update(
        entry_low="0.00425", entry_high="0.00425", entry_fill="0.004250",
        hard_stop="0.004350", invalidation_price="0.004360",
        targets=[
            {"label": f"TP{i}", "price": price, "net_r": net, "exit_fraction": "0.25"}
            for i, (price, net) in enumerate(
                [("0.004100", "1.125000000000001"), ("0.003900", "2.123"), ("0.003750", "3.456")],
                start=1,
            )
        ],
    )
    view = build_unified_opportunity_view(card, runner_note="尾仓按原止损退出")
    risk = replace(view.risk, sizing_status="OK", quantity="1.000010", actual_risk_usdt="0.005001")
    l0, l1, l2 = _layers(render_unified_opportunity_card(replace(view, risk=risk)))
    for text in (
        "计划入场价", "0.004250", "计划止损价", "+2.35%", "TP1", "TP2", "TP3", "净盈亏比",
        "固定R仓位", "预计止损损失 0.005001", "退出分配", "尾仓 25%",
    ):
        assert text in l0
    assert "结构失效位 0.004360" in l1 and "净 1.13R" in l1
    assert "1.125000000000001" not in l1 and "1.125000000000001" in l2
    assert "尾仓按原止损退出" in l1
    assert view.entry_reference == "0.004250" and view.targets[0].net_r == "1.125000000000001"
    assert view.trade_execution_enabled is False


def test_executable_reads_b2_exit_policy_from_core_plan():
    card = _opportunity("EXECUTABLE")
    card["plan"].update(schema="B2_MARKET_PLAN_V1", partial_exit_fractions=["0.5", "0.3", "0.2"])
    card["plan"]["targets"].append({"label": "TP3", "price": "53500.00"})
    view = build_unified_opportunity_view(card)
    l0, _, _ = _layers(render_unified_opportunity_card(view))
    assert "退出分配 · TP1 50% / TP2 30% / TP3 20%" in l0
    assert [target.exit_fraction for target in view.targets] == [Decimal("0.5"), Decimal("0.3"), Decimal("0.2")]


@pytest.mark.parametrize("only_one_fact", [True, False])
def test_partial_and_missing_risk_share_one_row(only_one_fact):
    view = build_unified_opportunity_view(_opportunity())
    risk = replace(view.risk, quantity="0.015000") if only_one_fact else view.risk
    l0, _, _ = _layers(render_unified_opportunity_card(replace(view, risk=risk)))
    sizing_rows = [line for line in l0.splitlines() if "仓位" in line]
    assert len(sizing_rows) == 1
    if only_one_fact:
        assert "0.015000" in sizing_rows[0] and "部分仓位数据暂不可用" in sizing_rows[0]
    else:
        assert sizing_rows == ["仓位暂不可用"]


@pytest.mark.parametrize("status", ["INVALID", "NO_SETUP", "SOURCE_BLOCKED"])
def test_non_actionable_states_do_not_expose_stale_plan(status):
    active = _opportunity()
    card = _opportunity(status, reasons=["STRUCTURAL_INVALIDATION" if status == "INVALID" else "COLLECT_TIMEOUT"])
    card["plan"] = active["plan"]
    view = build_unified_opportunity_view(card)
    rendered = render_unified_opportunity_card(view)
    budget = 10 if status == "INVALID" else 14
    l0, l1, _ = _layers(rendered, line_budget=budget)
    for stale in ("51,100.00", "50,200.00", "TP1", "计划止损价"):
        assert stale not in (l0 + l1)
    if status == "INVALID":
        assert rendered["header"]["title"]["content"].endswith("策略失效")
        for fact in ("结构失效", "失效确认", "UTC+8", "评估标记价", "失效前状态 · 暂不可用", "等待新信号K线收盘"):
            assert fact in l0
        with pytest.raises(BridgeError, match="REVIEW_CALLBACK_CARD_INVALID"):
            with_unified_review_buttons(rendered, card, chat_id="oc_fixture", sender_open_id="ou_fixture",
                                        signing_key=b"01234567890123456789012345678901", view=view)
    elif status == "SOURCE_BLOCKED":
        assert "数据受阻" in rendered["header"]["title"]["content"]
        assert "数据采集超时" in l0
    else:
        assert "无入场形态" in rendered["header"]["title"]["content"]


@pytest.mark.parametrize("label", ["VERIFIED", DELIVERY_LABEL_AI_UNAVAILABLE, DELIVERY_LABEL_AI_DISABLED])
def test_advisory_conclusion_evidence_and_identity_are_in_their_own_layers(label):
    card = _opportunity()
    context = radar_response(card, TICK)
    if label == "VERIFIED":
        now = card["evaluated_ms"] + 1_000
        event, advisory = _verified_advisory(card, context, now_ms=now)
        view = build_unified_opportunity_view(card, market_context=context, event=event, advisory=advisory, now_ms=now)
    else:
        view = build_unified_opportunity_view(card, delivery_label=label)
    l0, l1, l2 = _layers(render_unified_opportunity_card(view))
    ai_lines = [line for line in l0.splitlines() if line.startswith("AI")]
    assert len(ai_lines) == 1
    if label == "VERIFIED":
        assert ai_lines[0].startswith("AI · ")
        assert view.advisory.summary_line in l1
        assert "请求模型" in l2 and "执行模型" in l2
        identities = replace(view.advisory, model_requested="fast-v1", model_executed="fast-v2")
        visible, details, audit = _layers(render_unified_opportunity_card(replace(view, advisory=identities)))
        assert "请求模型 fast-v1 · 执行模型 fast-v2" in audit
        assert "fast-v1" not in visible + details and "fast-v2" not in visible + details
        assert view.advisory.delivery_label not in l0
    else:
        assert ai_lines == ["AI 研判未启用" if label == DELIVERY_LABEL_AI_DISABLED else "AI 研判暂不可用"]
    assert view.advisory.delivery_label in l2


def test_summary_five_symbols_precision_negative_percent_and_two_panel_layout():
    statuses = ("WATCH", "EXECUTABLE", "NO_SETUP", "INVALID", "WATCH")
    prices = ("61155.0123456789", "1556.990000", "0.004251", "64.28", "8.3121000")
    cards = [
        _card(symbol, TICK, status=status, price=price, reasons=["INDEPENDENT_15M_PENDING"])
        for symbol, status, price in zip(DAILY_USE_SYMBOLS, statuses, prices, strict=True)
    ]
    changes = {
        symbol: {
            "ratio": Decimal("-0.0567") if index == 0 else Decimal("0.0231"),
            "bar_cutoff_ms": cards[index]["evaluation_receipt"]["bar_cutoff_venue_ms"],
            "source_publication_sha256": PUB_SHA,
        }
        for index, symbol in enumerate(DAILY_USE_SYMBOLS[:-1])
    }
    view = build_market_summary_view(cards=cards, tick_ms=TICK, now_ms=TICK + 20_000, configured_symbols=DAILY_USE_SYMBOLS,
                                     causal_4h_change_by_symbol=changes)
    rendered = render_market_summary_card(view)
    l0, l1, l2 = _layers(rendered)
    assert "5/5" in rendered["header"]["subtitle"]["content"]
    assert "整体偏多" in rendered["header"]["subtitle"]["content"]
    assert l0.count("重点观察") == 1
    assert "可执行 1 · 观察 2 · 无形态 1 · 失效 1" in l0
    assert "4-12h — / 24-48h — / 72-120h —" in l0
    assert "61,155.01 <font color='red'>−5.67%</font>" in l0
    assert "0.004251" in l0 and "8.3121 —" in l0
    assert view.rows[0].latest_price == prices[0] and prices[0] in l2
    assert "INDEPENDENT_15M_PENDING" in l2 and "INDEPENDENT_15M_PENDING" not in l0 + l1
    assert "暂无可验证的已收盘4H涨跌幅" in l1
    radar = rendered["body"]["elements"][1]
    assert [len(col["elements"][0]["content"].splitlines()) for col in radar["columns"]] == [6, 6, 6]

    # Expansion reveals two independent detail layers without changing any decision text.
    expanded = deepcopy(rendered)
    for panel in expanded["body"]["elements"][-2:]:
        panel["expanded"] = True
    assert expanded["body"]["elements"][:-2] == rendered["body"]["elements"][:-2]
    assert all(panel["expanded"] for panel in expanded["body"]["elements"][-2:])
    for expanded_panel, collapsed_panel in zip(expanded["body"]["elements"][-2:],
                                                rendered["body"]["elements"][-2:], strict=True):
        assert expanded_panel["elements"] == collapsed_panel["elements"]


def test_summary_only_spotlights_watch_and_keeps_data_errors_distinct():
    valid = _card(DAILY_USE_SYMBOLS[0], TICK, status="EXECUTABLE")
    invalid = _card(DAILY_USE_SYMBOLS[1], TICK, status="INVALID", as_of_offset=10)
    view = build_market_summary_view(cards=[valid, invalid], tick_ms=TICK, now_ms=TICK + 20_000,
                                     configured_symbols=DAILY_USE_SYMBOLS)
    l0, _, _ = _layers(render_market_summary_card(view))
    assert "重点观察" not in l0 and "失效 0" in l0
    assert "数据无效" in l0 and "缺失" in l0


def test_review_action_contract_and_column_limit():
    card = _opportunity()
    view = build_unified_opportunity_view(card, revision=2)
    rendered = render_unified_opportunity_card(view)
    key = b"01234567890123456789012345678901"
    kwargs = {"chat_id": HOME_CHAT, "sender_open_id": "ou_fixture", "signing_key": key}
    with_buttons = with_unified_review_buttons(rendered, card, view=view, include_intended_action=True, **kwargs)
    _layers(with_buttons)
    values = [e["value"] for e in _walk(with_buttons["body"]["elements"]) if e["tag"] == "button"]
    assert [v["action"] for v in values] == ["track", "skip", "details", "intended_action"]
    for value in values:
        body = {k: v for k, v in value.items() if k != "action_id"}
        assert body["revision"] == 2 and body["card_format"] == "UNIFIED_PREMIUM_V4"
        assert value["action_id"] == review_action_id(body, **kwargs)
    assert key.decode() not in json.dumps(with_buttons)
