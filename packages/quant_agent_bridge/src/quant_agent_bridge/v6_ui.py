"""Shared Feishu JSON 2.0 components and display formatting."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from copy import deepcopy
from datetime import UTC, datetime, timedelta, timezone
from decimal import ROUND_HALF_EVEN, Context, Decimal, InvalidOperation, localcontext
from fractions import Fraction
from itertools import product
from pathlib import Path

from ._primitives import BridgeError, positive_timestamp
from .feishu_payload import native_payload_within_limits
from .review_privacy import redact_untrusted_text

UTC8 = timezone(timedelta(hours=8))


EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


UNAVAILABLE = "UNAVAILABLE"


_DECIMAL_TEXT_RE = re.compile(r"\A[+-]?\d+(?:\.\d+)?\Z")
_SAFE_CODE_RE = re.compile(r"\A[A-Za-z0-9_.:/-]{1,96}\Z")


DAILY = {"ABOVE_EMA": "收盘高于 EMA10", "AT_OR_BELOW_EMA": "收盘不高于 EMA10"}


REGIME = {"UP": "上行", "DOWN": "下行", "RANGE": "震荡", "TRANSITION": "过渡"}


STRUCTURE = {"HIGHER_SWINGS": "高低点抬升", "LOWER_SWINGS": "高低点下移",
             "MIXED_OR_INSUFFICIENT": "结构混合或证据不足"}


SIGNAL = {
    "REGIME_NOT_DIRECTIONAL": "4H 方向不明",
    "ONE_HOUR_TREND_NOT_ALIGNED": "1H 趋势与 4H 方向未对齐",
    "NO_FAMILY_MATCH": "未匹配入场形态",
    "SETUP_FOUND": "识别到候选形态",
    "SIGNAL_K_TOO_OLD_FOR_INDEPENDENT_TRIGGER": "信号 K 线已超过独立触发窗口",
    "TREND_PULLBACK": "趋势回踩",
    "EARLY_CONTINUATION": "早期延续",
}


def _safe_text(value, *, bound_id=False):
    if value is None:
        return UNAVAILABLE
    text = str(value)
    if not bound_id:
        text = redact_untrusted_text(text)
    if not text:
        return UNAVAILABLE
    if _SAFE_CODE_RE.fullmatch(text):
        return text
    return escape_feishu_markup(text)


def display(value):
    if value is None:
        return UNAVAILABLE
    text = str(value)
    if _DECIMAL_TEXT_RE.fullmatch(text) and len(text) <= 44:
        return text
    return _safe_text(text)


def utc8(value):
    if not positive_timestamp(value):
        return UNAVAILABLE
    try:
        stamp = (EPOCH + timedelta(milliseconds=value)).astimezone(UTC8)
    except OverflowError:
        return UNAVAILABLE
    return stamp.isoformat(sep=" ", timespec="milliseconds")


def escape_feishu_markup(text):
    cleaned = str(text).replace("\r", " ").replace("\n", " ").replace("\t", " ")
    if len(cleaned) > 64:
        cleaned = cleaned[:63] + "…"
    replacements = (
        ("\\", "\\\\"),
        ("<", "&lt;"),
        (">", "&gt;"),
        ("*", "\\*"),
        ("_", "\\_"),
        ("~", "\\~"),
        ("`", "\\`"),
        ("[", "\\["),
        ("]", "\\]"),
        ("(", "\\("),
        (")", "\\)"),
    )
    for src, dst in replacements:
        cleaned = cleaned.replace(src, dst)
    return cleaned


def block(title, *lines):
    return [
        {"tag": "div", "text": {"tag": "lark_md", "content": f"**{title}**"}},
        {"tag": "div", "text": {"tag": "plain_text", "content": "\n".join(lines)}},
    ]


REVIEW_BUTTONS = {
    "details": "详情", "track": "跟踪", "skip": "跳过", "intended_action": "记录行动意向",
}


_GUARDIAN_COPY = {
    "STOP_LOSS_PROXIMITY": ("接近止损位", "标记价接近守卫跟踪的止损位。", "核对行情与保护单状态。"),
    "LIQUIDATION_PROXIMITY": ("接近强平价", "标记价已进入强平预警范围。", "立即核对交易所持仓、保证金及保护单。"),
    "STRUCTURAL_INVALIDATION": ("结构失效", "已触发缓存结构或手动计划的失效条件。", "复核持仓依据和现有保护单。"),
    "MISSING_PROTECTIVE_STOP": ("未观测到保护性止损", "已查阅常规与条件委托，未观测到覆盖该持仓的保护性止损。",
                                "立即在交易所核对持仓及保护性订单。"),
    "PROTECTION_MISMATCH": ("保护单与计划或仓位不符", "保护单价格或数量与计划或仓位存在差异。",
                            "核对实际委托价格和覆盖数量。"),
    "PROTECTION_UNKNOWN": ("保护状态待核", "委托数据不完整，无法确认保护性订单。", "直接在交易所核对保护性订单。"),
}


_GUARDIAN_PROTECTION = {
    "EXCHANGE_PROTECTED": "已观测到交易所保护",
    "PARTIAL_PROTECTION": "仅部分覆盖",
    "UNPROTECTED": "未观测到有效保护",
    "PROTECTION_UNKNOWN": "待核实",
    "UNKNOWN": "无法确认",
}


V4_STYLE_COLORS = {
    "cus-0": {"light_mode": "rgba(241,245,249,1)", "dark_mode": "rgba(35,45,53,1)"},
    "cus-1": {"light_mode": "rgba(254,239,240,1)", "dark_mode": "rgba(57,35,40,1)"},
    "cus-2": {"light_mode": "rgba(231,248,240,1)", "dark_mode": "rgba(24,49,41,1)"},
    "cus-3": {"light_mode": "rgba(235,242,255,1)", "dark_mode": "rgba(27,44,65,1)"},
    "cus-4": {"light_mode": "rgba(171,224,202,1)", "dark_mode": "rgba(29,107,79,1)"},
    "cus-5": {"light_mode": "rgba(202,236,222,1)", "dark_mode": "rgba(44,78,68,1)"},
    "cus-6": {"light_mode": "rgba(222,231,240,1)", "dark_mode": "rgba(51,65,85,1)"},
}


def utc8_compact(value) -> str:
    """Format epoch milliseconds as compact UTC+8 timestamp (YYYY/MM/DD HH:MM UTC+8)."""
    if not positive_timestamp(value):
        return UNAVAILABLE
    try:
        stamp = (EPOCH + timedelta(milliseconds=value)).astimezone(UTC8)
    except OverflowError:
        return UNAVAILABLE
    return stamp.strftime("%Y/%m/%d %H:%M UTC+8")


def utc8_short(value) -> str:
    """Format epoch milliseconds as short footer UTC+8 timestamp (MM/DD HH:MM UTC+8)."""
    if not positive_timestamp(value):
        return UNAVAILABLE
    try:
        stamp = (EPOCH + timedelta(milliseconds=value)).astimezone(UTC8)
    except OverflowError:
        return UNAVAILABLE
    return stamp.strftime("%m/%d %H:%M UTC+8")


def _escape_v4_text(text: str, *, max_len: int = 800) -> str:
    cleaned = redact_untrusted_text(str(text)).replace("\r", " ").replace("\n", " ").replace("\t", " ")
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 1] + "…"
    for src, dst in (
        ("\\", "\\\\"),
        ("<", "&lt;"),
        (">", "&gt;"),
        ("*", "\\*"),
        ("_", "\\_"),
        ("~", "\\~"),
        ("`", "\\`"),
        ("[", "\\["),
        ("]", "\\]"),
        ("(", "\\("),
        (")", "\\)"),
    ):
        cleaned = cleaned.replace(src, dst)
    return cleaned


def _v4_md(content: str, *, text_size: str = "normal", text_align: str = "left") -> dict:
    return {
        "tag": "markdown",
        "content": content,
        "text_size": text_size,
        "text_align": text_align,
        "margin": "0",
    }


def _v4_kv_row(label: str, value: str, *, value_color: str | None = None, bold_value: bool = False) -> dict:
    rendered_val = f"**{value}**" if bold_value else value
    if value_color:
        rendered_val = f"<font color='{value_color}'>{rendered_val}</font>"
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "6px",
        "columns": [
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "vertical_align": "top",
                "padding": "0",
                "vertical_spacing": "3px",
                "elements": [_v4_md(f"<font color='grey-600'>{label}</font>", text_size="notation")],
            },
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "vertical_align": "top",
                "padding": "0",
                "vertical_spacing": "3px",
                "elements": [_v4_md(rendered_val, text_size="notation", text_align="right")],
            },
        ],
    }


def _v4_kpi_column(
    label: str,
    value: str,
    subtitle: str,
    *,
    bg: str,
    value_size: str = "heading-2",
    value_color: str = "grey-950",
    subtitle_color: str = "grey-950",
) -> dict:
    return {
        "tag": "column",
        "width": "weighted",
        "weight": 1,
        "vertical_align": "top",
        "padding": "8px",
        "vertical_spacing": "3px",
        "elements": [
            _v4_md(f"<font color='grey-600'>{label}</font>", text_size="notation"),
            _v4_md(f"<font color='{value_color}'>**{value}**</font>", text_size=value_size),
            _v4_md(f"<font color='{subtitle_color}'>{subtitle}</font>", text_size="notation"),
        ],
        "background_style": bg,
    }


def _v4_collapsible(title: str, elements: list[dict], *, element_id: str | None = None) -> dict:
    panel = {
        "tag": "collapsible_panel",
        "expanded": False,
        "padding": "8px 8px 8px 8px",
        "vertical_spacing": "6px",
        "border": {"color": "grey", "corner_radius": "6px"},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "vertical_align": "center",
            "padding": "4px 0px 4px 8px",
            "icon": {
                "tag": "standard_icon",
                "token": "down-small-ccm_outlined",
                "size": "16px 16px",
            },
            "icon_position": "right",
            "icon_expanded_angle": -180,
        },
        "elements": elements,
    }
    if element_id is not None:
        panel["element_id"] = element_id
    return panel


def _v5_card(
    header: dict, elements: list[dict], *, padding: str = "8px 12px", spacing: str = "4px",
) -> dict:
    return {
        "schema": "2.0",
        "config": {"update_multi": True},
        "header": header,
        "body": {
            "direction": "vertical",
            "padding": padding,
            "vertical_spacing": spacing,
            "elements": elements,
        },
    }


_DECIMAL_RE = re.compile(r"\A[+-]?\d+(?:\.\d+)?\Z")


def _parse_decimal(value: object) -> Decimal | None:
    if value is None or type(value) is bool:
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if type(value) is int:
        return Decimal(value)
    if type(value) is str and _DECIMAL_RE.fullmatch(value) and len(value) <= 96:
        try:
            dec = Decimal(value)
            return dec if dec.is_finite() else None
        except InvalidOperation:
            return None
    return None


def _exact_decimal_str(value: object) -> str | None:
    """Return exact decimal text preserving tick precision, or None if invalid."""
    if value is None or type(value) is bool:
        return None
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        return format(value, "f")
    if type(value) is int:
        return str(value)
    if type(value) is str and _DECIMAL_RE.fullmatch(value) and len(value) <= 96:
        if _parse_decimal(value) is None:
            return None
        return value
    return None


OBSERVED_QUOTE_SOURCE = "QUOTE_OBSERVED_ONLY"


EXCHANGE_OI_PROVENANCE = "EXCHANGE_REPORTED_POINT_IN_TIME"


def _observed_quote_spread(quote_values: Mapping) -> str | None:
    spread = _parse_decimal(quote_values.get("spread"))
    if spread is not None and spread >= 0:
        return _exact_decimal_str(quote_values.get("spread"))
    bid = _parse_decimal(quote_values.get("bidPrice"))
    ask = _parse_decimal(quote_values.get("askPrice"))
    if bid is not None and ask is not None and 0 < bid <= ask:
        # Two bounded decimal strings can span both sides of the decimal point.
        with localcontext(Context(prec=192)):
            return format(ask - bid, "f")
    return None


def _observed_open_interest(card_context: Mapping) -> str | None:
    oi = card_context.get("oi")
    values = oi.get("values") if isinstance(oi, Mapping) else None
    if isinstance(values, Mapping):
        raw = values.get("openInterest")
        oi_base = _parse_decimal(raw)
        if oi_base is not None and oi_base >= 0:
            return _exact_decimal_str(raw)
    return None


def format_tick_decimal(raw: str | Decimal | None, *, grouping: bool = True) -> str:
    """Format a decimal price/number preserving every fractional tick digit verbatim."""
    text = _exact_decimal_str(raw)
    if text is None:
        return "未提供"
    sign = ""
    if text[0] in ("+", "-"):
        sign, text = text[0], text[1:]
    if "." in text:
        int_part, frac_part = text.split(".", 1)
    else:
        int_part, frac_part = text, None
    int_clean = int_part.lstrip("0") or "0"
    if grouping and len(int_clean) >= 4:
        chunks = []
        while len(int_clean) > 3:
            chunks.append(int_clean[-3:])
            int_clean = int_clean[:-3]
        chunks.append(int_clean)
        int_formatted = ",".join(reversed(chunks))
    else:
        int_formatted = int_clean
    if frac_part is not None:
        return f"{sign}{int_formatted}.{frac_part}"
    return f"{sign}{int_formatted}"


def format_analytical_decimal(
    raw: str | Decimal | int | None,
    *,
    signed: bool = False,
    grouping: bool = True,
    unavailable: str = "暂不可用",
) -> str:
    """Display-only formatter for derived analytical metrics (ATR, OI, spread, R ratios).

    Preserves exact internal Decimal payloads on view models while formatting
    derived values cleanly for mobile viewports (2-decimal for >=1, up to 4
    significant decimals for 0.01..1, up to 6 decimals for <0.01). Never emits
    30+ fractional digits.
    """
    dec = _parse_decimal(raw)
    if dec is None:
        return unavailable
    if dec == 0:
        return "0"
    abs_val = dec.copy_abs()
    if abs_val >= Decimal("1"):
        quant, min_frac = Decimal("0.01"), 2
    elif abs_val >= Decimal("0.01"):
        quant, min_frac = Decimal("0.0001"), 2
    else:
        quant, min_frac = Decimal("0.000001"), 4

    try:
        with localcontext(Context(prec=80, rounding=ROUND_HALF_EVEN)):
            q = abs_val.quantize(quant, rounding=ROUND_HALF_EVEN)
    except InvalidOperation:
        return unavailable
    if q == 0:
        if signed:
            return "+<0.000001" if dec > 0 else "−<0.000001"
        return "<0.000001" if dec > 0 else "-<0.000001"

    text = format(q, "f")
    if "." in text:
        int_part, frac_part = text.split(".", 1)
        while len(frac_part) > min_frac and frac_part.endswith("0"):
            frac_part = frac_part[:-1]
    else:
        int_part, frac_part = text, "0" * min_frac

    int_clean = int_part.lstrip("0") or "0"
    if grouping and len(int_clean) >= 4:
        chunks = []
        while len(int_clean) > 3:
            chunks.append(int_clean[-3:])
            int_clean = int_clean[:-3]
        chunks.append(int_clean)
        int_formatted = ",".join(reversed(chunks))
    else:
        int_formatted = int_clean

    if dec < 0:
        sign = "−" if signed else "-"
    elif signed and dec > 0:
        sign = "+"
    else:
        sign = ""
    return f"{sign}{int_formatted}.{frac_part}" if frac_part else f"{sign}{int_formatted}"


def _trim_decimal_str(value: Decimal) -> str:
    """Format finite Decimal trimming only fractional trailing zeros (never integer zeros)."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _format_pct_trim(fraction: Decimal) -> str:
    with localcontext(Context(prec=40, rounding=ROUND_HALF_EVEN)):
        pct = fraction * Decimal(100)
        q = pct.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
        text = format(q, "f")
        if text.endswith(".00"):
            return text[:-3] + "%"
        if q.copy_abs() < Decimal("1"):
            return text + "%"
        return _trim_decimal_str(q) + "%"


