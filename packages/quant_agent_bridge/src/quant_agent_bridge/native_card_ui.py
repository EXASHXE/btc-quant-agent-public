"""Shared Feishu JSON 2.0 presentation for CLIENT-05, V6 cards, and Guardian."""

import json
import os
import re
from decimal import Decimal
from fractions import Fraction
from itertools import product
from pathlib import Path

from .feishu_card import _v4_collapsible, _v4_md, _v5_card

# Feishu card color enumeration: custom colors live under config.style.color.
# Calm, restrained semantic palette with neutral surfaces by default and >=4.5:1
# WCAG AA contrast verified across both light and dark modes.
_PALETTE = {
    "primary": ("cus-0", "rgba(57,83,116,1)", "rgba(177,197,223,1)"),
    "secondary": ("cus-1", "rgba(90,103,118,1)", "rgba(174,184,198,1)"),
    "neutral": ("cus-2", "rgba(246,248,250,1)", "rgba(45,47,51,1)"),
    "stop": ("cus-3", "rgba(164,56,65,1)", "rgba(239,155,160,1)"),
    "stop_bg": ("cus-4", "rgba(250,241,242,1)", "rgba(53,39,43,1)"),
    "gain": ("cus-5", "rgba(38,108,76,1)", "rgba(156,216,183,1)"),
    "gain_bg": ("cus-6", "rgba(240,247,243,1)", "rgba(34,48,42,1)"),
    "warn": ("cus-7", "rgba(128,90,43,1)", "rgba(222,193,146,1)"),
    "warn_bg": ("cus-8", "rgba(250,247,239,1)", "rgba(48,43,36,1)"),
    "ai": ("cus-9", "rgba(104,85,145,1)", "rgba(201,183,232,1)"),
    "slice_1": ("cus-10", "rgba(143,198,165,1)", "rgba(37,99,67,1)"),
    "slice_2": ("cus-11", "rgba(185,223,198,1)", "rgba(50,123,84,1)"),
    "slice_3": ("cus-12", "rgba(227,243,233,1)", "rgba(106,166,129,1)"),
    "bar_text": ("cus-13", "rgba(23,61,41,1)", "rgba(232,251,237,1)"),
    "bar_text_light_fill": ("cus-14", "rgba(23,61,41,1)", "rgba(16,39,25,1)"),
    "border": ("cus-15", "rgba(230,234,240,1)", "rgba(56,63,73,1)"),
    "short": ("cus-16", "rgba(163,65,60,1)", "rgba(232,162,155,1)"),
    "short_bg": ("cus-17", "rgba(250,240,239,1)", "rgba(56,40,41,1)"),
}
_ACCENTS = {"stop": "stop_bg", "gain": "gain_bg", "warn": "warn_bg", "short": "short_bg"}
_ICONS = {
    "long": "arrow-up_outlined",
    "short": "arrow-down_outlined",
    "guard": "safe-pass_outlined",
    "target": "okr_outlined",
    "allocation": "proportion_outlined",
    "market": "insert-chart_outlined",
    "structure": "outline_outlined",
    "audit": "list-check_outlined",
    "ai": "robot_outlined",
    "ai_white": "robot_outlined",
    "inspect": "card-search_outlined",
    "watch": "preview_outlined",
    "activity": "signal_outlined",
    "track": "collection_outlined",
    "refresh": "refresh_outlined",
}
_IMAGE_ENV = {
    "long": "QUANT_FEISHU_TREND_LONG_IMAGE_KEY",
    "short": "QUANT_FEISHU_TREND_SHORT_IMAGE_KEY",
    "ai": "QUANT_FEISHU_BRAIN_IMAGE_KEY",
    "ai_white": "QUANT_FEISHU_BRAIN_WHITE_IMAGE_KEY",
    "market": "QUANT_FEISHU_CHART_CANDLESTICK_IMAGE_KEY",
    "activity": "QUANT_FEISHU_ACTIVITY_IMAGE_KEY",
}
ICON_REGISTRY_ENV = "QUANT_FEISHU_ICON_REGISTRY_PATH"
ICON_ASSET_MANIFEST = {
    "long": {
        "env": _IMAGE_ENV["long"],
        "png": "resources/financial_trend/long.png",
        "svg": "resources/financial_trend/long.svg",
        "fallback_standard_icon": _ICONS["long"],
    },
    "short": {
        "env": _IMAGE_ENV["short"],
        "png": "resources/financial_trend/short.png",
        "svg": "resources/financial_trend/short.svg",
        "fallback_standard_icon": _ICONS["short"],
    },
    "ai": {
        "env": _IMAGE_ENV["ai"],
        "png": "resources/financial_trend/brain.png",
        "svg": "resources/financial_trend/brain.svg",
        "fallback_standard_icon": _ICONS["ai"],
    },
    "market": {
        "env": _IMAGE_ENV["market"],
        "png": "resources/financial_trend/chart-candlestick.png",
        "svg": "resources/financial_trend/chart-candlestick.svg",
        "fallback_standard_icon": _ICONS["market"],
    },
    "activity": {
        "env": _IMAGE_ENV["activity"],
        "png": "resources/financial_trend/activity.png",
        "svg": "resources/financial_trend/activity.svg",
        "fallback_standard_icon": _ICONS["activity"],
    },
}
INSPECTION_ICON_ASSET_MANIFEST = {
    "ai_white": {
        "env": _IMAGE_ENV["ai_white"],
        "png": "resources/financial_trend/brain-white.png",
        "svg": "resources/financial_trend/brain-white.svg",
        "fallback_standard_icon": _ICONS["ai_white"],
    },
}
# Feishu validates image existence and application ownership at delivery.
_IMAGE_KEY = re.compile(r"img_(?:v[0-9]+_)?[A-Za-z0-9][A-Za-z0-9_-]{23,127}")
_TAG_COLORS = {"gain": "green", "warn": "orange", "stop": "red", "short": "red", "secondary": "neutral"}


