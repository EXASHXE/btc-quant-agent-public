"""Shared Feishu JSON 2.0 presentation for CLIENT-05 and Guardian."""

import os
import re
from decimal import Decimal
from fractions import Fraction
from itertools import product

from .feishu_card import _v4_collapsible, _v4_md, _v5_card

# Feishu card color enumeration: custom colors live under config.style.color.
_PALETTE = {
    "primary": ("cus-0", "rgba(52,91,145,1)", "rgba(163,199,248,1)"),
    "secondary": ("cus-1", "rgba(82,99,122,1)", "rgba(171,185,203,1)"),
    "neutral": ("cus-2", "rgba(239,244,250,1)", "rgba(39,49,61,1)"),
    "stop": ("cus-3", "rgba(180,35,56,1)", "rgba(248,113,113,1)"),
    "stop_bg": ("cus-4", "rgba(252,238,240,1)", "rgba(66,38,43,1)"),
    "gain": ("cus-5", "rgba(21,110,65,1)", "rgba(134,239,172,1)"),
    "gain_bg": ("cus-6", "rgba(234,246,237,1)", "rgba(28,56,44,1)"),
    "warn": ("cus-7", "rgba(138,91,19,1)", "rgba(234,182,109,1)"),
    "warn_bg": ("cus-8", "rgba(255,247,230,1)", "rgba(59,48,32,1)"),
    "ai": ("cus-9", "rgba(106,83,167,1)", "rgba(181,160,237,1)"),
    "slice_1": ("cus-10", "rgba(143,198,165,1)", "rgba(37,99,67,1)"),
    "slice_2": ("cus-11", "rgba(185,223,198,1)", "rgba(50,123,84,1)"),
    "slice_3": ("cus-12", "rgba(227,243,233,1)", "rgba(106,166,129,1)"),
    "bar_text": ("cus-13", "rgba(23,61,41,1)", "rgba(232,251,237,1)"),
    "bar_text_light_fill": ("cus-14", "rgba(23,61,41,1)", "rgba(16,39,25,1)"),
    "border": ("cus-15", "rgba(215,224,235,1)", "rgba(68,82,101,1)"),
}
_ACCENTS = {"stop": "stop_bg", "gain": "gain_bg", "warn": "warn_bg"}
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
    "market": "QUANT_FEISHU_CHART_CANDLESTICK_IMAGE_KEY",
    "activity": "QUANT_FEISHU_ACTIVITY_IMAGE_KEY",
}
# Feishu validates image existence and application ownership at delivery.
_IMAGE_KEY = re.compile(r"img_(?:v[0-9]+_)?[A-Za-z0-9][A-Za-z0-9_-]{23,127}")
_TAG_COLORS = {"gain": "green", "warn": "orange", "stop": "red", "secondary": "neutral"}


def color_token(role):
    return _PALETTE[role][0]


def colored(text, role):
    return f"<font color='{color_token(role)}'>{text}</font>"


def semantic_icon(name, role=None, *, custom=True):
    if custom and name in _IMAGE_ENV:
        keys = [os.getenv(setting, "") for setting in _IMAGE_ENV.values()]
        key = os.getenv(_IMAGE_ENV[name], "")
        if _IMAGE_KEY.fullmatch(key) and keys.count(key) == 1:
            return {"tag": "custom_icon", "img_key": key}
    icon = {"tag": "standard_icon", "token": _ICONS[name]}
    if role:
        icon["color"] = color_token(role)
    return icon


def trend_icon(direction, status):
    if status not in ("EXECUTABLE", "WATCH") or direction not in ("LONG", "SHORT"):
        return None
    return semantic_icon(direction.lower(), "gain" if direction == "LONG" else "stop")


def header(title, subtitle=None, *, template="blue", icon=None, status=None):
    result = {"template": template, "padding": "8px 12px",
              "title": {"tag": "plain_text", "content": title}}
    if subtitle:
        result["subtitle"] = {"tag": "plain_text", "content": subtitle}
    if icon:
        result["icon"] = semantic_icon(icon) if isinstance(icon, str) else icon
    if status:
        role, label = status
        result["text_tag_list"] = [
            {"tag": "text_tag", "text": {"tag": "plain_text", "content": label},
             "color": _TAG_COLORS[role]},
        ]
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
