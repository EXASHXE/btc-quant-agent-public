"""Feishu JSON 2.0 V4 trade cards and structural TRADE-01 contract adapters.

Pure offline UX renderer and HMAC action-token binder for TRADE-01C.
Never executes orders, never reads trading credentials, and keeps
TRADE_MODE=DISABLED / TRADE_API_KEY=NOT_CONFIGURED as release defaults.

Compatibility note:
    `trade_contracts.py` is owned by TRADE-01B. This module imports it
    opportunistically and falls back to exact structural StrEnum / frozen
    dataclass equivalents matching TRADE_EXECUTION_CONTRACT.md §3 so TRADE-01C
    runs standalone offline and merges with TRADE-01B with zero file conflicts.
"""

from __future__ import annotations

import hmac
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, fields, is_dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from quant_core.model import digest, encode

from ._primitives import (
    BridgeError,
    card_evidence,
    positive_timestamp,
    sha256_text,
)
from .feishu_environment import TRADE_REVIEW_CARD_FORMAT as RENDER_MODE_UNIFIED_PREMIUM_V4
from .hermes_adapter import HOME_CHAT, OPEN_ID
from .review_privacy import stable_id
from .v6_cards import render_opportunity
from .v6_opportunity_view import UnifiedOpportunityViewV1, build_unified_opportunity_view
from .v6_ui import (
    V4_STYLE_COLORS,
    _escape_v4_text,
    _safe_text,
    _v4_collapsible,
    _v4_kpi_column,
    _v4_kv_row,
    _v4_md,
    format_tick_decimal,
    utc8_compact,
    utc8_short,
)

# ---------------------------------------------------------------------------
# Frozen Safety Invariants (Release Defaults)
# ---------------------------------------------------------------------------

TRADE_API_KEY_STATUS = "NOT_CONFIGURED"
LIVE_TRADING_ENABLED = False
AUTONOMOUS_TRADING_ENABLED = False

# ---------------------------------------------------------------------------
# Frozen Shared Interface Lock (TRADE_EXECUTION_CONTRACT.md §3)
# ---------------------------------------------------------------------------

try:  # pragma: no cover - active once TRADE-01B is merged
    from .trade_contracts import (  # type: ignore[import-not-found]
        ExecutionResultV1,
        TradeAction,
        TradeConfirmationV1,
        TradeIntentV1,
        TradeMode,
        TradeOrderState,
    )

    TRADE_CONTRACTS_EXTERNAL = True
except ImportError:
    TRADE_CONTRACTS_EXTERNAL = False

    class TradeMode(StrEnum):
        DISABLED = "DISABLED"
        SIMULATION = "SIMULATION"
        LIVE_OWNER_CONFIRMED = "LIVE_OWNER_CONFIRMED"

    class TradeAction(StrEnum):
        OPEN_POSITION = "OPEN_POSITION"
        ADD_POSITION = "ADD_POSITION"
        REDUCE_POSITION = "REDUCE_POSITION"
        CLOSE_POSITION = "CLOSE_POSITION"
        AMEND_ORDER = "AMEND_ORDER"
        CANCEL_ORDER = "CANCEL_ORDER"
        SET_TP_SL = "SET_TP_SL"
        REPLACE_TP_SL = "REPLACE_TP_SL"

    class TradeOrderState(StrEnum):
        DRAFT = "DRAFT"
        PREVIEWED = "PREVIEWED"
        CONFIRMED = "CONFIRMED"
        SUBMITTING = "SUBMITTING"
        ACKNOWLEDGED = "ACKNOWLEDGED"
        PARTIALLY_FILLED = "PARTIALLY_FILLED"
        FILLED = "FILLED"
        CANCELED = "CANCELED"
        EXPIRED = "EXPIRED"
        UNKNOWN = "UNKNOWN"
        REJECTED = "REJECTED"

    @dataclass(frozen=True, slots=True)
    class TradeIntentV1:
        intent_id: str
        revision: int
        source: str
        episode_id: str | None
        symbol: str
        action: str
        side: str
        order_type: str
        quantity: str
        price: str | None
        tp_targets: tuple[Any, ...]
        sl_price: str | None
        account_scope: str
        created_at_ms: int

    @dataclass(frozen=True, slots=True)
    class TradeConfirmationV1:
        confirmation_id: str
        intent_id: str
        revision: int
        plan_sha256: str
        owner_principal: str
        confirmed_at_ms: int
        callback_token_id: str

    @dataclass(frozen=True, slots=True)
    class ExecutionResultV1:
        intent_id: str
        revision: int
        state: str
        mode: str
        leg_results: tuple[Any, ...]
        partial_failure: bool
        reconcile_required: bool
        journal_link_id: str | None
        message: str


# Preview-only shapes used by the deterministic Hermes fallback.
@dataclass(frozen=True, slots=True)
class OrderLegV1:
    leg_role: str
    client_order_id: str
    symbol: str
    side: str
    position_side: str
    order_type: str
    quantity: str
    price: str | None = None
    stop_price: str | None = None
    reduce_only: bool = False
    time_in_force: str | None = None
    is_algo: bool = False

@dataclass(frozen=True, slots=True)
class OrderPlanValidationV1:
    valid: bool
    rejection_reasons: tuple[str, ...] = ()

@dataclass(frozen=True, slots=True)
class OrderPlanV1:
    legs: tuple[Any, ...]
    risk_direction: str
    estimated_fee: str
    estimated_risk_r: str | None
    account_mode: str
    position_mode: str
    plan_sha256: str
    valid: bool = True
    rejection_reasons: tuple[str, ...] = ()
    reward_risk_ratio: str | None = None


@runtime_checkable
class TradeIntentLike(Protocol):
    intent_id: str
    revision: int
    source: str
    episode_id: str | None
    symbol: str
    action: str
    side: str
    order_type: str
    quantity: Any
    price: Any
    tp_targets: Any
    sl_price: Any
    account_scope: str
    created_at_ms: int


@runtime_checkable
class OrderPlanLike(Protocol):
    legs: Any
    risk_direction: str
    estimated_fee: Any
    estimated_risk_r: Any
    account_mode: str
    position_mode: str
    plan_sha256: str
    valid: bool
    rejection_reasons: Any


@runtime_checkable
class ExecutionResultLike(Protocol):
    intent_id: str
    revision: int
    state: str
    mode: str
    leg_results: Any
    partial_failure: bool
    reconcile_required: bool
    journal_link_id: str | None
    message: str


DEFAULT_TRADE_MODE = TradeMode.DISABLED

TRADE_INTENT_SOURCES = frozenset({"OPPORTUNITY_CARD", "POSITION_CARD", "ORDER_CARD", "NL_DRAFT"})
RISK_DIRECTIONS = frozenset({"INCREASING", "REDUCING"})

