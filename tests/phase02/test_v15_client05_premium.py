"""Native component, allocation, and Guardian regressions for CLIENT-05."""

import re
from dataclasses import replace
from decimal import Decimal as D

import pytest
from test_v15_client05_sol import (
    OVERVIEW,
    _bind,
    _buttons,
    _export,
    _illustration,
    _overview,
    _overview_cards,
    _payloads,
    _render_scenario,
    _text,
)

from quant_agent_bridge.client05_cards import render_overview
from quant_agent_bridge.client05_interaction import overview_binding
from quant_agent_bridge.exit_math_view import verify_exit_math
from quant_agent_bridge.feishu_card import render_guardian_alert_card
from quant_agent_bridge.market_summary_view import build_market_summary_view
from quant_agent_bridge.native_card_ui import allocation_bar, color_token
from quant_core.position_guardian import PositionGuardian

# This is a narrow allowlist for the features we emit. It is not an API emulator.
COMPONENT_FIELDS = {
    "plain_text": {"content"},
    "div": {"text", "text_size", "icon"},
    "text_tag": {"text", "color"},
    "markdown": {"content", "text_size", "text_align", "icon", "margin"},
    "hr": {"margin"},
    "column_set": {"flex_mode", "horizontal_spacing", "columns"},
    "column": {"width", "weight", "background_style", "vertical_align", "padding", "vertical_spacing", "elements"},
    "collapsible_panel": {"expanded", "padding", "vertical_spacing", "border", "header", "elements", "element_id"},
    "standard_icon": {"token", "color", "size"},
    "custom_icon": {"img_key"},
    "button": {"text", "type", "width", "behaviors", "disabled", "size", "icon"},
    "select_static": {"placeholder", "initial_option", "width", "options", "behaviors", "disabled"},
    "chart": {"aspect_ratio", "preview", "chart_spec"},
}


def _assert_native(card):
    assert set(card) == {"schema", "config", "header", "body"}
    assert card["schema"] == "2.0"
    assert set(card["config"]) == {"update_multi", "style"}
    assert card["config"]["update_multi"] is True
    assert set(card["config"]["style"]) == {"color"}
    assert set(card["header"]) <= {"title", "subtitle", "icon", "template", "padding", "text_tag_list"}
    assert set(card["body"]) == {"direction", "padding", "vertical_spacing", "elements"}
    colors = card["config"]["style"]["color"]
    for token, themes in colors.items():
        assert re.fullmatch(r"cus-\d+", token)
        assert set(themes) == {"light_mode", "dark_mode"}
        for rgba in themes.values():
            assert re.fullmatch(r"rgba\((\d{1,3},){3}1\)", rgba)
            assert all(int(rgb) <= 255 for rgb in rgba[5:-3].split(","))
    ids = []
    for node in _payloads(card):
        tag = node.get("tag")
        if tag is None:
            continue
        assert set(node) - {"tag"} <= COMPONENT_FIELDS[tag]
        if tag == "column":
            assert type(node["weight"]) is int and 1 <= node["weight"] <= 5
        if tag == "collapsible_panel":
            assert node["expanded"] is False
            assert set(node["header"]) <= {"title", "vertical_align", "padding", "icon",
                                          "icon_position", "icon_expanded_angle"}
            assert set(node["border"]) == {"color", "corner_radius"}
            ids.append(node["element_id"])
        if tag == "text_tag":
            assert node["color"] in {"green", "orange", "red", "neutral"}
            continue
        if tag in {"button", "select_static"}:
            if node.get("disabled"):
                assert "behaviors" not in node
            else:
                assert [item["type"] for item in node["behaviors"]] == ["callback"]
        for color in (node.get("color"), node.get("background_style"),
                      *re.findall(r"<font color='(cus-\d+)'>", node.get("content", ""))):
            if color is not None:
                assert color in colors or color == node.get("background_style") == "bg-white"
    assert len(ids) == len(set(ids)) and all(re.fullmatch(r"[a-zA-Z]\w{0,19}", key) for key in ids)


def _bar(payload):
    return next(item for item in _payloads(payload)
                if item.get("tag") == "column_set" and item.get("horizontal_spacing") == "0px")