def _format_signed_pct(ratio: Decimal) -> str:
    with localcontext(Context(prec=40, rounding=ROUND_HALF_EVEN)):
        pct = ratio * Decimal(100)
        abs_pct = pct.copy_abs()
        quant = Decimal("0.01") if abs_pct >= Decimal("0.01") or abs_pct == 0 else Decimal("0.0001")
        q = pct.quantize(quant, rounding=ROUND_HALF_EVEN)
        sign = "+" if q > 0 else ("−" if q < 0 else "")
        body = _trim_decimal_str(q.copy_abs()) if quant == Decimal("0.0001") else format(q.copy_abs(), "f")
        return f"{sign}{body}%"


def _format_r(value: Decimal, *, signed: bool = True) -> str:
    with localcontext(Context(prec=40, rounding=ROUND_HALF_EVEN)):
        q = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
        if signed:
            sign = "+" if q > 0 else ("−" if q < 0 else "")
            return f"{sign}{format(q.copy_abs(), 'f')}R"
        return f"{format(q, 'f')}R"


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


def _native_header(title, subtitle=None, *, template="blue", icon=None, status=None, tags=()):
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


def metric_tiles(*columns, spacing="4px"):
    return {"tag": "column_set", "flex_mode": "none", "horizontal_spacing": spacing, "columns": list(columns)}