# Exact V4 trade card action sets required by TRADE_EXECUTION_CONTRACT.md §5
OPPORTUNITY_TRADE_BUTTONS: dict[str, str] = {
    "OPEN_POSITION": "开仓预演",
    "EDIT_TRADE_PLAN": "编辑计划",
    "WATCH": "跟踪观察",
    "SKIP": "忽略跳过",
}
POSITION_CARD_BUTTONS: dict[str, str] = {
    "ADD_POSITION": "加仓预演",
    "REDUCE_POSITION": "减仓预演",
    "CLOSE_POSITION": "平仓预演",
    "UPDATE_TP_SL": "调整止盈止损",
    "REFRESH_POSITION": "刷新持仓",
}
ORDER_CARD_BUTTONS: dict[str, str] = {
    "AMEND_ORDER": "修改委托",
    "CANCEL_ORDER": "撤销委托",
    "REFRESH_ORDER": "刷新委托",
}
CONFIRMATION_CARD_BUTTONS: dict[str, str] = {
    "CONFIRM_TRADE_PLAN": "确认执行计划",
    "EDIT_TRADE_PLAN": "修改计划",
    "CANCEL_DRAFT": "取消草稿",
}

TRADE_CARD_TYPES = frozenset({
    "OPPORTUNITY_CARD",
    "POSITION_CARD",
    "ORDER_CARD",
    "TRADE_CONFIRMATION_CARD",
})

_SYMBOL_RE = re.compile(r"\A[A-Z0-9]{2,15}USDT\Z")
_ACCOUNT_SCOPE_RE = re.compile(r"\A[A-Za-z0-9_.:-]{1,64}\Z")
_ORDER_STATE_LABELS: dict[str, tuple[str, str]] = {
    "DRAFT": ("neutral", "草稿 DRAFT"),
    "PREVIEWED": ("blue", "已预演 PREVIEWED"),
    "CONFIRMED": ("blue", "已确认 CONFIRMED"),
    "SUBMITTING": ("orange", "提交中 SUBMITTING"),
    "ACKNOWLEDGED": ("blue", "已受理未成交 ACKNOWLEDGED（非成交）"),
    "PARTIALLY_FILLED": ("turquoise", "部分成交 PARTIALLY_FILLED"),
    "FILLED": ("green", "已全部成交 FILLED"),
    "CANCELED": ("neutral", "已撤销 CANCELED"),
    "EXPIRED": ("orange", "已过期 EXPIRED"),
    "UNKNOWN": ("red", "状态未知 UNKNOWN（需对账）"),
    "REJECTED": ("red", "已拒绝 REJECTED"),
}
_TRADE_ACTION_LABELS: dict[str, str] = {
    "OPEN_POSITION": "开仓 OPEN_POSITION",
    "ADD_POSITION": "加仓 ADD_POSITION",
    "REDUCE_POSITION": "减仓 REDUCE_POSITION",
    "CLOSE_POSITION": "平仓 CLOSE_POSITION",
    "AMEND_ORDER": "改单 AMEND_ORDER",
    "CANCEL_ORDER": "撤单 CANCEL_ORDER",
    "SET_TP_SL": "设置止盈止损 SET_TP_SL",
    "REPLACE_TP_SL": "替换止盈止损 REPLACE_TP_SL",
}


# ---------------------------------------------------------------------------
# Duck-Typed Structural Accessors & Builders
# ---------------------------------------------------------------------------


def get_contract_field(obj: Any, name: str, default: Any = None) -> Any:
    """Read a field from either a Mapping or a dataclass/protocol object."""
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def normalize_trade_mode(mode: Any) -> str:
    """Validate and normalize TradeMode to one of the 3 frozen strings."""
    if isinstance(mode, StrEnum):
        value = str(mode)
    elif isinstance(mode, str):
        value = mode.strip().upper()
    else:
        raise BridgeError("TRADE_MODE_INVALID")
    if value not in {TradeMode.DISABLED.value, TradeMode.SIMULATION.value, TradeMode.LIVE_OWNER_CONFIRMED.value}:
        raise BridgeError("TRADE_MODE_INVALID")
    return value


