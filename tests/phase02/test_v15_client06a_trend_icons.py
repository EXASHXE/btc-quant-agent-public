"""Offline validation of the financial direction assets and native presentation."""

import hashlib
import struct
import xml.etree.ElementTree as ET
import zlib
from copy import deepcopy
from dataclasses import replace
from importlib.resources import files

import pytest
from test_v15_client05_premium import _assert_native
from test_v15_client05_sol import (
    NOW,
    PLAN,
    _bind,
    _export,
    _illustration,
    _overview,
    _overview_cards,
    _payloads,
    _verified_advisory,
    _watch_card_unestablished_tp1,
)

from quant_agent_bridge.client05_cards import render_opportunity, render_overview
from quant_agent_bridge.client05_interaction import overview_binding
from quant_agent_bridge.feishu_card import render_opportunity_candidate
from quant_agent_bridge.native_card_ui import trend_icon
from quant_agent_bridge.unified_opportunity_view import build_unified_opportunity_view

ASSETS = files("quant_agent_bridge").joinpath("resources").joinpath("financial_trend")
LONG_ENV = "QUANT_FEISHU_TREND_LONG_IMAGE_KEY"
SHORT_ENV = "QUANT_FEISHU_TREND_SHORT_IMAGE_KEY"
# Synthetic keys for NON_SENDABLE fixtures only.
LONG_KEY = "img_v2_00000000-0000-4000-8000-000000000001"
SHORT_KEY = "img_v2_00000000-0000-4000-8000-000000000002"
NATIVE_SURFACES = ("FFFFFF", "1A1A1A")  # Feishu bg-white, light and dark.


def _luminance(color):
    values = [channel / 255 for channel in bytes.fromhex(color)]
    linear = [value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4 for value in values]
    return sum(value * weight for value, weight in zip(linear, (0.2126, 0.7152, 0.0722), strict=True))


def test_editable_geometry_raster_transparency_identity_and_native_surface_contrast():
    names = ("long", "short")
    colors = ("278450", "C64957")
    hashes = (
        "731583d41e795a3dbee72e03980d2f573f8ed5efecde65ee7f808f82c2337c08",
        "2c029eff58e1bf145bd64cc7357af3f6d627e09ccfc3195b054da50600b3787f",
    )
    long_points = [["3,17", "9,11", "13,15", "21,7"], ["15,7", "21,7", "21,13"]]
    short_points = [
        [f"{x},{24 - int(y)}" for x, y in (point.split(",") for point in line)]
        for line in long_points
    ]
    masks = []
    for name, points, color, digest in zip(names, (long_points, short_points), colors, hashes, strict=True):
        svg = ET.fromstring(ASSETS.joinpath(f"{name}.svg").read_bytes())
        assert svg.attrib == {
            "viewBox": "0 0 24 24", "fill": "none", "stroke": f"#{color}", "stroke-width": "2",
            "stroke-linecap": "round", "stroke-linejoin": "round",
        }
        assert all(line.tag == "{http://www.w3.org/2000/svg}polyline" for line in svg)
        assert [line.attrib["points"].split() for line in svg] == points
        png = ASSETS.joinpath(f"{name}.png").read_bytes()
        assert hashlib.sha256(png).hexdigest() == digest
        assert png[:8] == b"\x89PNG\r\n\x1a\n" and png[12:16] == b"IHDR"
        assert struct.unpack(">IIBBBBB", png[16:29]) == (96, 96, 8, 6, 0, 0, 0)
        size, tag = struct.unpack(">I4s", png[33:41])
        assert tag == b"IDAT"
        pixels = zlib.decompress(png[41:41 + size])
        stride = 96 * 4 + 1
        rows = [pixels[offset:offset + stride] for offset in range(0, len(pixels), stride)]
        assert len(rows) == 96 and all(len(row) == stride and row[0] == 0 for row in rows)
        mask = [row[4::4] for row in rows]
        assert all(not any(mask[index]) for index in (0, 95))
        assert all(row[0] == row[-1] == 0 for row in mask)
        assert any(0 < alpha < 255 for row in mask for alpha in row)
        opaque_colors = {row[i:i + 3] for row in rows for i in range(1, stride, 4) if row[i + 3] == 255}
        assert opaque_colors == {bytes.fromhex(color)}
        masks.append(mask)
        for surface in NATIVE_SURFACES:
            dark, light = sorted((_luminance(color), _luminance(surface)))
            assert (light + 0.05) / (dark + 0.05) >= 3.5
    assert masks[0] == masks[1][::-1]