def guardian_callout(text, role, *, icon=None):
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
    if not elements:
        elements = (caption("当前没有额外明细"),)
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


def header(title: str, subtitle: str | None = None, *, icon: str | None = "market",
           status: tuple[str, str] | None = None, tags: tuple[tuple[str, str], ...] = (),
           template: str = "grey") -> dict:
    # Native header presets own title/subtitle colors; use sky blue for
    # routine information while retaining direction and severity presets.
    native_template = "wathet" if template == "blue" else template
    result = _native_header(title, subtitle, template=native_template, icon=icon, status=status, tags=tags)
    header_icon = result.get("icon")
    if isinstance(header_icon, dict) and header_icon.get("tag") == "standard_icon":
        role = {"wathet": "primary", "green": "gain", "red": "stop",
                "orange": "warn", "grey": "secondary"}.get(native_template, "primary")
        header_icon.setdefault("color", color_token(role))
    result.pop("padding", None)
    return result


def card(title: dict, elements: list[dict]) -> dict:
    """Create the V6 spacing and color shell around native, schema-validated elements."""
    result = native_card(title, elements)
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
    _used_colors(result, used)
    palette = result.setdefault("config", {}).setdefault("style", {}).setdefault("color", {})
    for token, light, dark in _PALETTE.values():
        if token in used:
            palette[token] = {"light_mode": light, "dark_mode": dark}
    return result