def _str_or_none(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise BridgeError("TRADE_CARD_VALUE_INVALID")
        return format(value, "f")
    if isinstance(value, StrEnum):
        return str(value)
    if type(value) is int:
        return str(value)
    if type(value) is str:
        return value
    raise BridgeError("TRADE_CARD_VALUE_INVALID")


def _positive_decimal_str(value: Any, *, allow_zero: bool = False) -> str:
    if value is None or type(value) is bool:
        raise BridgeError("TRADE_CARD_VALUE_INVALID")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise BridgeError("TRADE_CARD_VALUE_INVALID") from exc
    if not dec.is_finite() or (dec < 0 if allow_zero else dec <= 0):
        raise BridgeError("TRADE_CARD_VALUE_INVALID")
    return format(dec, "f")


def _serialize_contract(obj: Any) -> Any:
    if is_dataclass(obj) and not isinstance(obj, type):
        return _serialize_contract(asdict(obj))
    if isinstance(obj, Mapping):
        return {str(k): _serialize_contract(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_serialize_contract(item) for item in obj]
    if isinstance(obj, Decimal):
        return format(obj, "f")
    if isinstance(obj, StrEnum):
        return str(obj)
    return obj


def build_trade_intent(**kwargs: Any) -> TradeIntentV1:
    """Construct a TradeIntentV1 compatible with either local fallback or TRADE-01B."""
    if is_dataclass(TradeIntentV1):
        known = {f.name for f in fields(TradeIntentV1)}
        filtered = {k: v for k, v in kwargs.items() if k in known}
        return TradeIntentV1(**filtered)
    return TradeIntentV1(**kwargs)


def build_trade_confirmation(**kwargs: Any) -> TradeConfirmationV1:
    """Construct a TradeConfirmationV1 compatible with either local fallback or TRADE-01B."""
    if is_dataclass(TradeConfirmationV1):
        known = {f.name for f in fields(TradeConfirmationV1)}
        filtered = {k: v for k, v in kwargs.items() if k in known}
        return TradeConfirmationV1(**filtered)
    return TradeConfirmationV1(**kwargs)


def intent_to_dict(intent: Any) -> dict[str, Any]:
    """Extract the exact locked TradeIntentV1 fields into a plain dict."""
    return {
        "intent_id": str(get_contract_field(intent, "intent_id")),
        "revision": int(get_contract_field(intent, "revision")),
        "source": str(get_contract_field(intent, "source")),
        "episode_id": get_contract_field(intent, "episode_id"),
        "symbol": str(get_contract_field(intent, "symbol")),
        "action": str(get_contract_field(intent, "action")),
        "side": str(get_contract_field(intent, "side")),
        "order_type": str(get_contract_field(intent, "order_type")),
        "quantity": _str_or_none(get_contract_field(intent, "quantity")),
        "price": _str_or_none(get_contract_field(intent, "price")),
        "tp_targets": _serialize_contract(get_contract_field(intent, "tp_targets") or ()),
        "sl_price": _str_or_none(get_contract_field(intent, "sl_price")),
        "account_scope": str(get_contract_field(intent, "account_scope", "DEFAULT_OFFLINE")),
        "created_at_ms": int(get_contract_field(intent, "created_at_ms")),
    }


def order_plan_to_dict(order_plan: Any) -> dict[str, Any]:
    """Extract the exact locked OrderPlanV1 fields into a plain dict."""
    out = {
        "legs": _serialize_contract(get_contract_field(order_plan, "legs") or ()),
        "risk_direction": str(get_contract_field(order_plan, "risk_direction", "INCREASING")),
        "estimated_fee": _str_or_none(get_contract_field(order_plan, "estimated_fee")),
        "estimated_risk_r": _str_or_none(get_contract_field(order_plan, "estimated_risk_r")),
        "account_mode": str(get_contract_field(order_plan, "account_mode", "UNKNOWN")),
        "position_mode": str(get_contract_field(order_plan, "position_mode", "UNKNOWN")),
        "plan_sha256": str(get_contract_field(order_plan, "plan_sha256", "")),
        "valid": bool(get_contract_field(order_plan, "valid", False)),
        "rejection_reasons": list(get_contract_field(order_plan, "rejection_reasons") or ()),
    }
    reward_risk_ratio = _str_or_none(get_contract_field(order_plan, "reward_risk_ratio"))
    if reward_risk_ratio is not None:
        out["reward_risk_ratio"] = reward_risk_ratio
    return out


# ---------------------------------------------------------------------------
# HMAC-Bound Callback Token Generators (Audience & Parameter Bound)
# ---------------------------------------------------------------------------


def _require_signing_audience(*, chat_id: str, sender_open_id: str, signing_key: bytes) -> None:
    if (
        type(signing_key) is not bytes
        or len(signing_key) < 32
        or chat_id != HOME_CHAT
        or type(sender_open_id) is not str
        or OPEN_ID.fullmatch(sender_open_id) is None
    ):
        raise BridgeError("TRADE_CALLBACK_AUDIENCE_INVALID")


def trade_card_action_token(
    payload: Mapping[str, Any],
    *,
    chat_id: str,
    sender_open_id: str,
    signing_key: bytes,
) -> str:
    """Bind a non-executing V4 trade card button to one authenticated Owner and chat."""
    _require_signing_audience(chat_id=chat_id, sender_open_id=sender_open_id, signing_key=signing_key)
    canonical = dict(payload)
    return hmac.digest(
        signing_key,
        encode(["QUANT_FEISHU_TRADE_ACTION_V1", chat_id, sender_open_id, canonical]).encode("utf-8"),
        "sha256",
    ).hex()


def trade_confirmation_token_id(
    payload: Mapping[str, Any],
    *,
    chat_id: str,
    sender_open_id: str,
    signing_key: bytes,
) -> str:
    """Compute HMAC callback_token_id binding exact (intent_id, revision, plan_sha256, audience)."""
    _require_signing_audience(chat_id=chat_id, sender_open_id=sender_open_id, signing_key=signing_key)
    canonical = dict(payload)
    return hmac.digest(
        signing_key,
        encode(["QUANT_FEISHU_TRADE_CONFIRM_V1", chat_id, sender_open_id, canonical]).encode("utf-8"),
        "sha256",
    ).hex()


def _trade_mode_banner_elements(trade_mode: str, *, extra_note: str = "") -> dict:
    mode = normalize_trade_mode(trade_mode)
    if mode == TradeMode.DISABLED.value:
        tag = '<text_tag color="red">TRADE_MODE=DISABLED</text_tag>'
        desc = "交易已禁用 · TRADE_API_KEY=NOT_CONFIGURED · 仅离线预演，禁止实盘下单"
    elif mode == TradeMode.SIMULATION.value:
        tag = '<text_tag color="blue">TRADE_MODE=SIMULATION</text_tag>'
        desc = "离线仿真模式 · FixtureExchange 模拟执行（非实盘，零外部网络调用）"
    else:
        tag = '<text_tag color="orange">TRADE_MODE=LIVE_OWNER_CONFIRMED</text_tag>'
        desc = "实盘需独立 Owner 显式确认 · 零自动执行"
    suffix = f" · {extra_note}" if extra_note else ""
    return _v4_md(f"{tag} <text_tag color=\"neutral\">AUTONOMOUS=FALSE</text_tag>\n{desc}{suffix}", text_size="notation")


def _button_rows(buttons: Sequence[tuple[str, str, str, dict[str, Any]]], *, per_row: int = 2) -> list[dict]:
    """Lay out JSON 2.0 V4 buttons into balanced column_set rows."""
    rows: list[dict] = []
    for idx in range(0, len(buttons), per_row):
        chunk = buttons[idx : idx + per_row]
        cols = []
        for _action, label, btn_type, value in chunk:
            cols.append(
                {
                    "tag": "column",
                    "width": "weighted",
                    "weight": 1,
                    "vertical_align": "center",
                    "elements": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": label},
                            "type": btn_type,
                            "width": "fill",
                            "value": value,
                        }
                    ],
                }
            )
        rows.append(
            {
                "tag": "column_set",
                "flex_mode": "none",
                "horizontal_spacing": "6px",
                "columns": cols,
            }
        )
    return rows


def _insert_before_footer(rendered_v4: dict, extra_elements: Sequence[dict]) -> dict:
    existing = list(rendered_v4["body"]["elements"])
    insert_at = max(0, len(existing) - 1)
    updated = [*existing[:insert_at], *extra_elements, *existing[insert_at:]]
    return {**rendered_v4, "body": {**rendered_v4["body"], "elements": updated}}


# ---------------------------------------------------------------------------
# 1. Opportunity Card (V4) Trade Action Buttons (C-INT-01 + TRADE-01C)
# ---------------------------------------------------------------------------