def test_opportunity_native_shapes_and_verified_values():
    long_source = _illustration()
    long = _render_scenario(long_source)
    short = _render_scenario(_illustration("SHORT"))
    for card, token in ((long, "arrow-up_outlined"), (short, "arrow-down_outlined")):
        _assert_native(card)
        assert card["header"]["icon"]["token"] == token
        assert card["header"]["subtitle"]["content"] == "趋势回踩 · 日内 / 持仓上限 6h"
        assert card["header"]["text_tag_list"][0]["text"]["content"] == "行情侧达标"
        compact = _text(card, expanded=False)
        assert all(item in compact for item in ("模拟行情", "UTC+8", "到期", "持仓上限 6h"))
        assert all(item in compact for item in ("方向冲突", "TP1 目标价"))
        assert "止损/ATR" in _text(card)
        assert "演示口径" not in compact and "资金费计压力成本" not in compact
        assert not _buttons(card)
        controls = [item for item in _payloads(card) if item.get("tag") == "button"]
        assert [item["text"]["content"] for item in controls] == ["关注", "AI研判", "跳过", "深度研判"]
        assert all(item["disabled"] for item in controls)
        assert controls[1]["type"] == "primary_filled"
        tiles = {item["background_style"]: item for item in _payloads(card) if "background_style" in item}
        assert tiles[color_token("stop_bg")]["elements"][0]["icon"]["token"] == "safe-pass_outlined"
        assert tiles[color_token("gain_bg")]["elements"][0]["icon"]["token"] == "okr_outlined"
        assert color_token("warn_bg") in tiles
        assert [col["weight"] for col in _bar(card)["columns"]] == [5, 3, 2]
        assert all(label in compact for label in ("50%", "30%", "20%"))
        assert {"strategy_details", "exit_scenarios", "source_audit"} <= {
            item["element_id"] for item in _payloads(card) if "element_id" in item
        }
    assert "下行" in _text(long, expanded=False)
    plan = long_source["plan"]
    result = verify_exit_math(plan, "LONG", {r["label"]: D(r["exit_fraction"]) for r in plan["targets"]},
                              simulation=True)
    assert result.verified
    assert [row[1:] for row in result.targets] == [(D("1.25"), D("1.18")), (D("1.85"), D("1.78")),
                                                    (D("2.60"), D("2.53"))]
    assert [row[1:] for row in result.scenarios] == [(D(-1), D("-1.07")), (D(".125"), D(".055")),
                                                      (D(".98"), D(".91")), (D("1.70"), D("1.63"))]


@pytest.mark.parametrize("fractions", [
    (), (D("0.5"), None, D("0.5")), (D("0.5"), D("0.3"), D("0.19")),
    (D("0.50000000000000000000000000001"), D("0.5")),
    (D("0.7"), D("-0.1"), D("0.4")), (D("NaN"), D("0.5")),
])
def test_invalid_or_incomplete_allocations_remain_unavailable(fractions):
    assert "减仓分配未核实" in allocation_bar(fractions)[0]["content"]


def test_nonstandard_allocation_uses_exact_labels_and_discloses_width_approximation():
    for fractions, weights in (
        (("0.40", "0.40", "0.20"), [2, 2, 1]),
        (("0.625", "0.25", "0.125"), [5, 2, 1]),
        (("0.6175", "0.2825", "0.10"), None),
    ):
        source = _illustration()
        for target, fraction in zip(source["plan"]["targets"], fractions, strict=True):
            target["exit_fraction"] = fraction
        card = _render_scenario(source)
        _assert_native(card)
        bar = _bar(card)
        if weights is None:
            assert "TP1 61.75% · TP2 28.25% · TP3 10%（条宽近似）" in _text(card, expanded=False)
            assert bar["columns"][0]["weight"] > bar["columns"][2]["weight"]
            _export("premium_nonstandard.json", {"allocation_nonstandard": card})
        else:
            assert [column["weight"] for column in bar["columns"]] == weights
            assert "条宽近似" not in _text(card, expanded=False)


