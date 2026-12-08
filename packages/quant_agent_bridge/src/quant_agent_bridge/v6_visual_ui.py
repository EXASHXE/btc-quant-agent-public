"""V6 Adaptive Decision Terminal visual primitives for Feishu Card JSON 2.0.

This module is presentation-only: it consumes already-projected facts and never
changes strategy qualification, market evidence, account state, or action policy.
"""
from __future__ import annotations

from copy import deepcopy

from . import native_card_ui as ui
from .feishu_card import _v4_md


def header(title: str, subtitle: str | None = None, *, icon: str | None = "market",
           status: tuple[str, str] | None = None, tags: tuple[tuple[str, str], ...] = (),
           template: str = "grey") -> dict:
    # Native header presets own title/subtitle colors; use sky blue for
    # routine information while retaining direction and severity presets.
    native_template = "wathet" if template == "blue" else template
    result = ui.header(title, subtitle, template=native_template, icon=icon, status=status, tags=tags)
    header_icon = result.get("icon")
    if isinstance(header_icon, dict) and header_icon.get("tag") == "standard_icon":
        role = {"wathet": "primary", "green": "gain", "red": "stop",
                "orange": "warn", "grey": "secondary"}.get(native_template, "primary")
        header_icon.setdefault("color", ui.color_token(role))
    result.pop("padding", None)
    return result


def card(title: dict, elements: list[dict]) -> dict:
    """Create the V6 spacing and color shell around native, schema-validated elements."""
    result = ui.native_card(title, elements)
    result["body"]["vertical_spacing"] = "6px"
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
        "text_size": "notation",
        "icon": ui.semantic_icon(icon, role),
    }


def caption(text: str, *, icon: str | None = None, role: str | None = None) -> dict:
    item = ui.caption(text)
    if icon:
        item["icon"] = ui.semantic_icon(icon, role)
    return item


def metric(label: str, value: str | int, role: str = "primary", *,
           icon: str | None = None, detail: str | None = None,
           value_size: str = "heading-2", tinted: bool = False) -> dict:
    accent = ui._ACCENTS.get(role, "neutral") if tinted else "neutral"
    label_item = {
        "tag": "div",
        "text": {"tag": "plain_text", "content": label},
        "text_size": "notation",
    }
    if icon:
        label_item["icon"] = ui.semantic_icon(icon, role, custom=icon in {"long", "short"})
    column = {
        "tag": "column",
        "width": "weighted",
        "weight": 1,
        "vertical_align": "top",
        "background_style": ui.color_token(accent),
        "padding": "6px 8px",
        "vertical_spacing": "2px",
        "elements": [
            label_item,
            _v4_md(ui.colored(f"**{value}**", role), text_size=value_size),
        ],
    }
    if detail:
        column["elements"].append(caption(ui.colored(detail, "secondary")))
    return column


def full_width_metric(label: str, value: str | int, role: str = "primary", *,
                      icon: str | None = None, detail: str | None = None,
                      value_size: str = "heading-3", tinted: bool = False) -> dict:
    """Single-column full-width metric strip so long numbers/ranges never split mid-value."""
    accent = ui._ACCENTS.get(role, "neutral") if tinted else "neutral"
    head_text = ui.colored(label, "secondary") + (f" · {ui.colored(detail, 'secondary')}" if detail else "")
    head = ui.caption(head_text)
    if icon:
        head["icon"] = ui.semantic_icon(icon, role, custom=icon in {"long", "short"})
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "4px",
        "columns": [{
            "tag": "column",
            "width": "weighted",
            "weight": 1,
            "vertical_align": "top",
            "background_style": ui.color_token(accent),
            "padding": "6px 8px",
            "vertical_spacing": "2px",
            "elements": [
                head,
                _v4_md(ui.colored(f"**{value}**", role), text_size=value_size),
            ],
        }],
    }