def with_opportunity_trade_buttons(
    rendered_v4: dict,
    card: dict,
    *,
    chat_id: str,
    sender_open_id: str,
    signing_key: bytes,
    view: UnifiedOpportunityViewV1 | None = None,
    revision: int | None = None,
    trade_mode: str = DEFAULT_TRADE_MODE,
    is_historical_demo: bool = False,
    now_ms: int | None = None,
    allow_synthetic: bool = False,
) -> dict:
    """Attach V4 Opportunity Card actions: OPEN_POSITION, EDIT_TRADE_PLAN, WATCH, SKIP.

    Clicking OPEN_POSITION or EDIT_TRADE_PLAN only opens a preview/draft and
    NEVER directly submits an exchange order.
    """
    if type(rendered_v4) is not dict or rendered_v4.get("schema") != "2.0" or type(rendered_v4.get("body")) is not dict:
        raise BridgeError("UNIFIED_V4_CARD_REQUIRED")
    if is_historical_demo or (view is not None and view.is_historical_demo) or card.get("historical_demo") is True:
        raise BridgeError("REVIEW_CALLBACK_HISTORICAL_FORBIDDEN")
    if not allow_synthetic and card_evidence(card) != "GENUINE":
        raise BridgeError("REVIEW_CALLBACK_SYNTHETIC_FORBIDDEN")
    if view is not None and (view.is_terminal or view.is_expired):
        raise BridgeError("REVIEW_CALLBACK_CARD_INVALID")

    episode = card.get("episode")
    if (
        type(episode) is not dict
        or card.get("market_status") not in ("WATCH", "EXECUTABLE")
        or not positive_timestamp(episode.get("expires_at_ms"))
        or not positive_timestamp(card.get("evaluated_ms"))
        or card["evaluated_ms"] >= episode["expires_at_ms"]
        or (now_ms is not None and now_ms >= episode["expires_at_ms"])
    ):
        raise BridgeError("REVIEW_CALLBACK_CARD_INVALID")

    mode = normalize_trade_mode(trade_mode)
    effective_revision = (
        revision
        if revision is not None
        else (view.revision if view is not None and view.revision is not None else 1)
    )
    if type(effective_revision) is not int or effective_revision < 1:
        raise BridgeError("INVALID_CARD_REVISION")

    symbol = card.get("symbol")
    if not isinstance(symbol, str) or not _SYMBOL_RE.fullmatch(symbol):
        raise BridgeError("INVALID_CARD_SCHEMA")

    episode_id = stable_id(episode.get("episode_id"), hashed=True)
    card_id = stable_id(card.get("card_id"), hashed=True)

    button_specs: list[tuple[str, str, str, dict[str, Any]]] = []
    for action, label in OPPORTUNITY_TRADE_BUTTONS.items():
        if action in ("WATCH", "SKIP"):
            # Bind watchlist actions with both card_type and standard review fields.
            signed_payload = {
                "card_type": "OPPORTUNITY_CARD",
                "card_format": RENDER_MODE_UNIFIED_PREMIUM_V4,
                "action": action,
                "episode_id": episode_id,
                "card_id": card_id,
                "symbol": symbol,
                "revision": effective_revision,
                "trade_mode": mode,
            }
            btn_type = "default"
        else:
            signed_payload = {
                "card_type": "OPPORTUNITY_CARD",
                "card_format": RENDER_MODE_UNIFIED_PREMIUM_V4,
                "action": action,
                "episode_id": episode_id,
                "card_id": card_id,
                "symbol": symbol,
                "revision": effective_revision,
                "trade_mode": mode,
            }
            btn_type = "primary" if action == "OPEN_POSITION" and mode == TradeMode.SIMULATION.value else "default"
        token = trade_card_action_token(
            signed_payload,
            chat_id=chat_id,
            sender_open_id=sender_open_id,
            signing_key=signing_key,
        )
        button_specs.append((action, label, btn_type, signed_payload | {"action_id": token}))

    notice = _v4_md(
        f"<font color='grey-600'>操作仅生成交易计划预演或观察记录，不直接下单 · TRADE_MODE={mode}</font>",
        text_size="notation",
    )
    rows = [notice, *_button_rows(button_specs, per_row=2)]
    return _insert_before_footer(rendered_v4, rows)


def render_opportunity_trade_card(
    card: dict,
    *,
    chat_id: str | None = None,
    sender_open_id: str | None = None,
    signing_key: bytes | None = None,
    trade_mode: str = DEFAULT_TRADE_MODE,
    allow_synthetic: bool = False,
    **render_kwargs: Any,
) -> dict:
    """Render a JSON 2.0 V4 Opportunity Card and optionally attach HMAC-bound trade buttons."""
    view = build_unified_opportunity_view(card, **render_kwargs)
    rendered = render_opportunity(view, card)
    if any(param is not None for param in (chat_id, sender_open_id, signing_key)):
        rendered = with_opportunity_trade_buttons(
            rendered,
            card,
            chat_id=chat_id or "",
            sender_open_id=sender_open_id or "",
            signing_key=signing_key or b"",
            view=view,
            revision=render_kwargs.get("revision"),
            trade_mode=trade_mode,
            is_historical_demo=bool(render_kwargs.get("is_historical_demo", False)),
            now_ms=render_kwargs.get("now_ms"),
            allow_synthetic=allow_synthetic,
        )
    return {"render_mode": RENDER_MODE_UNIFIED_PREMIUM_V4, "view": view, "card_unified": rendered,
            "card_a": None, "card_b": None, "delivery_label": view.advisory.delivery_label}


# ---------------------------------------------------------------------------
# 2. Position Card (V4)
# ---------------------------------------------------------------------------


def with_position_card_buttons(
    rendered_v4: dict,
    position: Mapping[str, Any] | Any,
    *,
    chat_id: str,
    sender_open_id: str,
    signing_key: bytes,
    trade_mode: str = DEFAULT_TRADE_MODE,
    account_scope: str = "DEFAULT_OFFLINE",
) -> dict:
    """Attach HMAC-bound Position Card actions: ADD/REDUCE/CLOSE/UPDATE_TP_SL/REFRESH."""
    if type(rendered_v4) is not dict or rendered_v4.get("schema") != "2.0" or type(rendered_v4.get("body")) is not dict:
        raise BridgeError("UNIFIED_V4_CARD_REQUIRED")
    mode = normalize_trade_mode(trade_mode)
    symbol = str(get_contract_field(position, "symbol") or "")
    if not _SYMBOL_RE.fullmatch(symbol):
        raise BridgeError("TRADE_POSITION_CARD_INVALID")
    position_side = str(get_contract_field(position, "position_side") or get_contract_field(position, "side") or "BOTH").upper()
    if position_side not in {"LONG", "SHORT", "BOTH"}:
        raise BridgeError("TRADE_POSITION_CARD_INVALID")
    position_id = str(get_contract_field(position, "position_id") or digest(["pos", account_scope, symbol, position_side])[:24])
    stable_id(position_id)
    if not _ACCOUNT_SCOPE_RE.fullmatch(account_scope):
        raise BridgeError("TRADE_ACCOUNT_SCOPE_INVALID")

    specs: list[tuple[str, str, str, dict[str, Any]]] = []
    for action, label in POSITION_CARD_BUTTONS.items():
        signed_payload = {
            "card_type": "POSITION_CARD",
            "card_format": RENDER_MODE_UNIFIED_PREMIUM_V4,
            "action": action,
            "position_id": position_id,
            "symbol": symbol,
            "position_side": position_side,
            "account_scope": account_scope,
            "trade_mode": mode,
        }
        token = trade_card_action_token(
            signed_payload,
            chat_id=chat_id,
            sender_open_id=sender_open_id,
            signing_key=signing_key,
        )
        btn_type = "danger" if action == "CLOSE_POSITION" else "default"
        specs.append((action, label, btn_type, signed_payload | {"action_id": token}))

    rows = [
        _v4_md(
            f"<font color='grey-600'>持仓操作仅生成预演确认卡或只读刷新，不直接下单 · TRADE_MODE={mode}</font>",
            text_size="notation",
        ),
        *_button_rows(specs[:4], per_row=2),
        *_button_rows(specs[4:], per_row=1),
    ]
    return _insert_before_footer(rendered_v4, rows)


