"""V6 Adaptive Decision Terminal visual primitives for Feishu Card JSON 2.0.

This module is presentation-only: it consumes already-projected facts and never
changes strategy qualification, market evidence, account state, or action policy.
"""
from __future__ import annotations

from copy import deepcopy

from . import native_card_ui as ui
from .feishu_card import _v4_md


def header(title: str, subtitle: str | None = None, *, icon: str = "market",
           status: tuple[str, str] | None = None, template: str = "blue") -> dict:
    result = ui.header(title, subtitle, template=template, icon=icon, status=status)
    result.pop("padding", None)
    return result


def card(title: dict, elements: list[dict]) -> dict:
    """Create the V6 spacing and color shell around native, schema-validated elements."""
    result = ui.native_card(title, elements)
    result["body"]["vertical_spacing"] = "8px"
    return finalize_native_card(result)


def finalize_native_card(card: dict) -> dict:
    """Finalize V6 payloads using the padding fallback proven in native preflight.

    Keep column spacing and financial content intact. Re-register semantic
    colors after any decoration so send and callback payloads share one policy.
    """
    result = deepcopy(card)
    result["header"].pop("padding", None)
    result["body"]["padding"] = "10px 14px 10px 14px"

    def visit(node):
        if isinstance(node, dict):
            if node.get("tag") == "collapsible_panel":
                node.pop("padding", None)
                if isinstance(node.get("header"), dict):
                    node["header"].pop("padding", None)
            for key, value in node.items():
                if key != "behaviors":
                    visit(value)
        elif isinstance(node, list):
            for value in node:
                visit(value)

    visit(result)
    used = set()
    ui._used_colors(result, used)
    palette = result.setdefault("config", {}).setdefault("style", {}).setdefault("color", {})
    for token, light, dark in ui._PALETTE.values():
        if token in used:
            palette[token] = {"light_mode": light, "dark_mode": dark}
    return result


def section(title: str, icon: str, role: str = "primary") -> dict:
    return {
        "tag": "div",
        "text": {"tag": "plain_text", "content": title},
        "text_size": "normal",
        "icon": ui.semantic_icon(icon, role),
    }


def caption(text: str, *, icon: str | None = None, role: str | None = None) -> dict:
    item = ui.caption(text)
    if icon:
        item["icon"] = ui.semantic_icon(icon, role)
    return item


def metric(label: str, value: str | int, role: str = "primary", *,
           icon: str | None = None, detail: str | None = None,
           value_size: str = "heading-2") -> dict:
    accent = ui._ACCENTS.get(role, "neutral")
    label_item = {
        "tag": "div",
        "text": {"tag": "plain_text", "content": label},
        "text_size": "notation",
    }
    if icon:
        label_item["icon"] = ui.semantic_icon(icon, role, custom=False)
    column = {
        "tag": "column",
        "width": "weighted",
        "weight": 1,
        "vertical_align": "top",
        "background_style": ui.color_token(accent),
        "padding": "7px 8px",
        "vertical_spacing": "4px",
        "elements": [
            label_item,
            _v4_md(ui.colored(f"**{value}**", role), text_size=value_size),
        ],
    }
    if detail:
        column["elements"].append(caption(ui.colored(detail, "secondary")))
    return column


def compact_metric(label: str, value: str | int, role: str = "primary", *,
                   detail: str | None = None) -> dict:
    """Low-payload KPI tile for dense market overview rows."""
    lines = [label, str(value)]
    if detail:
        lines.append(detail)
    return {
        "tag": "column",
        "width": "weighted",
        "weight": 1,
        "vertical_align": "center",
        "background_style": ui.color_token(ui._ACCENTS.get(role, "neutral")),
        "padding": "6px 6px",
        "elements": [{
            "tag": "div",
            "text": {"tag": "plain_text", "content": "\n".join(lines)},
            "text_size": "notation",
        }],
    }


def metrics(*tiles: dict) -> dict:
    return ui.metric_tiles(*tiles)


def callout(text: str, role: str = "warn", *, icon: str | None = None) -> dict:
    if role in ui._ACCENTS:
        return ui.callout(text, role, icon=icon)
    # Callout content can carry Markdown and semantic font tokens in every role.
    label = _v4_md(text, text_size="notation")
    if icon:
        label["icon"] = ui.semantic_icon(icon, role, custom=False)
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "0px",
        "columns": [{
            "tag": "column",
            "width": "weighted",
            "weight": 1,
            "vertical_align": "center",
            "background_style": ui.color_token("neutral"),
            "padding": "7px 9px",
            "elements": [label],
        }],
    }