def section(title: str, icon: str, role: str = "primary") -> dict:
    return {
        "tag": "div",
        "text": {"tag": "plain_text", "content": title},
        "text_size": "notation",
        "icon": semantic_icon(icon, role),
    }


def metric(label: str, value: str | int, role: str = "primary", *,
           icon: str | None = None, detail: str | None = None,
           value_size: str = "heading-2", tinted: bool = False) -> dict:
    accent = _ACCENTS.get(role, "neutral") if tinted else "neutral"
    label_item = {
        "tag": "div",
        "text": {"tag": "plain_text", "content": label},
        "text_size": "notation",
    }
    if icon:
        label_item["icon"] = semantic_icon(icon, role, custom=icon in {"long", "short"})
    column = {
        "tag": "column",
        "width": "weighted",
        "weight": 1,
        "vertical_align": "top",
        "background_style": color_token(accent),
        "padding": "6px 8px",
        "vertical_spacing": "2px",
        "elements": [
            label_item,
            _v4_md(colored(f"**{value}**", role), text_size=value_size),
        ],
    }
    if detail:
        column["elements"].append(caption(colored(detail, "secondary")))
    return column


def full_width_metric(label: str, value: str | int, role: str = "primary", *,
                      icon: str | None = None, detail: str | None = None,
                      value_size: str = "heading-3", tinted: bool = False) -> dict:
    """Single-column full-width metric strip so long numbers/ranges never split mid-value."""
    accent = _ACCENTS.get(role, "neutral") if tinted else "neutral"
    head_text = colored(label, "secondary") + (f" · {colored(detail, 'secondary')}" if detail else "")
    head = caption(head_text)
    if icon:
        head["icon"] = semantic_icon(icon, role, custom=icon in {"long", "short"})
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "4px",
        "columns": [{
            "tag": "column",
            "width": "weighted",
            "weight": 1,
            "vertical_align": "top",
            "background_style": color_token(accent),
            "padding": "6px 8px",
            "vertical_spacing": "2px",
            "elements": [
                head,
                _v4_md(colored(f"**{value}**", role), text_size=value_size),
            ],
        }],
    }