def render_position_card(
    position: Mapping[str, Any] | Any,
    *,
    trade_mode: str = DEFAULT_TRADE_MODE,
    account_scope: str = "DEFAULT_OFFLINE",
    chat_id: str | None = None,
    sender_open_id: str | None = None,
    signing_key: bytes | None = None,
    now_ms: int | None = None,
) -> dict:
    """Render a JSON 2.0 V4 Position Card with optional HMAC-bound action buttons."""
    mode = normalize_trade_mode(trade_mode)
    symbol = str(get_contract_field(position, "symbol") or "")
    if not _SYMBOL_RE.fullmatch(symbol):
        raise BridgeError("TRADE_POSITION_CARD_INVALID")
    side = str(get_contract_field(position, "side") or get_contract_field(position, "direction") or "").upper()
    if side not in {"LONG", "SHORT"}:
        raise BridgeError("TRADE_POSITION_CARD_INVALID")
    position_side = str(get_contract_field(position, "position_side") or side).upper()
    qty = _positive_decimal_str(get_contract_field(position, "quantity"), allow_zero=False)
    entry_price = _positive_decimal_str(get_contract_field(position, "entry_price"), allow_zero=False)
    mark_price = get_contract_field(position, "mark_price")
    liq_price = get_contract_field(position, "liquidation_price")
    unrealized_pnl = get_contract_field(position, "unrealized_pnl")
    leverage = get_contract_field(position, "leverage")
    sl_price = get_contract_field(position, "sl_price")
    tp_price = get_contract_field(position, "tp_price")
    protection_status = str(get_contract_field(position, "protection_status") or "UNKNOWN")
    updated_ms = get_contract_field(position, "updated_at_ms") or now_ms

    template = "green" if side == "LONG" else "orange"
    if protection_status in {"UNPROTECTED", "PROTECTION_UNKNOWN", "UNDER_PROTECTED"}:
        template = "red"

    pnl_str = format_tick_decimal(unrealized_pnl) if unrealized_pnl is not None else "未提供"
    pnl_color = "grey-950"
    if unrealized_pnl is not None:
        try:
            pnl_dec = Decimal(str(unrealized_pnl))
            pnl_color = "green" if pnl_dec > 0 else ("red" if pnl_dec < 0 else "grey-950")
        except InvalidOperation:
            pass

    kpi_row = {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "6px",
        "columns": [
            _v4_kpi_column("持仓数量", format_tick_decimal(qty, grouping=False), f"{_safe_text(side)} · {leverage or '未标注'}x", bg="cus-0"),
            _v4_kpi_column("开仓均价", format_tick_decimal(entry_price), f"标记 {format_tick_decimal(mark_price)}", bg="cus-0"),
            _v4_kpi_column("未实现盈亏", pnl_str, f"强平 {format_tick_decimal(liq_price)}", bg="cus-2" if pnl_color == "green" else ("cus-1" if pnl_color == "red" else "cus-0"), value_color=pnl_color),
        ],
    }

    details = _v4_collapsible(
        "保护单与持仓详情",
        [
            _v4_kv_row("持仓方向 / 模式", f"{_safe_text(side)} / {_safe_text(position_side)}"),
            _v4_kv_row("保护状态", _safe_text(protection_status)),
            _v4_kv_row("止损价 (SL)", format_tick_decimal(sl_price)),
            _v4_kv_row("止盈价 (TP)", format_tick_decimal(tp_price)),
            _v4_kv_row("账户范围", _safe_text(account_scope)),
            _v4_kv_row("快照时间", utc8_compact(updated_ms)),
        ],
    )

    footer = _v4_md(
        f"<font color='grey-600'>QUANT · 持仓卡 · {utc8_short(updated_ms)} · TRADE_MODE={mode}</font>",
        text_size="notation",
        text_align="center",
    )

    rendered = {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "style": {"color": {k: dict(v) for k, v in V4_STYLE_COLORS.items()}},
        },
        "header": {
            "template": template,
            "title": {"tag": "plain_text", "content": f"{symbol}  ·  持仓  ·  {side}"},
            "subtitle": {"tag": "plain_text", "content": f"V4 Position Card · 保护状态：{_safe_text(protection_status)}"},
        },
        "body": {
            "direction": "vertical",
            "padding": "12px 12px 12px 12px",
            "vertical_spacing": "8px",
            "elements": [
                _trade_mode_banner_elements(mode),
                kpi_row,
                details,
                footer,
            ],
        },
    }

    if any(param is not None for param in (chat_id, sender_open_id, signing_key)):
        rendered = with_position_card_buttons(
            rendered,
            position,
            chat_id=chat_id or "",
            sender_open_id=sender_open_id or "",
            signing_key=signing_key or b"",
            trade_mode=mode,
            account_scope=account_scope,
        )
    return rendered


# ---------------------------------------------------------------------------
# 3. Order Card (V4)
# ---------------------------------------------------------------------------


def with_order_card_buttons(
    rendered_v4: dict,
    order: Mapping[str, Any] | Any,
    *,
    chat_id: str,
    sender_open_id: str,
    signing_key: bytes,
    trade_mode: str = DEFAULT_TRADE_MODE,
    account_scope: str = "DEFAULT_OFFLINE",
) -> dict:
    """Attach HMAC-bound Order Card actions: AMEND_ORDER, CANCEL_ORDER, REFRESH_ORDER."""
    if type(rendered_v4) is not dict or rendered_v4.get("schema") != "2.0" or type(rendered_v4.get("body")) is not dict:
        raise BridgeError("UNIFIED_V4_CARD_REQUIRED")
    mode = normalize_trade_mode(trade_mode)
    symbol = str(get_contract_field(order, "symbol") or "")
    if not _SYMBOL_RE.fullmatch(symbol):
        raise BridgeError("TRADE_ORDER_CARD_INVALID")
    client_order_id = str(get_contract_field(order, "client_order_id") or "")
    if not client_order_id:
        raise BridgeError("TRADE_ORDER_CARD_INVALID")
    stable_id(client_order_id)
    exchange_order_id = get_contract_field(order, "exchange_order_id")
    if exchange_order_id is not None:
        stable_id(str(exchange_order_id))
    if not _ACCOUNT_SCOPE_RE.fullmatch(account_scope):
        raise BridgeError("TRADE_ACCOUNT_SCOPE_INVALID")

    specs: list[tuple[str, str, str, dict[str, Any]]] = []
    for action, label in ORDER_CARD_BUTTONS.items():
        signed_payload: dict[str, Any] = {
            "card_type": "ORDER_CARD",
            "card_format": RENDER_MODE_UNIFIED_PREMIUM_V4,
            "action": action,
            "symbol": symbol,
            "client_order_id": client_order_id,
            "account_scope": account_scope,
            "trade_mode": mode,
        }
        if exchange_order_id is not None:
            signed_payload["exchange_order_id"] = str(exchange_order_id)
        token = trade_card_action_token(
            signed_payload,
            chat_id=chat_id,
            sender_open_id=sender_open_id,
            signing_key=signing_key,
        )
        btn_type = "danger" if action == "CANCEL_ORDER" else "default"
        specs.append((action, label, btn_type, signed_payload | {"action_id": token}))

    rows = [
        _v4_md(
            f"<font color='grey-600'>改单/撤单均需 Owner 二次确认，不直接提交 · TRADE_MODE={mode}</font>",
            text_size="notation",
        ),
        *_button_rows(specs, per_row=3),
    ]
    return _insert_before_footer(rendered_v4, rows)