def divider() -> dict:
    return ui.divider()


def panel(title: str, key: str, *elements: dict, icon: str) -> dict:
    if not elements:
        elements = (caption("当前没有额外明细"),)
    return ui.panel(title, key, *elements, icon=icon)


def market_structure_rows(distribution) -> list[dict]:
    """Compact segmented regime distribution using only published counts."""
    rows = (
        ("偏多", distribution.up_symbols, "gain"),
        ("偏空", distribution.down_symbols, "stop"),
        ("震荡", distribution.range_symbols, "warn"),
        ("转换", distribution.transition_symbols, "ai"),
    )
    segments = []
    for label, count, role in rows:
        segments.append({
            "tag": "column",
            "width": "weighted",
            "weight": 1,
            "vertical_align": "center",
            "background_style": ui.color_token(ui._ACCENTS.get(role, "neutral")),
            "padding": "7px 5px",
            "elements": [{
                "tag": "div",
                "text": {"tag": "plain_text", "content": f"{label}\n{count}"},
                "text_size": "notation",
            }],
        })
    output = [{
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "4px",
        "columns": segments,
    }]
    if distribution.unavailable_symbols:
        output.append(caption(f"不可用 / 缺测 · {distribution.unavailable_symbols}", icon="guard", role="warn"))
    return output


def strategy_horizon_matrix(view) -> list[dict]:
    """Keep the frozen B2 baseline separate from H3 research-only horizon counts."""
    counts = view.horizon_counts
    coverage = counts.coverage_status
    if coverage == "B2_ONLY":
        coverage_label = "尚无完整多周期覆盖"
    elif coverage == "MULTI_HORIZON_PARTIAL":
        coverage_label = "部分币种覆盖"
    else:
        coverage_label = "多周期覆盖完整"
    baseline = callout(
        f"生产基线 · B2_TREND_SETUP_V1 · 行情侧达标 {view.executable_count} / 观察 {view.watch_count}",
        "gain" if view.executable_count else "primary",
        icon="activity",
    )
    horizon_tiles = {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "4px",
        "columns": [
            compact_metric("日内 · H3", counts.intraday_candidates if counts.intraday_candidates is not None else "—",
                           "primary", detail="影子研究"),
            compact_metric("短波段 · H3", counts.swing_short_candidates if counts.swing_short_candidates is not None else "—",
                           "primary", detail="影子研究"),
            compact_metric("中波段 · H3", counts.swing_medium_candidates if counts.swing_medium_candidates is not None else "—",
                           "primary", detail="影子研究"),
        ],
    }
    return [baseline, horizon_tiles, caption(f"候选观察 · H3 影子研究（不可执行） · {coverage_label} · {counts.coverage_note or '以已发布覆盖状态为准'}")]


def timeframe_step(frame: str, headline: str, detail: str, role: str, icon: str | None = None) -> dict:
    left = {
        "tag": "column",
        "width": "weighted",
        "weight": 1,
        "vertical_align": "center",
        "background_style": ui.color_token("neutral"),
        "padding": "6px 5px",
        "elements": [{
            "tag": "div",
            "text": {"tag": "plain_text", "content": frame},
            "text_size": "normal",
            **({"icon": ui.semantic_icon(icon, role, custom=False)} if icon else {}),
        }],
    }
    right = {
        "tag": "column",
        "width": "weighted",
        "weight": 4,
        "vertical_align": "center",
        "padding": "5px 7px",
        "elements": [
            _v4_md(f"**{headline}**", text_size="normal"),
            caption(ui.colored(detail, "secondary")) if detail else caption(""),
        ],
    }
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "6px",
        "columns": [left, right],
    }


def timeline_item(title: str, meta: str, detail: str | None = None, *, role: str = "primary",
                  icon: str | None = None) -> dict:
    left = {
        "tag": "column",
        "width": "weighted",
        "weight": 1,
        "vertical_align": "top",
        "background_style": ui.color_token(ui._ACCENTS.get(role, "neutral")),
        "padding": "6px 6px",
        "elements": [{
            "tag": "div",
            "text": {"tag": "plain_text", "content": title},
            "text_size": "notation",
            **({"icon": ui.semantic_icon(icon, role, custom=False)} if icon else {}),
        }],
    }
    lines = [_v4_md(f"**{meta}**", text_size="normal")]
    if detail:
        lines.append(caption(ui.colored(detail, "secondary")))
    right = {
        "tag": "column",
        "width": "weighted",
        "weight": 4,
        "vertical_align": "top",
        "padding": "4px 6px",
        "elements": lines,
    }
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "6px",
        "columns": [left, right],
    }