def _registry_keys() -> dict[str, str]:
    """Read optional local custom-icon img_key registry file; fail closed to empty."""
    raw_path = os.getenv(ICON_REGISTRY_ENV, "").strip()
    if not raw_path:
        return {}
    try:
        data = json.loads(Path(raw_path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    entries = data.get("icons") if isinstance(data.get("icons"), dict) else data
    resolved: dict[str, str] = {}
    for name in _IMAGE_ENV:
        value = entries.get(name)
        if isinstance(value, dict):
            value = value.get("img_key")
        if isinstance(value, str):
            resolved[name] = value
    return resolved


def _resolved_icon_keys() -> tuple[dict[str, str], dict[str, str]]:
    """Resolve optional per-role custom img_keys (env overrides registry file)."""
    file_keys = _registry_keys()
    keys: dict[str, str] = {}
    sources: dict[str, str] = {}
    for name, env_name in _IMAGE_ENV.items():
        env_val = os.getenv(env_name)
        if env_val is not None:
            keys[name] = env_val
            sources[name] = "env" if env_val else "fallback"
        elif name in file_keys:
            keys[name] = file_keys[name]
            sources[name] = "registry"
        else:
            keys[name] = ""
            sources[name] = "fallback"
    return keys, sources


def icon_registry_status() -> dict[str, dict[str, object]]:
    """Report non-secret binding status for each custom icon role."""
    keys, sources = _resolved_icon_keys()
    all_values = list(keys.values())
    status: dict[str, dict[str, object]] = {}
    for name, meta in (ICON_ASSET_MANIFEST | INSPECTION_ICON_ASSET_MANIFEST).items():
        key = keys[name]
        bound = bool(_IMAGE_KEY.fullmatch(key) and all_values.count(key) == 1)
        status[name] = {
            "mode": "CUSTOM_KEY_BOUND" if bound else "NATIVE_STANDARD_FALLBACK",
            "source": sources[name] if bound else "fallback",
            "env": meta["env"],
            "png": meta["png"],
            "svg": meta["svg"],
            "fallback_standard_icon": meta["fallback_standard_icon"],
        }
    return status


def color_token(role):
    return _PALETTE[role][0]


def colored(text, role):
    return f"<font color='{color_token(role)}'>{text}</font>"


def semantic_icon(name, role=None, *, custom=True):
    if custom and name in _IMAGE_ENV:
        keys, _ = _resolved_icon_keys()
        key = keys[name]
        if _IMAGE_KEY.fullmatch(key) and list(keys.values()).count(key) == 1:
            return {"tag": "custom_icon", "img_key": key}
    icon = {"tag": "standard_icon", "token": _ICONS[name]}
    if role:
        icon["color"] = color_token(role)
    return icon


def trend_icon(direction, status):
    if status not in ("EXECUTABLE", "WATCH") or direction not in ("LONG", "SHORT"):
        return None
    return semantic_icon(direction.lower(), "gain" if direction == "LONG" else "short")


def header(title, subtitle=None, *, template="blue", icon=None, status=None, tags=()):
    result = {"template": template, "padding": "8px 12px",
              "title": {"tag": "plain_text", "content": title}}
    if subtitle:
        result["subtitle"] = {"tag": "plain_text", "content": subtitle}
    if icon:
        result["icon"] = semantic_icon(icon) if isinstance(icon, str) else icon
    tag_items = []
    if status:
        role, label = status
        tag_items.append(
            {"tag": "text_tag", "text": {"tag": "plain_text", "content": label},
             "color": _TAG_COLORS[role]}
        )
    for role, label in tags:
        if role not in _TAG_COLORS or not isinstance(label, str) or not label:
            raise ValueError("invalid native header tag")
        tag_items.append(
            {"tag": "text_tag", "text": {"tag": "plain_text", "content": label},
             "color": _TAG_COLORS[role]}
        )
    if tag_items:
        result["text_tag_list"] = tag_items
    return result


def _used_colors(node, used):
    if isinstance(node, dict):
        for field in ("color", "background_style"):
            value = node.get(field)
            if isinstance(value, str) and value.startswith("cus-"):
                used.add(value)
        if isinstance(content := node.get("content"), str):
            used.update(re.findall(r"<font color='(cus-\d+)'>", content))
        for key, value in node.items():
            if key != "behaviors":
                _used_colors(value, used)
    elif isinstance(node, list):
        for value in node:
            _used_colors(value, used)


def native_card(title, elements):
    card = _v5_card(title, elements)
    used = set()
    _used_colors(card, used)
    card["config"]["style"] = {"color": {
        token: {"light_mode": light, "dark_mode": dark}
        for token, light, dark in _PALETTE.values() if token in used
    }}
    return card


def caption(text, *, icon=None, role=None):
    item = {"tag": "markdown", "content": text, "text_size": "notation"}
    if icon:
        item["icon"] = semantic_icon(icon, role)
    return item


def plain_caption(text, *, icon=None, role=None):
    item = {"tag": "div", "text": {"tag": "plain_text", "content": text}, "text_size": "notation"}
    if icon:
        item["icon"] = semantic_icon(icon, role)
    return item


def section_header(title, icon, role="primary"):
    item = _v4_md(colored(f"**{title}**", role))
    item["icon"] = semantic_icon(icon, role)
    return item


def row(*cells, weights=None, align=()):
    columns = [
        {"tag": "column", "width": "weighted", "weight": weight, "elements": [caption(text)]}
        for text, weight in zip(cells, weights or (1,) * len(cells), strict=True)
    ]
    for index in align:
        columns[index]["elements"][0]["text_align"] = "right"
    return {"tag": "column_set", "flex_mode": "none", "horizontal_spacing": "6px", "columns": columns}


def metric_tile(label, value, role="primary", *, icon=None, value_size="heading-2", detail=None):
    column = {
        "tag": "column", "width": "weighted", "weight": 1, "vertical_align": "top",
        "background_style": color_token(_ACCENTS.get(role, "neutral")),
        "padding": "5px 7px", "vertical_spacing": "0px",
        "elements": [
            caption(colored(label, role), icon=icon, role=role),
            _v4_md(colored(f"**{value}**", role), text_size=value_size),
        ],
    }
    if detail:
        column["elements"].append(caption(colored(detail, "secondary")))
    return column


def metric_tiles(*columns):
    return {"tag": "column_set", "flex_mode": "none", "horizontal_spacing": "4px", "columns": list(columns)}


def callout(text, role, *, icon=None):
    return metric_tiles({
        "tag": "column", "width": "weighted", "weight": 1,
        "background_style": color_token(_ACCENTS[role]), "padding": "5px 7px",
        "elements": [caption(colored(text, role), icon=icon, role=role)],
    })


def divider():
    return {"tag": "hr", "margin": "0px"}


def compact_market_table(headings, rows, *, weights, align=(), separators=False):
    yield row(*(colored(f"**{title}**", "secondary") for title in headings), weights=weights, align=align)
    for index, cells in enumerate(rows):
        if separators or index == 0:
            yield divider()
        yield row(*cells, weights=weights, align=align)


def panel(title, key, *elements, icon):
    # Feishu's fold header has one icon slot. Keep the disclosure chevron and
    # give the expanded section a native semantic prefix on its first line.
    first = dict(elements[0], icon=semantic_icon(icon, "secondary")) if elements[0]["tag"] == "markdown" else None
    content = [first, *elements[1:]] if first is not None else [*elements]
    result = _v4_collapsible(title, content, element_id=key)
    result["padding"] = "4px 6px 4px 6px"
    result["header"]["padding"] = "2px 0px 2px 4px"
    result["vertical_spacing"] = "4px"
    result["border"]["color"] = color_token("border")
    return result


def fraction_label(value):
    percent = format(value, "%").removesuffix("%")
    return (percent.rstrip("0").rstrip(".") if "." in percent else percent) + "%"


def allocation_bar(fractions):
    if not 1 <= len(fractions) <= 3 or any(
        not isinstance(value, Decimal) or not value.is_finite() or not 0 < value <= 1
        or value.adjusted() < -70 for value in fractions
    ):
        return [caption(colored("减仓分配未核实", "warn"))]
    exact = tuple(Fraction(value) for value in fractions)
    if sum(exact) != 1:
        return [caption(colored("减仓分配未核实", "warn"))]

    def error(weights):
        return sum((Fraction(weight, sum(weights)) - value) ** 2 for weight, value in zip(weights, exact, strict=True))

    # Only integers 1–5 are supported. Minimize width error without reversing
    # segment order by size or changing the published fractions.
    weights = min(product(range(1, 6), repeat=len(exact)), key=error)
    approximate = error(weights) != 0
    labels = [fraction_label(value) for value in fractions]
    bar = row(*(colored("　" if approximate else f"**{label}**",
                        "bar_text_light_fill" if index == 3 else "bar_text")
                for index, label in enumerate(labels, 1)), weights=weights)
    bar["horizontal_spacing"] = "0px"
    for index, column in enumerate(bar["columns"], 1):
        column.update(background_style=color_token(f"slice_{index}"), padding="2px 0px 2px 0px")
        column["elements"][0]["text_align"] = "center"
    if approximate:
        legend = " · ".join(f"TP{index} {label}" for index, label in enumerate(labels, 1))
        return [bar, caption(colored(f"{legend}（条宽近似）", "secondary"))]
    return [bar]