def render_order_card(
    order: Mapping[str, Any] | Any,
    *,
    trade_mode: str = DEFAULT_TRADE_MODE,
    account_scope: str = "DEFAULT_OFFLINE",
    chat_id: str | None = None,
    sender_open_id: str | None = None,
    signing_key: bytes | None = None,
    now_ms: int | None = None,
) -> dict:
    """Render a JSON 2.0 V4 Order Card distinguishing ACKNOWLEDGED from FILLED."""
    mode = normalize_trade_mode(trade_mode)
    symbol = str(get_contract_field(order, "symbol") or "")
    if not _SYMBOL_RE.fullmatch(symbol):
        raise BridgeError("TRADE_ORDER_CARD_INVALID")
    client_order_id = str(get_contract_field(order, "client_order_id") or "")
    if not client_order_id:
        raise BridgeError("TRADE_ORDER_CARD_INVALID")
    side = str(get_contract_field(order, "side") or "").upper()
    if side not in {"BUY", "SELL"}:
        raise BridgeError("TRADE_ORDER_CARD_INVALID")
    order_type = str(get_contract_field(order, "order_type") or "LIMIT").upper()
    raw_state = str(get_contract_field(order, "state") or get_contract_field(order, "status") or "UNKNOWN").upper()
    tag_color, state_label = _ORDER_STATE_LABELS.get(raw_state, ("red", f"状态 {_safe_text(raw_state)}"))

    qty = _positive_decimal_str(get_contract_field(order, "quantity"), allow_zero=False)
    exec_qty = get_contract_field(order, "executed_qty")
    price = get_contract_field(order, "price")
    stop_price = get_contract_field(order, "stop_price")
    reduce_only = bool(get_contract_field(order, "reduce_only", False))
    is_algo = bool(get_contract_field(order, "is_algo", False))
    time_in_force = get_contract_field(order, "time_in_force")
    exchange_order_id = get_contract_field(order, "exchange_order_id")
    intent_id = get_contract_field(order, "intent_id")
    updated_ms = get_contract_field(order, "updated_at_ms") or now_ms

    template = "green" if raw_state == "FILLED" else ("red" if raw_state in {"REJECTED", "UNKNOWN"} else "blue")
    price_display = format_tick_decimal(price) if price is not None else ("市价 MARKET" if order_type == "MARKET" else "未指定")

    kpi_row = {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "6px",
        "columns": [
            _v4_kpi_column("委托数量 / 已成交", format_tick_decimal(qty, grouping=False), f"已成交 {format_tick_decimal(exec_qty, grouping=False) if exec_qty is not None else '0'}", bg="cus-0"),
            _v4_kpi_column("委托价 / 触发价", price_display, f"触发 {format_tick_decimal(stop_price)}" if stop_price is not None else f"{order_type} · {'ALGO' if is_algo else 'NORMAL'}", bg="cus-0"),
        ],
    }

    state_tag = _v4_md(
        f'<text_tag color="{tag_color}">{state_label}</text_tag> '
        f'<text_tag color="neutral">{"只减仓 reduce_only" if reduce_only else "可增仓"}</text_tag> '
        f'<text_tag color="neutral">{"算法单 /fapi/v1/algoOrder" if is_algo else "普通单 /fapi/v1/order"}</text_tag>',
        text_size="notation",
    )

    audit_panel = _v4_collapsible(
        "委托标识与路由详情",
        [
            _v4_kv_row("Client Order ID", _safe_text(client_order_id, bound_id=True)),
            _v4_kv_row("Exchange Order ID", _safe_text(exchange_order_id, bound_id=True) if exchange_order_id is not None else "PENDING"),
            _v4_kv_row("Intent ID", _safe_text(intent_id, bound_id=True) if intent_id is not None else "UNAVAILABLE"),
            _v4_kv_row("方向 / 类型", f"{side} · {order_type}"),
            _v4_kv_row("有效期 (TIF)", _safe_text(time_in_force) if time_in_force else "N/A"),
            _v4_kv_row("账户范围", _safe_text(account_scope)),
            _v4_kv_row("更新时间", utc8_compact(updated_ms)),
        ],
    )

    footer = _v4_md(
        f"<font color='grey-600'>QUANT · 委托卡 · {utc8_short(updated_ms)} · TRADE_MODE={mode}</font>",
        text_size="notation",
        text_align="center",
    )

    rendered = {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "style": {"color": {k: dict(v) for k, v in V4_STYLE_COLORS.items()}},
        },
        "header": {
            "template": template,
            "title": {"tag": "plain_text", "content": f"{symbol}  ·  委托  ·  {side} {order_type}"},
            "subtitle": {"tag": "plain_text", "content": f"V4 Order Card · {raw_state}"},
        },
        "body": {
            "direction": "vertical",
            "padding": "12px 12px 12px 12px",
            "vertical_spacing": "8px",
            "elements": [
                _trade_mode_banner_elements(mode),
                state_tag,
                kpi_row,
                audit_panel,
                footer,
            ],
        },
    }

    if any(param is not None for param in (chat_id, sender_open_id, signing_key)):
        rendered = with_order_card_buttons(
            rendered,
            order,
            chat_id=chat_id or "",
            sender_open_id=sender_open_id or "",
            signing_key=signing_key or b"",
            trade_mode=mode,
            account_scope=account_scope,
        )
    return rendered


# ---------------------------------------------------------------------------
# 4. Trade Confirmation / Preview Card (V4)
# ---------------------------------------------------------------------------


def _format_leg_summary(leg: Any, index: int) -> dict:
    role = str(get_contract_field(leg, "leg_role") or get_contract_field(leg, "role") or f"LEG_{index + 1}").upper()
    side = str(get_contract_field(leg, "side") or "")
    order_type = str(get_contract_field(leg, "order_type") or "")
    qty = format_tick_decimal(get_contract_field(leg, "quantity"), grouping=False)
    price = get_contract_field(leg, "price")
    stop_price = get_contract_field(leg, "stop_price")
    reduce_only = bool(get_contract_field(leg, "reduce_only", False))
    is_algo = bool(get_contract_field(leg, "is_algo", False))
    tif = get_contract_field(leg, "time_in_force")

    parts = [f"{side} {order_type}", f"数量 {qty}"]
    if price is not None:
        parts.append(f"价格 {format_tick_decimal(price)}")
    if stop_price is not None:
        parts.append(f"触发 {format_tick_decimal(stop_price)}")
    if reduce_only:
        parts.append("reduce_only")
    if is_algo:
        parts.append("ALGO")
    if tif:
        parts.append(str(tif))
    return _v4_kv_row(f"腿 #{index + 1} · {_safe_text(role)}", " · ".join(parts))