def inline_chip(label: str, value: str | int, role: str = "secondary", *, tinted: bool = False) -> dict:
    """Single-line compact count chip (e.g. '观察 1') for dense lifecycle grids."""
    accent = _ACCENTS.get(role, "neutral") if tinted else "neutral"
    content = colored(f"**{label} {value}**", role) if role != "secondary" else colored(f"{label} {value}", "secondary")
    return {
        "tag": "column",
        "width": "weighted",
        "weight": 1,
        "vertical_align": "center",
        "background_style": color_token(accent),
        "padding": "5px 6px",
        "elements": [{
            **_v4_md(content, text_size="notation"),
            "text_align": "center",
        }],
    }


def fact_chip(label: str, value: str | int, role: str = "secondary", *, icon: str | None = None, stacked: bool = False) -> dict:
    """One compact noninteractive semantic block. Neutral surface, colored label."""
    item = _v4_md(colored(label, role) + ("  \n" if stacked else "　") + f"**{value}**", text_size="notation")
    if icon:
        item["icon"] = semantic_icon(icon, role, custom=icon in {"long", "short"})
    return {"tag": "column", "width": "weighted", "weight": 1, "vertical_align": "center",
            "background_style": color_token("neutral"), "padding": "6px 8px", "elements": [item]}


def chip_rows(chips: list[dict]) -> list[dict]:
    # Max two chips: keep long values readable on mobile.
    return [metrics(*chips[i:i + 2]) for i in range(0, len(chips), 2)]