def test_dynamic_overview_controls_and_column_alignment(monkeypatch):
    main_cards = _overview_cards()
    overview = _overview(main_cards)
    expanded = (*overview.configured_symbols, "ADAUSDT", "DOGEUSDT", "XRPUSDT", "LTCUSDT",
                "TRXUSDT", "BNBUSDT", "AVAXUSDT", "ATOMUSDT", "SUIUSDT", "OPUSDT")
    monkeypatch.setattr("quant_agent_bridge.market_summary_view.SUPPORTED_SUMMARY_SYMBOLS", expanded)
    more = build_market_summary_view(configured_symbols=expanded, tick_ms=OVERVIEW, now_ms=OVERVIEW,
                                     cards=list(main_cards.values()), allow_synthetic=True)
    for view in (overview, more):
        selected = view.configured_symbols[-1]
        card = render_overview(view, selected=selected,
                               action=_bind("overview", overview_binding(view), selected))
        _assert_native(card)
        select, = (item for item in _payloads(card) if item.get("tag") == "select_static")
        assert [option["value"] for option in select["options"]] == list(view.configured_symbols)
        assert select["initial_option"] == selected
        assert not _buttons(card) and select["disabled"]
        live = render_overview(replace(view, evidence_lane="GENUINE"), selected=selected,
                               action=_bind("overview", overview_binding(view), selected))
        assert set(_buttons(live)) == {"select", "inspect", "market_ai", "refresh"}
        if len(view.configured_symbols) == 5:
            market_header = next(node for node in card["body"]["elements"] if "现价" in str(node) and node.get("tag") == "column_set")
            assert market_header["columns"][1]["elements"][0]["text_align"] == "right"
        else:
            market_header = next(node for node in card["body"]["elements"] if "现价 / 费率" in str(node))
            assert market_header["tag"] == "markdown" and "币种 / 状态" in market_header["content"]
        assert "现价覆盖 5/" in _text(card, expanded=False)
        assert sum("tag" in node for node in _payloads(card)) <= 200
    assert "ADA、DOGE、XRP" in _text(card, expanded=False)
    _export("premium_expanded.json", {"overview_15_symbols": card})


def test_guardian_tells_unknown_from_confirmed_critical_and_respects_privacy():
    locked, = PositionGuardian(universe_symbols=("BTCUSDT",)).evaluate(
        now_ms=OVERVIEW, account=None, positions=(), open_orders=None,
    ).alerts
    assert locked.reason_codes == ("ACCOUNT_UNAVAILABLE_LOCKED",)
    specimens = {
        "guardian_locked_critical": (locked, "账户数据不可用", "红"),
        "guardian_true_critical": (replace(
            locked, symbol="BTCUSDT", alert_type="MISSING_PROTECTIVE_STOP", protection_status="UNPROTECTED",
            reason_codes=("NO_EXCHANGE_PROTECTIVE_STOP_OBSERVED",), mark_price="73241.125", liquidation_price="41000",
            manual_plan_stop="70000",
        ), "未观测到保护性止损", "红"),
        "guardian_quote_stale_high": (replace(
            locked, severity="HIGH", symbol="BTCUSDT", reason_codes=("QUOTE_STALE",),
        ), "行情报价过期", "橙"),
        "guardian_account_stale_critical": (replace(
            locked, reason_codes=("ACCOUNT_STALE",),
        ), "账户快照过期", "红"),
        "guardian_venue_halt_critical": (replace(
            locked, reason_codes=("VENUE_HALTED",),
        ), "交易场所暂停", "红"),
        "guardian_order_visibility_warning": (replace(
            locked, alert_type="PROTECTION_UNKNOWN", severity="WARNING", protection_status="PROTECTION_UNKNOWN",
            symbol="BTCUSDT", reason_codes=("ALGO_ORDERS_UNAVAILABLE",),
        ), "保护状态待核", "黄"),
    }
    cases = {}
    for name, (alert, title, shade) in specimens.items():
        card = render_guardian_alert_card(alert, include_private_levels=False, native=True)
        _assert_native(card)
        assert card["header"]["template"] == {"红": "red", "橙": "orange", "黄": "yellow"}[shade]
        assert card["header"]["title"]["content"] == f"持仓守卫 · {title}"
        assert not _buttons(card)
        compact = _text(card, expanded=False)
        assert "UTC+8" in compact and "规则告警 · 只读 · 无 AI" in compact
        assert alert.alert_type not in compact and "73241" not in _text(card)
        cases[name] = card
    compact = _text(cases["guardian_locked_critical"], expanded=False)
    assert "紧急" in compact and "无法确认持仓与保护性订单" in compact
    assert "暂停" not in compact and "未观测到" not in compact
    assert "ACCOUNT\\_UNAVAILABLE\\_LOCKED" in _text(cases["guardian_locked_critical"])
    assert "73241.125" in _text(render_guardian_alert_card(specimens["guardian_true_critical"][0], native=True))
    _export("premium_guardian.json", cases)