def with_trade_confirmation_buttons(
    rendered_v4: dict,
    intent: TradeIntentLike | Mapping[str, Any],
    order_plan: OrderPlanLike | Mapping[str, Any],
    *,
    chat_id: str,
    sender_open_id: str,
    signing_key: bytes,
    trade_mode: str = DEFAULT_TRADE_MODE,
    expires_at_ms: int | None = None,
) -> dict:
    """Attach HMAC-bound Owner confirmation buttons bound to (intent_id, revision, plan_sha256)."""
    if type(rendered_v4) is not dict or rendered_v4.get("schema") != "2.0" or type(rendered_v4.get("body")) is not dict:
        raise BridgeError("UNIFIED_V4_CARD_REQUIRED")
    mode = normalize_trade_mode(trade_mode)

    intent_id = str(get_contract_field(intent, "intent_id") or "")
    stable_id(intent_id)
    revision = get_contract_field(intent, "revision")
    if type(revision) is not int or revision < 1:
        raise BridgeError("TRADE_INTENT_REVISION_INVALID")
    symbol = str(get_contract_field(intent, "symbol") or "")
    if not _SYMBOL_RE.fullmatch(symbol):
        raise BridgeError("TRADE_INTENT_SYMBOL_INVALID")
    trade_action = str(get_contract_field(intent, "action") or "")
    if trade_action not in {a.value for a in TradeAction}:
        raise BridgeError("TRADE_INTENT_ACTION_INVALID")
    account_scope = str(get_contract_field(intent, "account_scope") or "")
    if not _ACCOUNT_SCOPE_RE.fullmatch(account_scope):
        raise BridgeError("TRADE_ACCOUNT_SCOPE_INVALID")
    plan_sha256 = str(get_contract_field(order_plan, "plan_sha256") or "")
    if not sha256_text(plan_sha256):
        raise BridgeError("TRADE_PLAN_DIGEST_INVALID")
    plan_valid = bool(get_contract_field(order_plan, "valid", False))

    if expires_at_ms is not None and not positive_timestamp(expires_at_ms):
        raise BridgeError("TRADE_CONFIRMATION_EXPIRY_INVALID")

    base_binding: dict[str, Any] = {
        "card_type": "TRADE_CONFIRMATION_CARD",
        "card_format": RENDER_MODE_UNIFIED_PREMIUM_V4,
        "intent_id": intent_id,
        "revision": revision,
        "plan_sha256": plan_sha256,
        "symbol": symbol,
        "trade_action": trade_action,
        "account_scope": account_scope,
        "trade_mode": mode,
    }
    episode_id = get_contract_field(intent, "episode_id")
    if episode_id is not None:
        base_binding["episode_id"] = stable_id(str(episode_id))
    if expires_at_ms is not None:
        base_binding["expires_at_ms"] = expires_at_ms

    button_specs: list[tuple[str, str, str, dict[str, Any]]] = []
    for action, default_label in CONFIRMATION_CARD_BUTTONS.items():
        if action == "CONFIRM_TRADE_PLAN" and not plan_valid:
            continue
        if action == "CONFIRM_TRADE_PLAN":
            if mode == TradeMode.DISABLED.value:
                label = "确认预演（DISABLED 拦截）"
                btn_type = "default"
            elif mode == TradeMode.SIMULATION.value:
                label = "确认仿真执行（SIMULATION）"
                btn_type = "primary"
            else:
                label = "Owner 确认执行（LIVE）"
                btn_type = "danger"
        else:
            label = default_label
            btn_type = "default"
        signed_payload = base_binding | {"action": action}
        token_id = trade_confirmation_token_id(
            signed_payload,
            chat_id=chat_id,
            sender_open_id=sender_open_id,
            signing_key=signing_key,
        )
        button_specs.append((action, label, btn_type, signed_payload | {"callback_token_id": token_id}))

    note_text = (
        "校验未通过：已禁用确认按钮，仅可修改或取消草稿。"
        if not plan_valid
        else (
            f"仅已鉴权 Owner 点击确认才会向协调器提交 · 绑定 intent_id={intent_id} rev={revision} · TRADE_MODE={mode}"
        )
    )
    rows = [
        _v4_md(f"<font color='grey-600'>{note_text}</font>", text_size="notation"),
        *_button_rows(button_specs, per_row=len(button_specs) or 1),
    ]
    return _insert_before_footer(rendered_v4, rows)