def highlight_group(*elements: dict) -> dict:
    return {"tag": "column_set", "flex_mode": "none", "horizontal_spacing": "4px",
            "columns": [{"tag": "column", "width": "weighted", "weight": 1,
                         "vertical_align": "center", "background_style": color_token("neutral"),
                         "padding": "7px 8px", "vertical_spacing": "5px", "elements": list(elements)}]}


def highlight_strip(text: str, *, role: str = "secondary", icon: str | None = None) -> dict:
    return highlight_group(caption(text, icon=icon, role=role))


def compact_metric(label: str, value: str | int, role: str = "primary", *,
                   detail: str | None = None, tinted: bool = False) -> dict:
    """Low-payload KPI tile with clear secondary-label / bold-value hierarchy."""
    accent = _ACCENTS.get(role, "neutral") if tinted else "neutral"
    lines = [
        colored(label, "secondary"),
        colored(f"**{value}**", role),
    ]
    if detail:
        lines.append(colored(detail, "secondary"))
    return {
        "tag": "column",
        "width": "weighted",
        "weight": 1,
        "vertical_align": "center",
        "background_style": color_token(accent),
        "padding": "5px 7px",
        "elements": [_v4_md("  \n".join(lines), text_size="notation")],
    }


def metrics(*tiles: dict) -> dict:
    return metric_tiles(*tiles)


def callout(text: str, role: str = "warn", *, icon: str | None = None) -> dict:
    if role in _ACCENTS:
        bg = color_token(_ACCENTS[role])
        content = colored(text, role)
    else:
        bg = color_token("neutral")
        content = text
    label = _v4_md(content, text_size="notation")
    if icon:
        label["icon"] = semantic_icon(icon, role if role in _PALETTE else "secondary", custom=icon in {"long", "short"})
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