@pytest.fixture
def resources(monkeypatch):
    monkeypatch.setenv(LONG_ENV, LONG_KEY)
    monkeypatch.setenv(SHORT_ENV, SHORT_KEY)


def _custom_icons(payload):
    return [node for node in _payloads(payload) if node.get("tag") == "custom_icon"]


def _assert_published_structure_icons(card):
    # Market structure and opportunity direction are distinct: a directional
    # 4H fact may remain visible even without an actionable opportunity.
    attached = []
    for node in _payloads(card["body"]):
        icon = node.get("icon", {})
        if icon.get("tag") == "custom_icon":
            content = node.get("content", "")
            assert "4H" in content
            expected = SHORT_KEY if "下行" in content else LONG_KEY if "上行" in content else None
            assert expected is not None and icon["img_key"] == expected
            attached.append(icon)
    assert _custom_icons(card["body"]) == attached


def _assert_direction_header(card, label, key):
    assert card["header"]["title"]["content"] and not card["header"]["title"]["content"].endswith(f" {label}")
    tags = card["header"]["text_tag_list"]
    assert label in [item["text"]["content"] for item in tags]
    assert card["header"]["icon"] == {"tag": "custom_icon", "img_key": key}
    _assert_published_structure_icons(card)
    assert not any(node.get("background_style") == "bg-white" for node in _payloads(card))
    assert not any(node.get("content") == f"**{label}**" for node in _payloads(card))
    _assert_native(card)


def test_actual_renderer_long_short_watch_and_overview(resources):
    cases = {}
    for direction, label, key in (("LONG", "做多", LONG_KEY), ("SHORT", "做空", SHORT_KEY)):
        source = _illustration(direction)
        original = deepcopy(source)
        composed = render_opportunity_candidate(source, client05=True, now_ms=PLAN)
        view = composed["view"]
        _assert_direction_header(composed["card_unified"], label, key)
        case = render_opportunity(view, source, action=_bind("candidate", source["card_id"], source["symbol"]))
        _assert_direction_header(case, label, key)
        assert source == original and view.direction == direction
        cases[f"{direction.lower()}_qualified_simulation"] = case

    source, context = _watch_card_unestablished_tp1("SOLUSDT")
    event, advisory = _verified_advisory(source, context)
    view = build_unified_opportunity_view(source, market_context=context, event=event, advisory=advisory, now_ms=NOW)
    view = replace(view, evidence_lane="SYNTHETIC")
    assert view.market_status == "WATCH" and view.direction == "SHORT"
    cases["pre_trigger_watch"] = render_opportunity(
        view, source, action=_bind("candidate", source["card_id"], source["symbol"]), ai_state="NO_EVENT",
    )
    _assert_direction_header(cases["pre_trigger_watch"], "做空", SHORT_KEY)

    market = _overview_cards(mixed=True)
    directions = {"BTCUSDT": "LONG", "ETHUSDT": "SHORT", "SOLUSDT": "LONG", "LINKUSDT": "SHORT"}
    for symbol, direction in directions.items():
        market[symbol]["episode"] = {"direction": direction}
    overview = _overview(market, mixed=True)
    rendered = render_overview(overview, action=_bind("overview", overview_binding(overview), "BTCUSDT"))
    rows = {row.symbol: row for row in overview.rows}
    assert {symbol: rows[symbol].direction for symbol in directions} == directions
    assert _custom_icons(rendered) == [{"tag": "custom_icon", "img_key": key} for key in (SHORT_KEY, LONG_KEY)]
    for row in rendered["body"]["elements"]:
        if row["tag"] == "column_set":
            for index, col in enumerate(row["columns"]):
                for node in col["elements"]:
                    if node.get("icon", {}).get("tag") == "custom_icon":
                        assert index == 0 and node["content"].startswith(("**ETH**", "**SOL**"))
    assert "bg-white" not in str(rendered)
    _assert_native(rendered)
    cases["overview_directional"] = rendered
    _export("client06a_custom_NON_SENDABLE.json", cases)