def inline_chip(label: str, value: str | int, role: str = "secondary", *, tinted: bool = False) -> dict:
    """Single-line compact count chip (e.g. '观察 1') for dense lifecycle grids."""
    accent = ui._ACCENTS.get(role, "neutral") if tinted else "neutral"
    content = ui.colored(f"**{label} {value}**", role) if role != "secondary" else ui.colored(f"{label} {value}", "secondary")
    return {
        "tag": "column",
        "width": "weighted",
        "weight": 1,
        "vertical_align": "center",
        "background_style": ui.color_token(accent),
        "padding": "5px 6px",
        "elements": [{
            **_v4_md(content, text_size="notation"),
            "text_align": "center",
        }],
    }


def fact_chip(label: str, value: str | int, role: str = "secondary", *, icon: str | None = None, stacked: bool = False) -> dict:
    """One compact noninteractive semantic block. Neutral surface, colored label."""
    item = _v4_md(ui.colored(label, role) + ("  \n" if stacked else "　") + f"**{value}**", text_size="notation")
    if icon:
        item["icon"] = ui.semantic_icon(icon, role, custom=icon in {"long", "short"})
    return {"tag": "column", "width": "weighted", "weight": 1, "vertical_align": "center",
            "background_style": ui.color_token("neutral"), "padding": "6px 8px", "elements": [item]}


def chip_rows(chips: list[dict]) -> list[dict]:
    # Max two chips: keep long values readable on mobile.
    return [metrics(*chips[i:i + 2]) for i in range(0, len(chips), 2)]


def highlight_group(*elements: dict) -> dict:
    return {"tag": "column_set", "flex_mode": "none", "horizontal_spacing": "4px",
            "columns": [{"tag": "column", "width": "weighted", "weight": 1,
                         "vertical_align": "center", "background_style": ui.color_token("neutral"),
                         "padding": "7px 8px", "vertical_spacing": "5px", "elements": list(elements)}]}


def highlight_strip(text: str, *, role: str = "secondary", icon: str | None = None) -> dict:
    return highlight_group(caption(text, icon=icon, role=role))


def compact_metric(label: str, value: str | int, role: str = "primary", *,
                   detail: str | None = None, tinted: bool = False) -> dict:
    """Low-payload KPI tile with clear secondary-label / bold-value hierarchy."""
    accent = ui._ACCENTS.get(role, "neutral") if tinted else "neutral"
    lines = [
        ui.colored(label, "secondary"),
        ui.colored(f"**{value}**", role),
    ]
    if detail:
        lines.append(ui.colored(detail, "secondary"))
    return {
        "tag": "column",
        "width": "weighted",
        "weight": 1,
        "vertical_align": "center",
        "background_style": ui.color_token(accent),
        "padding": "5px 7px",
        "elements": [_v4_md("  \n".join(lines), text_size="notation")],
    }


def metrics(*tiles: dict) -> dict:
    return ui.metric_tiles(*tiles)


def callout(text: str, role: str = "warn", *, icon: str | None = None) -> dict:
    if role in ui._ACCENTS:
        bg = ui.color_token(ui._ACCENTS[role])
        content = ui.colored(text, role)
    else:
        bg = ui.color_token("neutral")
        content = text
    label = _v4_md(content, text_size="notation")
    if icon:
        label["icon"] = ui.semantic_icon(icon, role if role in ui._PALETTE else "secondary", custom=icon in {"long", "short"})
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "4px",
        "columns": [{
            "tag": "column",
            "width": "weighted",
            "weight": 1,
            "vertical_align": "center",
            "background_style": bg,
            "padding": "5px 8px",
            "elements": [label],
        }],
    }


def divider() -> dict:
    return ui.divider()


def panel(title: str, key: str, *elements: dict, icon: str) -> dict:
    if not elements:
        elements = (caption("当前没有额外明细"),)
    return ui.panel(title, key, *elements, icon=icon)