def render_trade_confirmation_card(
    intent: TradeIntentLike | Mapping[str, Any],
    order_plan: OrderPlanLike | Mapping[str, Any],
    *,
    trade_mode: str = DEFAULT_TRADE_MODE,
    chat_id: str | None = None,
    sender_open_id: str | None = None,
    signing_key: bytes | None = None,
    expires_at_ms: int | None = None,
) -> dict:
    """Render a JSON 2.0 V4 Trade Confirmation / Preview Card.

    Explicitly displays intent_id, revision, plan_sha256, normalized entry/TP/SL
    legs, estimated_fee, estimated_risk_r, and TradeMode banner (DISABLED /
    SIMULATION clearly labeled). Rendering NEVER executes an order.
    """
    mode = normalize_trade_mode(trade_mode)
    intent_id = str(get_contract_field(intent, "intent_id") or "")
    stable_id(intent_id)
    revision = get_contract_field(intent, "revision")
    if type(revision) is not int or revision < 1:
        raise BridgeError("TRADE_INTENT_REVISION_INVALID")
    source = str(get_contract_field(intent, "source") or "")
    if source not in TRADE_INTENT_SOURCES:
        raise BridgeError("TRADE_INTENT_SOURCE_INVALID")
    symbol = str(get_contract_field(intent, "symbol") or "")
    if not _SYMBOL_RE.fullmatch(symbol):
        raise BridgeError("TRADE_INTENT_SYMBOL_INVALID")
    action = str(get_contract_field(intent, "action") or "")
    if action not in {a.value for a in TradeAction}:
        raise BridgeError("TRADE_INTENT_ACTION_INVALID")
    side = str(get_contract_field(intent, "side") or "").upper()
    if side not in {"BUY", "SELL"}:
        raise BridgeError("TRADE_INTENT_SIDE_INVALID")
    order_type = str(get_contract_field(intent, "order_type") or "").upper()
    if not order_type:
        raise BridgeError("TRADE_INTENT_ORDER_TYPE_INVALID")
    quantity = _positive_decimal_str(get_contract_field(intent, "quantity"), allow_zero=False)
    price = get_contract_field(intent, "price")
    sl_price = get_contract_field(intent, "sl_price")
    tp_targets = get_contract_field(intent, "tp_targets") or ()
    account_scope = str(get_contract_field(intent, "account_scope") or "")
    if not _ACCOUNT_SCOPE_RE.fullmatch(account_scope):
        raise BridgeError("TRADE_ACCOUNT_SCOPE_INVALID")
    created_at_ms = get_contract_field(intent, "created_at_ms")
    if not positive_timestamp(created_at_ms):
        raise BridgeError("TRADE_INTENT_TIMESTAMP_INVALID")
    episode_id = get_contract_field(intent, "episode_id")

    plan_sha256 = str(get_contract_field(order_plan, "plan_sha256") or "")
    if not sha256_text(plan_sha256):
        raise BridgeError("TRADE_PLAN_DIGEST_INVALID")
    legs = tuple(get_contract_field(order_plan, "legs") or ())
    risk_direction = str(get_contract_field(order_plan, "risk_direction") or "INCREASING").upper()
    if risk_direction not in RISK_DIRECTIONS:
        raise BridgeError("TRADE_PLAN_RISK_DIRECTION_INVALID")
    entry_action = str(get_contract_field(intent, "action")) in {"OPEN_POSITION", "ADD_POSITION"}
    fee_label = "预计入场手续费 (estimated_fee)" if entry_action else "预计订单手续费 (estimated_fee)"
    estimated_fee = get_contract_field(order_plan, "estimated_fee")
    estimated_risk_r = get_contract_field(order_plan, "estimated_risk_r")
    reward_risk_ratio = get_contract_field(order_plan, "reward_risk_ratio")
    account_mode = str(get_contract_field(order_plan, "account_mode") or "UNKNOWN")
    position_mode = str(get_contract_field(order_plan, "position_mode") or "UNKNOWN")
    plan_valid = bool(get_contract_field(order_plan, "valid", False))
    rejection_reasons = tuple(str(r) for r in (get_contract_field(order_plan, "rejection_reasons") or ()))

    if not plan_valid:
        template = "red"
    elif mode == TradeMode.DISABLED.value:
        template = "orange"
    elif mode == TradeMode.SIMULATION.value:
        template = "blue"
    else:
        template = "carmine"

    action_label = _TRADE_ACTION_LABELS.get(action, _safe_text(action))
    if estimated_fee is None or str(estimated_fee).strip().upper() in {"", "UNAVAILABLE"}:
        fee_text = "UNAVAILABLE"
    else:
        fee_text = f"{format_tick_decimal(estimated_fee)} USDT"
    if estimated_risk_r is None or str(estimated_risk_r).strip().upper() in {"", "UNAVAILABLE"}:
        risk_r_text = "UNAVAILABLE"
    else:
        risk_r_text = f"{format_tick_decimal(estimated_risk_r)}R"
    if reward_risk_ratio is None or str(reward_risk_ratio).strip().upper() in {"", "UNAVAILABLE"}:
        rr_text = "UNAVAILABLE"
    else:
        rr_text = f"{format_tick_decimal(reward_risk_ratio)}:1"
    entry_price_text = format_tick_decimal(price) if price is not None else ("市价 MARKET" if order_type == "MARKET" else "未指定")

    kpi_risk_sub = f"预估风险 {risk_r_text}"
    if rr_text != "UNAVAILABLE":
        kpi_risk_sub += f" · 盈亏比 {rr_text}"
    kpi_risk_sub += f" · {risk_direction}"

    kpi_row = {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "6px",
        "columns": [
            _v4_kpi_column("标的 / 动作", f"{symbol}", f"{side} · {action}", bg="cus-0", value_size="heading-3"),
            _v4_kpi_column("数量 / 入场价", format_tick_decimal(quantity, grouping=False), f"{order_type} · {entry_price_text}", bg="cus-0", value_size="heading-3"),
            _v4_kpi_column("预计费用 / 风险", fee_text, kpi_risk_sub, bg="cus-3" if plan_valid else "cus-1", value_size="heading-3"),
        ],
    }

    binding_section = [
        _v4_md("**确认绑定标识（不可篡改）**", text_size="heading-4"),
        _v4_kv_row("intent_id", _safe_text(intent_id, bound_id=True), bold_value=True),
        _v4_kv_row("revision", f"rev {revision}", bold_value=True),
        _v4_kv_row("plan_sha256", _safe_text(plan_sha256, bound_id=True)),
        _v4_kv_row("来源 / 账户范围", f"{source} · {_safe_text(account_scope)}"),
        _v4_kv_row("账户模式 / 持仓模式", f"{_safe_text(account_mode)} / {_safe_text(position_mode)}"),
        _v4_kv_row(fee_label, fee_text),
        _v4_kv_row("止损价格风险 R（不含手续费、滑点和资金费）(estimated_risk_r)", risk_r_text),
    ]
    if rr_text != "UNAVAILABLE":
        binding_section.append(_v4_kv_row("预计盈亏比 (reward_risk_ratio)", rr_text))

    leg_elements: list[dict] = [_v4_md(f"**规范化订单腿（共 {len(legs)} 条）**", text_size="heading-4")]
    if legs:
        for idx, leg in enumerate(legs):
            leg_elements.append(_format_leg_summary(leg, idx))
    else:
        leg_elements.append(_v4_md("<font color='grey-600'>无规范化订单腿（UNAVAILABLE）</font>", text_size="notation"))

    tp_summary = "无"
    if tp_targets:
        tp_parts = []
        for idx, tp in enumerate(tp_targets):
            if isinstance(tp, Mapping):
                lbl = tp.get("label") or f"TP{idx + 1}"
                tp_parts.append(f"{_safe_text(lbl)}={format_tick_decimal(tp.get('price'))}")
            else:
                tp_parts.append(f"TP{idx + 1}={format_tick_decimal(tp)}")
        tp_summary = " · ".join(tp_parts)

    validation_lines = [
        _v4_kv_row("计划校验状态", "VALID" if plan_valid else "REJECTED", value_color="green" if plan_valid else "red", bold_value=True),
        _v4_kv_row("风险方向", risk_direction),
        _v4_kv_row("止损价 (SL)", format_tick_decimal(sl_price)),
        _v4_kv_row("止盈目标 (TP)", tp_summary),
        _v4_kv_row("关联 Episode ID", _safe_text(episode_id, bound_id=True) if episode_id else "NONE"),
        _v4_kv_row("创建时间", utc8_compact(created_at_ms)),
    ]
    if expires_at_ms is not None:
        validation_lines.append(_v4_kv_row("确认有效期至", utc8_compact(expires_at_ms)))
    if rejection_reasons:
        reasons_md = "\n".join(f"• {_escape_v4_text(reason, max_len=200)}" for reason in rejection_reasons)
        validation_lines.append(_v4_md(f"<font color='red'>**拒绝原因**\n{reasons_md}</font>", text_size="notation"))

    audit_panel = _v4_collapsible("计划校验与风控审计", validation_lines)

    footer = _v4_md(
        f"<font color='grey-600'>QUANT · 交易确认预演卡 · intent={intent_id} rev={revision} · TRADE_MODE={mode}</font>",
        text_size="notation",
        text_align="center",
    )

    body_elements: list[dict] = [
        _trade_mode_banner_elements(mode, extra_note=f"intent_id={intent_id} · rev={revision}"),
        kpi_row,
        {"tag": "hr"},
        *binding_section,
        {"tag": "hr"},
        *leg_elements,
        audit_panel,
        footer,
    ]

    rendered = {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "style": {"color": {k: dict(v) for k, v in V4_STYLE_COLORS.items()}},
        },
        "header": {
            "template": template,
            "title": {"tag": "plain_text", "content": f"交易确认预演  ·  {symbol}  ·  {action_label}"},
            "subtitle": {"tag": "plain_text", "content": f"TradeMode={mode} · intent={intent_id} · rev {revision}"},
        },
        "body": {
            "direction": "vertical",
            "padding": "12px 12px 12px 12px",
            "vertical_spacing": "8px",
            "elements": body_elements,
        },
    }

    if any(param is not None for param in (chat_id, sender_open_id, signing_key)):
        rendered = with_trade_confirmation_buttons(
            rendered,
            intent,
            order_plan,
            chat_id=chat_id or "",
            sender_open_id=sender_open_id or "",
            signing_key=signing_key or b"",
            trade_mode=mode,
            expires_at_ms=expires_at_ms,
        )
    return rendered