def test_overview_hype_direction_has_wider_symbol_column(resources):
    market = _overview_cards(mixed=True)
    overview = _overview(market, mixed=True)
    rows = tuple(replace(row, disposition="WATCH", direction="SHORT") if row.symbol == "HYPEUSDT"
                 else row for row in overview.rows)
    rendered = render_overview(replace(overview, rows=rows))
    for node in rendered["body"]["elements"]:
        if node.get("tag") != "column_set":
            continue
        columns = node["columns"]
        if len(columns) == 3 and columns[0]["elements"][0].get("content") == "**HYPE** 做空":
            assert [column["weight"] for column in columns] == [5, 4, 4]
            assert columns[0]["elements"][0]["icon"] == {"tag": "custom_icon", "img_key": SHORT_KEY}
            break
    else:
        pytest.fail("HYPE directional overview row missing")


def test_hype_short_header_keeps_direction_in_native_tag(resources):
    source = _illustration("SHORT")
    source["symbol"] = "HYPEUSDT"
    view = build_unified_opportunity_view(source, now_ms=PLAN)
    card = render_opportunity(view, source)

    assert view.symbol == "HYPEUSDT"
    assert card["header"]["title"]["content"] == "HYPEUSDT"
    assert "做空" in [item["text"]["content"] for item in card["header"]["text_tag_list"]]
    assert card["header"]["icon"] == {"tag": "custom_icon", "img_key": SHORT_KEY}


@pytest.mark.parametrize(("status", "direction"), [
    ("NO_SETUP", "LONG"), ("INVALID", "SHORT"), ("SOURCE_BLOCKED", "LONG"),
    ("EXECUTABLE", None), ("WATCH", "NEUTRAL"), ("EXPIRED", "LONG"),
])
def test_no_icon_for_neutral_or_inactive_direction(resources, status, direction):
    source = _illustration()
    terminal = status in ("INVALID", "SOURCE_BLOCKED", "EXPIRED")
    view = replace(build_unified_opportunity_view(source, now_ms=PLAN),
                   market_status="WATCH" if status == "EXPIRED" else status,
                   direction=direction, is_terminal=terminal, is_expired=status == "EXPIRED")
    card = render_opportunity(view, source)
    assert view.direction == direction
    assert "icon" not in card["header"]
    _assert_published_structure_icons(card)


@pytest.mark.parametrize("bad_key", ["", "img_v2_xxx", "https://example.test/trend.png", "data:image/png;base64,a",
                                    f" {LONG_KEY}", f"{LONG_KEY}/x", f"{LONG_KEY}\n", "img_" + "A" * 200])
def test_unprovisioned_or_malformed_resource_uses_legacy_opportunity_arrow(monkeypatch, bad_key):
    monkeypatch.delenv(SHORT_ENV, raising=False)
    if bad_key:
        monkeypatch.setenv(LONG_ENV, bad_key)
    else:
        monkeypatch.delenv(LONG_ENV, raising=False)
    source = _illustration()
    card = render_opportunity(build_unified_opportunity_view(source, now_ms=PLAN), source)
    assert not _custom_icons(card)
    assert card["header"]["icon"] == {"tag": "standard_icon", "token": "arrow-up_outlined", "color": "cus-5"}


def test_resource_mapping_is_independent_and_rejects_duplicate_keys(monkeypatch, resources):
    assert trend_icon("LONG", "EXECUTABLE") == trend_icon("LONG", "WATCH") == {
        "tag": "custom_icon", "img_key": LONG_KEY,
    }
    assert trend_icon("SHORT", "WATCH") == {"tag": "custom_icon", "img_key": SHORT_KEY}
    monkeypatch.delenv(LONG_ENV)
    assert trend_icon("LONG", "WATCH")["token"] == "arrow-up_outlined"
    assert trend_icon("SHORT", "WATCH") == {"tag": "custom_icon", "img_key": SHORT_KEY}
    monkeypatch.setenv(LONG_ENV, SHORT_KEY)
    assert trend_icon("LONG", "EXECUTABLE")["token"] == "arrow-up_outlined"
    assert trend_icon("SHORT", "WATCH")["token"] == "arrow-down_outlined"