def regime_summary_line(distribution, *, valid_fact_count: int, total_symbols: int) -> dict:
    """Single-line regime summary distinguishing missing/unassessed regimes from zero counts."""
    bias = distribution.bias_label if valid_fact_count else "结构暂缺"
    assessed = total_symbols - distribution.unavailable_symbols
    if assessed <= 0:
        text = (
            f"{colored('体制', 'secondary')} · **{bias}** · "
            f"{colored(f'体制缺测 {distribution.unavailable_symbols}/{total_symbols}', 'warn')} · "
            f"{colored(f'有效快照 {valid_fact_count}/{total_symbols}', 'secondary')}"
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
        f"{colored('体制', 'secondary')} · {colored(f'**{bias}**', role)} · "
        + colored(" / ".join(parts), "secondary")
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
    left_el = _v4_md(colored(f"**{frame}**", role if role in _PALETTE else "primary"), text_size="notation")
    if icon:
        left_el["icon"] = semantic_icon(icon, role if role in _PALETTE else "secondary", custom=icon in {"long", "short"})
    left = {
        "tag": "column",
        "width": "weighted",
        "weight": 1,
        "vertical_align": "center",
        "padding": "4px 4px",
        "background_style": color_token("neutral"),
        "elements": [left_el],
    }
    right_lines = [f"**{headline}**"]
    if detail:
        right_lines.append(colored(detail, "secondary"))
    right = {
        "tag": "column",
        "width": "weighted",
        "weight": 4,
        "vertical_align": "center",
        "padding": "4px 6px",
        "background_style": color_token("neutral"),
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
    badge = colored(f"**{title}**", role if role in _PALETTE else "primary")
    head = _v4_md(f"**{meta}** · {badge}", text_size="notation")
    if icon:
        head["icon"] = semantic_icon(icon, role if role in _PALETTE else "secondary", custom=icon in {"long", "short"})
    elements = [head]
    if detail:
        elements.append(caption(colored(detail, "secondary")))
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "4px",
        "columns": [{
            "tag": "column",
            "width": "weighted",
            "weight": 1,
            "vertical_align": "top",
            "background_style": color_token("neutral"),
            "padding": "6px 8px",
            "vertical_spacing": "2px",
            "elements": elements,
        }],
    }


_BUTTON_ICONS = {
    "查看单币": "inspect", "查看详情": "inspect",
    "机会中心": "track", "风控中心": "guard", "返回风控中心": "guard",
    "市场全景": "market", "返回市场全景": "market",
    "决策日志": "audit", "多周期结构": "structure",
    "AI 速评": "ai", "AI研判": "ai", "深度分析": "ai", "深度研判": "ai",
    "查看结果": "ai", "返回列表": "audit", "返回机会": "track",
}
_BUTTON_ROLES = {
    "inspect": "primary", "track": "primary", "guard": "warn",
    "ai": "ai", "market": "secondary", "structure": "primary",
    "audit": "secondary", "refresh": "secondary",
}


STATES = {
    "EXECUTABLE": ("gain", "行情侧达标"), "WATCH": ("warn", "候选观察"),
    "NO_SETUP": ("secondary", "暂无形态"), "INVALID": ("stop", "已失效"),
    "SOURCE_BLOCKED": ("stop", "源阻断"), "NOT_EVALUATED": ("secondary", "待评估"),
    "MISSING_DATA": ("stop", "行情缺失"), "INVALID_DATA": ("stop", "数据无效"),
    "UNSUPPORTED_DATA": ("secondary", "未覆盖"), "EXPIRED": ("warn", "已到期"),
}


SKIP_REASONS = {"timing": "时机不合适", "risk": "风险偏高", "other": "暂不跟踪"}


B2_STRATEGY = "B2_TREND_SETUP_V1"


SIMULATION = "模拟行情"


HARD_BREAK = "  \n"


def _t(value):
    return _escape_v4_text(value, max_len=1600)


def _time(stamp, *, date=True):
    return datetime.fromtimestamp(stamp // 1000, UTC8).strftime("%m/%d %H:%M" if date else "%H:%M")


def _price(raw):
    value = _parse_decimal(raw)
    if value is None or value <= 0:
        return None
    if value.adjusted() > 11 or value.adjusted() < -6:
        return f"{value:.4E}"
    return _t(format_display_price(raw))


def _raw(value):
    return _exact_decimal_str(value) or "缺失"


def _id(value):
    return _safe_text(value, bound_id=True) if value else "缺失"


def _fingerprint(value):
    return _id(f"{value[:8]}…{value[-6:]}" if value and len(value) > 18 else value)


def _audit_panel(fields, evidence, *, details=(), nested_evidence=True, title="数据与审计"):
    summary = "  \n".join(f"**{label}**　{value}" for label, value in fields)
    full = "  \n".join(line for line in evidence if line)
    if nested_evidence:
        details = (panel("完整证据", "source_evidence", caption(full), icon="audit"), *details)
    else:
        summary += f"  \n  \n**完整证据**  \n{full}"
    return panel(title, "source_audit", caption(summary), *details, icon="audit")


def _metric(raw):
    return _t(format_analytical_decimal(raw))


def _state(status):
    color, label = STATES[status]
    return colored(label, color)


def _button(label, value, *, primary=False, compact=False, icon=None, disabled=False,
            size=None, outline=False):
    button = {
        "tag": "button", "text": {"tag": "plain_text", "content": label},
        "type": ("primary" if outline else "primary_filled") if primary else ("text" if compact else "default"),
        "size": size or ("tiny" if compact else "small"), "width": "default" if compact else "fill",
    }
    icon = icon or _BUTTON_ICONS.get(label)
    if icon:
        # Native custom assets retain their own colors. Filled and disabled
        # controls keep the standard icon's inherited foreground.
        role = None if disabled or (primary and not outline) else _BUTTON_ROLES.get(icon)
        button["icon"] = semantic_icon(icon, role, custom=icon in {"ai", "ai_white"})
    if disabled:
        button["disabled"] = True
    else:
        button["behaviors"] = [{"type": "callback", "value": value}]
    return button


def _select(values, initial, action, *, disabled=False):
    select = {
        "tag": "select_static", "placeholder": {"tag": "plain_text", "content": "请选择"},
        "initial_option": initial, "width": "fill",
        "options": [{"text": {"tag": "plain_text", "content": label}, "value": key} for key, label in values],
    }
    if disabled:
        select["disabled"] = True
    else:
        select["behaviors"] = [{"type": "callback", "value": action}]
    return select


def _actions(*elements, weights=None):
    action_row = row(*[""] * len(elements), weights=weights)
    for column, element in zip(action_row["columns"], elements, strict=True):
        column["elements"] = [element]
        column["vertical_align"] = "center"
    return action_row


def _bounded_card(title, body, *, compact=None):
    rendered = card(title, body)
    if native_payload_within_limits(rendered):
        return rendered
    if compact is not None:
        compact()
        rendered = card(title, body)
        if native_payload_within_limits(rendered):
            return rendered
    raise BridgeError("FEISHU_NATIVE_CARD_PAYLOAD_LIMIT")


def _structure(card):
    features = card.get("features_view") or {}
    daily = features.get("background_1d") or {}
    h4 = card.get("current_regime_4h") or features.get("regime_4h") or {}
    episode = card.get("episode") or {}
    screen = features.get("screen") or episode.get("family")
    return DAILY.get(daily.get("tone")), h4.get("state"), STRUCTURE.get(h4.get("structure")), SIGNAL.get(screen)


def _regime_label(state):
    return REGIME.get(state) or ("方向不明" if state == "UNCLEAR" else None)


def format_display_price(raw: str | Decimal | None) -> str:
    """Display-only UI price formatter; never mutates authoritative Decimal payloads.

    Examples:
        51155.00000000 -> 51,155.00
        1556.99000000  -> 1,556.99
        64.28000000    -> 64.28
        62.29800000    -> 62.298
        8.31210000     -> 8.3121
    """
    dec = _parse_decimal(raw)
    if dec is None:
        return "-"
    abs_val = dec.copy_abs()
    if abs_val >= Decimal("100"):
        quant, min_frac = Decimal("0.01"), 2
    elif abs_val >= Decimal("10"):
        quant, min_frac = Decimal("0.001"), 2
    elif abs_val >= Decimal("1"):
        quant, min_frac = Decimal("0.0001"), 2
    elif abs_val >= Decimal("0.01"):
        quant, min_frac = Decimal("0.0001"), 4
    else:
        quant, min_frac = Decimal("0.000001"), 4

    with localcontext(Context(prec=40, rounding=ROUND_HALF_EVEN)):
        q = dec.quantize(quant, rounding=ROUND_HALF_EVEN)
    if q == 0 and dec != 0:
        return format_tick_decimal(raw, grouping=False)

    text = format(q, "f")
    sign = ""
    if text[0] in ("+", "-"):
        sign, text = text[0], text[1:]
    if "." in text:
        int_part, frac_part = text.split(".", 1)
        while len(frac_part) > min_frac and frac_part.endswith("0"):
            frac_part = frac_part[:-1]
    else:
        int_part, frac_part = text, "0" * min_frac
    int_clean = int_part.lstrip("0") or "0"
    if len(int_clean) >= 4:
        chunks = []
        while len(int_clean) > 3:
            chunks.append(int_clean[-3:])
            int_clean = int_clean[:-3]
        chunks.append(int_clean)
        int_formatted = ",".join(reversed(chunks))
    else:
        int_formatted = int_clean
    return f"{sign}{int_formatted}.{frac_part}" if frac_part else f"{sign}{int_formatted}"