def regime_summary_line(distribution, *, valid_fact_count: int, total_symbols: int) -> dict:
    """Single-line regime summary distinguishing missing/unassessed regimes from zero counts."""
    bias = distribution.bias_label if valid_fact_count else "结构暂缺"
    assessed = total_symbols - distribution.unavailable_symbols
    if assessed <= 0:
        text = (
            f"{ui.colored('体制', 'secondary')} · **{bias}** · "
            f"{ui.colored(f'体制缺测 {distribution.unavailable_symbols}/{total_symbols}', 'warn')} · "
            f"{ui.colored(f'有效快照 {valid_fact_count}/{total_symbols}', 'secondary')}"
        )
        return highlight_strip(text, icon="structure", role="warn")
    parts = [
        f"多 {distribution.up_symbols}",
        f"空 {distribution.down_symbols}",
        f"震荡 {distribution.range_symbols}",
        f"转换 {distribution.transition_symbols}",
    ]
    if distribution.unavailable_symbols:
        parts.append(f"缺测 {distribution.unavailable_symbols}")
    role = "gain" if "偏多" in bias else "short" if "偏空" in bias else "warn" if "震荡" in bias else "primary"
    text = (
        f"{ui.colored('体制', 'secondary')} · {ui.colored(f'**{bias}**', role)} · "
        + ui.colored(" / ".join(parts), "secondary")
    )
    return highlight_strip(text, icon="structure", role=role)


def market_structure_rows(distribution) -> list[dict]:
    """Compact segmented regime distribution using only published counts."""
    rows = (
        ("偏多", distribution.up_symbols, "gain"),
        ("偏空", distribution.down_symbols, "short"),
        ("震荡", distribution.range_symbols, "warn"),
        ("转换", distribution.transition_symbols, "ai"),
    )
    segments = [
        compact_metric(label, count, role if count else "secondary", tinted=False)
        for label, count, role in rows
    ]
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
                           "secondary", detail="影子研究"),
            compact_metric("短波段 · H3", counts.swing_short_candidates if counts.swing_short_candidates is not None else "—",
                           "secondary", detail="影子研究"),
            compact_metric("中波段 · H3", counts.swing_medium_candidates if counts.swing_medium_candidates is not None else "—",
                           "secondary", detail="影子研究"),
        ],
    }
    return [baseline, horizon_tiles, caption(f"候选观察 · H3 影子研究（不可执行） · {coverage_label} · {counts.coverage_note or '以已发布覆盖状态为准'}")]


def timeframe_step(frame: str, headline: str, detail: str | None, role: str, icon: str | None = None) -> dict:
    """Compact aligned timeframe row; short frame label avoids narrow-column wrapping."""
    left_el = _v4_md(ui.colored(f"**{frame}**", role if role in ui._PALETTE else "primary"), text_size="notation")
    if icon:
        left_el["icon"] = ui.semantic_icon(icon, role if role in ui._PALETTE else "secondary", custom=icon in {"long", "short"})
    left = {
        "tag": "column",
        "width": "weighted",
        "weight": 1,
        "vertical_align": "center",
        "padding": "4px 4px",
        "background_style": ui.color_token("neutral"),
        "elements": [left_el],
    }
    right_lines = [f"**{headline}**"]
    if detail:
        right_lines.append(ui.colored(detail, "secondary"))
    right = {
        "tag": "column",
        "width": "weighted",
        "weight": 4,
        "vertical_align": "center",
        "padding": "4px 6px",
        "background_style": ui.color_token("neutral"),
        "elements": [_v4_md("  \n".join(right_lines), text_size="notation")],
    }
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "4px",
        "columns": [left, right],
    }


def timeline_item(title: str, meta: str, detail: str | None = None, *, role: str = "primary",
                  icon: str | None = None) -> dict:
    """Full-width structured list row so status badges never wrap vertically on narrow phones."""
    badge = ui.colored(f"**{title}**", role if role in ui._PALETTE else "primary")
    head = _v4_md(f"**{meta}** · {badge}", text_size="notation")
    if icon:
        head["icon"] = ui.semantic_icon(icon, role if role in ui._PALETTE else "secondary", custom=icon in {"long", "short"})
    elements = [head]
    if detail:
        elements.append(caption(ui.colored(detail, "secondary")))
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "4px",
        "columns": [{
            "tag": "column",
            "width": "weighted",
            "weight": 1,
            "vertical_align": "top",
            "background_style": ui.color_token("neutral"),
            "padding": "6px 8px",
            "vertical_spacing": "2px",
            "elements": elements,
        }],
    }
