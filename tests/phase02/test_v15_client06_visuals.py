"""Offline native chart, causal history, and compact evidence regressions."""

import json
from dataclasses import replace
from decimal import Decimal as D
from itertools import pairwise
from types import SimpleNamespace

import pytest
from test_v15_client05_premium import _assert_native, _bar
from test_v15_client05_sol import (
    OVERVIEW,
    PLAN,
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

from quant_agent_bridge.client05_cards import render_inspection, render_overview
from quant_agent_bridge.client05_interaction import capture_latest
from quant_agent_bridge.client06_charts import price_levels, scenario_chart
from quant_agent_bridge.market_summary_view import SUMMARY_CADENCE_MS as FRAME
from quant_agent_bridge.market_summary_view import project_closed_price_history
from quant_agent_bridge.native_card_ui import allocation_bar
from quant_agent_bridge.unified_opportunity_view import build_unified_opportunity_view
from quant_core.model import Bar
from quant_core.radar_runtime import radar_state_path


def _panel(payload, key):
    return next(node for node in _payloads(payload) if node.get("element_id") == key)


def _charts(payload):
    return [node for node in _payloads(payload) if node.get("tag") == "chart"]


@pytest.mark.parametrize("direction, stop, targets", [
    ("LONG", -520, (650, 962, 1352)),
    ("SHORT", 520, (-650, -962, -1352)),
])
def test_price_geometry_axes_and_exact_prices(direction, stop, targets):
    card = _illustration(direction)
    view = build_unified_opportunity_view(card, now_ms=PLAN)
    levels, chart = price_levels(view)
    prices = [price for _, price, _ in levels]
    assert prices == sorted(prices)
    spec = chart["chart_spec"]
    assert spec["axes"][0]["type"] == "linear"
    values = {row["level"]: (D(str(row["value"])), row["role"]) for row in spec["data"]["values"]}
    assert values["参考价"] == (D(0), "neutral")
    assert values["止损"] == (D(stop), "risk")
    assert [values[f"TP{i}"] for i in range(1, 4)] == [(D(value), "reward") for value in targets]
    assert [values[label][0] for label, _, _ in levels] == [price - D(43500) for price in prices]
    assert values["入场上沿"][0] - values["入场下沿"][0] == D(view.entry_high) - D(view.entry_low)
    payload = _render_scenario(card)
    assert _charts(_panel(payload, "strategy_details")) == [chart]
    assert "价位距参考价" not in _text(payload, expanded=False)


def test_geometry_outside_mark_close_levels_and_invalid_or_unpublished_plan():
    source = _illustration()
    source["plan"].update(entry_low="43499.9999999", entry_high="43500.0000001")
    source["card_context"]["mark"]["values"]["markPrice"] = "45678"
    shown = _render_scenario(source)
    chart, = _charts(_panel(shown, "strategy_details"))
    rows = chart["chart_spec"]["data"]["values"]
    assert rows[-1] == {"level": "标记价", "value": 2178.0, "role": "mark"}
    assert chart["chart_spec"]["axes"][0]["max"] > 2178
    assert {"入场下沿", "参考价", "入场上沿"} <= {row["level"] for row in rows}
    assert "43499.9999999" in _text(shown) and "43500.0000001" in _text(shown)
    source["plan"]["hard_stop"] = "43501"
    invalid = _render_scenario(source)
    assert not _charts(invalid)
    assert "计划价位图暂不可用" in _text(invalid)
    source["plan"] = None
    source["market_status"] = "WATCH"
    assert not _charts(_render_scenario(source))
    assert "TP1" not in _text(_render_scenario(source), expanded=False)
    assert not _charts(_render_scenario(_illustration(), now=PLAN + FRAME))
    _export("client06_geometry.json", {"geometry_outside_close_levels": shown, "geometry_invalid": invalid})


def test_net_scenario_scale_and_zero():
    source = _illustration()
    shown = _render_scenario(source)
    chart, = _charts(_panel(shown, "exit_scenarios"))
    spec = chart["chart_spec"]
    assert [row["value"] for row in spec["data"]["values"]] == [-1.07, 0.055, 0.91, 1.63]
    assert [row["role"] for row in spec["data"]["values"]] == ["risk", "reward", "reward", "reward"]
    assert spec["axes"][0] == {
        "orient": "bottom", "type": "linear", "min": -1.63, "max": 1.63, "nice": False, "zero": True,
    }
    assert all(value in _text(shown) for value in ("+0.125", "+0.055", "+0.98", "+1.70", "+1.63"))
    assert scenario_chart([("closed", D(0), D(0))])["chart_spec"]["data"]["values"][0]["role"] == "neutral"
    source["plan"]["illustrative_cost_r"] = "0.08"  # contradicts published net target R
    assert _charts(_panel(shown, "source_audit")) == [chart]
    assert not any(node.get("element_id") == "exit_scenarios" for node in shown["body"]["elements"])
    assert "exit_scenarios" not in json.dumps(_render_scenario(source))
    source["plan"].pop("illustrative_cost_r")
    assert "exit_scenarios" not in json.dumps(_render_scenario(source))


def _bars(stamp):
    return tuple(Bar(
        stamp - (6 - index) * FRAME, stamp - (5 - index) * FRAME, D(43000),
        D(43500), D(42700), D(price), D(10),
        {"finality": "COMPLETE", "source_available_venue_ms": stamp},
    ) for index, price in enumerate(("43000.11", "43250", "42966.44", "43045", "43103", "43092.80")))


@pytest.mark.parametrize("problem", ["absent", "partial", "gap", "order", "duplicate", "late", "forming", "nan", "ohlc", "volume"])
def test_history_rejects_missing_or_uncertified_window(problem):
    bars = list(_bars(OVERVIEW))
    bad = {
        "absent": [],
        "partial": bars[1:],
        "gap": bars[:2] + bars[3:],
        "order": [bars[1], bars[0], *bars[2:]],
        "duplicate": [bars[0], *bars],
        "late": [*bars[:-1], replace(bars[-1], source={**bars[-1].source, "source_available_venue_ms": OVERVIEW + 1})],
        "forming": [*bars[:-1], replace(bars[-1], source={**bars[-1].source, "finality": "FORMING"})],
        "nan": [*bars[:-1], replace(bars[-1], close=D("NaN"))],
        "ohlc": [*bars[:-1], replace(bars[-1], close=D(42))],
        "volume": [*bars[:-1], replace(bars[-1], volume=D(-1))],
    }[problem]
    assert project_closed_price_history(bad, cutoff_ms=OVERVIEW, published_ms=OVERVIEW) is None


def test_inspection_history_causal_cut_and_source_agreement():
    card = _overview_cards()["BTCUSDT"]
    receipt = card["evaluation_receipt"]
    cut = receipt["bar_cutoff_venue_ms"]
    stamp = receipt["source_published_venue_ms"]
    bars = _bars(cut)
    future = replace(bars[-1], open_ms=cut, end_ms=cut + FRAME, close=D(999999))
    series = project_closed_price_history([*bars, future], cutoff_ms=cut, published_ms=cut + FRAME)
    assert series.points == tuple((bar.end_ms, bar.close) for bar in bars)
    view = build_unified_opportunity_view(card)
    binder = _bind("inspection", card["card_id"], card["symbol"])
    assert not _charts(render_inspection(view, card, history=series, action=binder))
    series = project_closed_price_history(bars, cutoff_ms=cut, published_ms=stamp)
    native = render_inspection(view, card, history=series, action=binder)
    visual, = _charts(_panel(native, "price_history"))
    points = visual["chart_spec"]["data"]["values"]
    assert [p["close"] for p in points] == [float(bar.close) for bar in bars]
    from quant_agent_bridge.client05_cards import _time

    assert [p["time"] for p in points] == [_time(bar.end_ms) for bar in bars]
    assert "模拟行情" in _text(native, expanded=False) and "4H 收盘价" not in _text(native, expanded=False)
    assert "成交K线" in _panel(native, "price_history")["elements"][0]["content"]
    assert not _buttons(native)
    live = render_inspection(replace(view, evidence_lane="GENUINE"), card, history=series, action=binder)
    assert set(_buttons(live)) == {"refresh", "inspection_ai", "overview"}
    _assert_native(native)
    missing = render_inspection(view, card, action=binder)
    assert not _charts(missing)
    assert "4H 收盘走势待补" in _text(missing)
    _export("client06_history.json", {"inspection_synthetic_history": native})


def test_capture_only_projects_bound_publication(tmp_path, monkeypatch):
    cards = _overview_cards(synthetic=False)
    receipt = cards["BTCUSDT"]["evaluation_receipt"]
    state = tmp_path / "state"
    radar = radar_state_path(state)
    radar.mkdir()
    (radar / "market_evidence.sqlite").touch()
    interaction = SimpleNamespace(facade=SimpleNamespace(state=state, latest_cards=lambda: list(cards.values())),
                                  market_context=lambda **kwargs: None)

    def read(symbol, *, scan):
        assert scan == receipt["source_scan_id"]
        return SimpleNamespace(
            source={"source_publication_sha256": receipt["source_publication_sha256"] if symbol != "ETHUSDT" else "e" * 64},
            cutoff_ms=receipt["bar_cutoff_venue_ms"],
            evaluated_ms=receipt["source_published_venue_ms"] - (1 if symbol == "LINKUSDT" else 0),
            bars={"4h": _bars(receipt["bar_cutoff_venue_ms"]) if symbol not in ("SOLUSDT", "HYPEUSDT") else ()},
        )

    monkeypatch.setattr("quant_agent_bridge.client05_interaction.CausalAdapter", lambda path: SimpleNamespace(read=read))
    captured = capture_latest(interaction)
    assert set(captured.history_by_symbol) == {"BTCUSDT"}
    assert captured.history_by_symbol["BTCUSDT"].points[-1][1] == D("43092.80")


def _luminance(rgba):
    rgb = [int(value) / 255 for value in rgba[5:-3].split(",")]
    linear = [value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4 for value in rgb]
    return sum(value * weight for value, weight in zip(linear, (0.2126, 0.7152, 0.0722), strict=True))


def test_allocation_palette_and_separate_complete_evidence():
    source = _illustration()
    source["plan"]["atr_4h"] = "1087.5800000012345678912345"
    native = _render_scenario(source)
    palette = native["config"]["style"]["color"]
    for theme in ("light_mode", "dark_mode"):
        fills = []
        for column in _bar(native)["columns"]:
            fill = palette[column["background_style"]][theme]
            token = column["elements"][0]["content"].split("'")[1]
            light, dark = sorted((_luminance(palette[token][theme]), _luminance(fill)), reverse=True)
            assert (light + 0.05) / (dark + 0.05) >= 4.5
            fills.append(_luminance(fill))
        assert fills[0] + 0.04 < fills[1] and fills[1] + 0.04 < fills[2]
    for invalid in ((D(".5"), D(0), D(".5")), (D(1), D("-.1"), D(".1"))):
        assert "减仓分配未核实" in allocation_bar(invalid)[0]["content"]
    audit = _panel(native, "source_audit")
    exact = _panel(audit, "source_evidence")
    full = exact["elements"][0]["content"]
    sha = source["evaluation_receipt"]["source_publication_sha256"]
    assert f"{sha[:8]}…{sha[-6:]}" in audit["elements"][0]["content"]
    assert sha not in audit["elements"][0]["content"] and sha in full
    assert "1087.5800000012345678912345" in full and "0.07R" in full
    assert source["card_id"] in full
    assert not audit["expanded"] and not exact["expanded"]


def test_overview_omits_uncovered_metric_columns_and_marks_partial():
    view = _overview(_overview_cards())
    native = render_overview(view)
    panel = _panel(native, "market_metrics")
    assert "4H ATR 0/5" in panel["elements"][0]["content"]
    assert all("4H ATR" not in str(row) for row in panel["elements"][1:])
    rows = (replace(view.rows[0], atr_4h="100"), *view.rows[1:])
    partial = _panel(render_overview(replace(view, rows=rows)), "market_metrics")
    assert "4H ATR 1/5" in partial["elements"][0]["content"]
    assert "4H ATR" in str(partial["elements"][1])
    assert "—" in str(partial)


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_v67_opportunity_merged_folds_and_annotated_history(direction, monkeypatch):
    from quant_agent_bridge.client05_cards import render_opportunity
    from quant_agent_bridge.market_summary_view import ClosedPriceHistory
    from quant_agent_bridge.native_card_ui import semantic_icon

    monkeypatch.setenv("QUANT_FEISHU_BRAIN_IMAGE_KEY", "img_v3_00000000000000000000000000000001")
    monkeypatch.setenv("QUANT_FEISHU_BRAIN_WHITE_IMAGE_KEY", "img_v3_00000000000000000000000000000002")
    card = _illustration(direction)
    view = build_unified_opportunity_view(card, now_ms=PLAN)
    cutoff = card["evaluation_receipt"]["bar_cutoff_venue_ms"]
    histories = {}
    for frame, width in (("4h", FRAME), ("1h", 3600000), ("15m", 900000)):
        end = cutoff - cutoff % width
        histories[frame] = ClosedPriceHistory(cutoff, view.source_as_of_ms, tuple(
            (end - width * (31 - i), D(43000 + i * 30)) for i in range(32)))
    native = render_opportunity(view, card, action=_bind("candidate", card["card_id"], card["symbol"]),
                                history=histories["4h"], history_frames=histories)
    _assert_native(native)
    folds = [n for n in native["body"]["elements"] if n["tag"] == "collapsible_panel"]
    assert [n["element_id"] for n in folds] == ["strategy_details", "source_audit"]
    spec, = [c["chart_spec"] for c in _charts(folds[0])]
    assert spec["type"] == "line" and len(spec["data"]["values"]) == 32
    shown = [line for line in spec["markLine"] if line["label"]["visible"]]
    assert shown
    assert len([line for line in shown if line["label"]["text"].startswith("入场")]) <= 1
    assert all(not line["label"]["visible"] for line in spec["markLine"]
               if line["label"]["text"].startswith(("入场下沿", "入场上沿")))
    target_prices = {target.label: float(target.price) for target in view.targets}
    for line in spec["markLine"]:
        name = line["label"]["text"].split()[0]
        if name in target_prices:
            assert line["y"] == target_prices[name]
    axis = spec["axes"][0]
    ordered = sorted(line["y"] for line in shown)
    assert all(b-a >= (axis["max"]-axis["min"])*.11-1e-9 for a,b in pairwise(ordered))
    values = {line["y"] for line in spec["markLine"]}
    assert float(view.hard_stop) in values
    assert all(float(t.price) in values for t in view.targets)
    assert spec["markArea"]["y"] == float(view.entry_low)
    assert spec["markArea"]["y1"] == float(view.entry_high)
    assert "入场带" in _text(native) and "分批止盈与减仓计划" not in _text(native)
    assert any(n.get("background_style") and "4H" in str(n)
               for n in _payloads(folds[0]) if n.get("tag") == "column")
    assert any(n.get("background_style") and "时点 OI" in str(n)
               for n in _payloads(folds[0]) if n.get("tag") == "column")
    for frame in ("1h", "15m"):
        plain = render_opportunity(view, card, action=_bind("candidate", card["card_id"], card["symbol"]),
                                  history=histories["4h"], history_frames=histories, history_tf=frame)
        plain_spec, = [c["chart_spec"] for c in _charts(_panel(plain, "strategy_details"))]
        assert "markLine" not in plain_spec and "markArea" not in plain_spec
        assert len(plain_spec["data"]["values"]) == 32
        assert plain_spec["data"]["values"][-1]["time"] == __import__(
            "quant_agent_bridge.client05_cards", fromlist=["_time"])._time(histories[frame].points[-1][0])
        assert "分批止盈与减仓计划" not in _text(plain)
    controls = {n["text"]["content"]: n for n in _payloads(native) if n.get("tag") == "button"}
    assert controls["AI研判"]["icon"] == semantic_icon("ai_white")
    assert controls["深度研判"]["icon"] == semantic_icon("ai")
    assert all(n["disabled"] for n in controls.values())
    assert "模拟行情" in _text(native)
    stale = render_opportunity(view, card, history=replace(histories["4h"], published_ms=view.source_as_of_ms-1))
    assert not any(c["chart_spec"]["type"] == "line" for c in _charts(stale))


def test_v67_inspection_first_screen_and_two_folds():
    card = _overview_cards()["BTCUSDT"]
    view = build_unified_opportunity_view(card)
    native = render_inspection(view, card, action=_bind("inspection", card["card_id"], card["symbol"]))
    _assert_native(native)
    folds = [n for n in native["body"]["elements"] if n["tag"] == "collapsible_panel"]
    assert len(folds) == 2
    assert "行情指标" not in _text(native, expanded=False)
    assert "策略覆盖" not in _text(native, expanded=False)
    assert "当前价格" in _text(native, expanded=False)


def test_v610_highlights_theme_and_trend_icon_contract(monkeypatch):
    from quant_agent_bridge import native_card_ui as ui
    from quant_agent_bridge import v6_visual_ui as v6
    monkeypatch.setenv("QUANT_FEISHU_TREND_LONG_IMAGE_KEY", "img_v3_00000000000000000000000000000011")
    monkeypatch.setenv("QUANT_FEISHU_TREND_SHORT_IMAGE_KEY", "img_v3_00000000000000000000000000000012")
    for role, icon in (("gain", "long"), ("stop", "short")):
        chip = v6.fact_chip("4H", "结构", role, icon=icon)
        assert chip["elements"][0]["icon"] == ui.semantic_icon(icon)
        assert chip["elements"][0]["icon"]["tag"] == "custom_icon"
        step = v6.timeframe_step("4H", "结构", None, role, icon)
        assert step["columns"][0]["elements"][0]["icon"]["tag"] == "custom_icon"
    assert ui._PALETTE["neutral"][1:] == ("rgba(246,248,250,1)", "rgba(45,47,51,1)")
    for role in ("primary", "secondary", "gain", "stop", "short", "warn", "ai"):
        for theme in (1, 2):
            a, b = sorted((_luminance(ui._PALETTE[role][theme]), _luminance(ui._PALETTE["neutral"][theme])))
            assert (b + .05) / (a + .05) >= 4.5


def test_v610_inspection_structure_only_on_main_surface():
    card = _overview_cards()["BTCUSDT"]
    view = build_unified_opportunity_view(card)
    native = render_inspection(view, card, action=_bind("inspection", card["card_id"], card["symbol"]))
    assert "多周期结构" in _text(native, expanded=False) or "周期结构待补" in _text(native, expanded=False)
    panel = next(n for n in native["body"]["elements"] if n.get("element_id") in ("price_history", "market_details"))
    text = "\n".join(n["content"] for n in _payloads(panel) if "content" in n)
    assert "多周期结构" not in text
    assert "已发布快照结构" not in text
