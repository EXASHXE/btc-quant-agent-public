"""Frozen shared trade execution contracts and transport structural protocols (TRADE-01B).

Implements the frozen shared interface lock from TRADE_EXECUTION_CONTRACT.md (§2, §3, §4).
Does not import or depend on quant_transport.trade_transport (built in parallel by TRADE-01A).
"""

from __future__ import annotations

import hmac
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields, is_dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from quant_core.model import digest

from ._primitives import BridgeError

TRADE_MODE_DEFAULT = "DISABLED"
TRADE_API_KEY_DEFAULT = "NOT_CONFIGURED"
LIVE_TRADING_DEFAULT = False
AUTONOMOUS_TRADING_DEFAULT = False

_SAFE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_SYMBOL_RE = re.compile(r"[A-Z0-9]{2,20}USDT")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_DECIMAL_RE = re.compile(r"[+-]?[0-9]{1,30}(?:\.[0-9]{1,30})?")
_VALID_SIDES = frozenset({"BUY", "SELL"})
_VALID_POSITION_SIDES = frozenset({"BOTH", "LONG", "SHORT"})


class TradeMode(StrEnum):
    DISABLED = "DISABLED"
    SIMULATION = "SIMULATION"
    LIVE_OWNER_CONFIRMED = "LIVE_OWNER_CONFIRMED"


DEFAULT_TRADE_MODE = TradeMode.DISABLED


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


class TradeIntentSource(StrEnum):
    OPPORTUNITY_CARD = "OPPORTUNITY_CARD"
    POSITION_CARD = "POSITION_CARD"
    ORDER_CARD = "ORDER_CARD"
    NL_DRAFT = "NL_DRAFT"


VALID_INTENT_SOURCES = frozenset(source.value for source in TradeIntentSource)
TRADE_INTENT_SOURCES = VALID_INTENT_SOURCES
LIVE_TRADING_ENABLED = LIVE_TRADING_DEFAULT
AUTONOMOUS_TRADING_ENABLED = AUTONOMOUS_TRADING_DEFAULT
TRADE_API_KEY_STATUS = TRADE_API_KEY_DEFAULT

TERMINAL_ORDER_STATES = frozenset(
    {
        TradeOrderState.FILLED,
        TradeOrderState.CANCELED,
        TradeOrderState.EXPIRED,
        TradeOrderState.REJECTED,
    }
)

RECONCILABLE_ORDER_STATES = frozenset(
    {
        TradeOrderState.SUBMITTING,
        TradeOrderState.UNKNOWN,
        TradeOrderState.ACKNOWLEDGED,
        TradeOrderState.PARTIALLY_FILLED,
    }
)

ALLOWED_STATE_TRANSITIONS: dict[TradeOrderState | None, frozenset[TradeOrderState]] = {
    None: frozenset({TradeOrderState.DRAFT, TradeOrderState.PREVIEWED, TradeOrderState.SUBMITTING}),
    TradeOrderState.DRAFT: frozenset({TradeOrderState.PREVIEWED, TradeOrderState.REJECTED}),
    TradeOrderState.PREVIEWED: frozenset({TradeOrderState.CONFIRMED, TradeOrderState.REJECTED}),
    TradeOrderState.CONFIRMED: frozenset(
        {
            TradeOrderState.SUBMITTING,
            TradeOrderState.ACKNOWLEDGED,
            TradeOrderState.PARTIALLY_FILLED,
            TradeOrderState.FILLED,
            TradeOrderState.CANCELED,
            TradeOrderState.UNKNOWN,
            TradeOrderState.REJECTED,
        }
    ),
    TradeOrderState.SUBMITTING: frozenset(
        {
            TradeOrderState.ACKNOWLEDGED,
            TradeOrderState.PARTIALLY_FILLED,
            TradeOrderState.FILLED,
            TradeOrderState.CANCELED,
            TradeOrderState.EXPIRED,
            TradeOrderState.UNKNOWN,
            TradeOrderState.REJECTED,
        }
    ),
    TradeOrderState.UNKNOWN: frozenset(
        {
            TradeOrderState.ACKNOWLEDGED,
            TradeOrderState.PARTIALLY_FILLED,
            TradeOrderState.FILLED,
            TradeOrderState.CANCELED,
            TradeOrderState.EXPIRED,
            TradeOrderState.UNKNOWN,
            TradeOrderState.REJECTED,
        }
    ),
    TradeOrderState.ACKNOWLEDGED: frozenset(
        {
            TradeOrderState.ACKNOWLEDGED,
            TradeOrderState.PARTIALLY_FILLED,
            TradeOrderState.FILLED,
            TradeOrderState.CANCELED,
            TradeOrderState.EXPIRED,
            TradeOrderState.UNKNOWN,
            TradeOrderState.REJECTED,
        }
    ),
    TradeOrderState.PARTIALLY_FILLED: frozenset(
        {
            TradeOrderState.PARTIALLY_FILLED,
            TradeOrderState.FILLED,
            TradeOrderState.CANCELED,
            TradeOrderState.EXPIRED,
            TradeOrderState.UNKNOWN,
        }
    ),
    TradeOrderState.FILLED: frozenset({TradeOrderState.FILLED}),
    TradeOrderState.CANCELED: frozenset({TradeOrderState.CANCELED}),
    TradeOrderState.EXPIRED: frozenset({TradeOrderState.EXPIRED}),
    TradeOrderState.REJECTED: frozenset({TradeOrderState.REJECTED}),
}


def is_valid_state_transition(from_state: TradeOrderState | None, to_state: TradeOrderState) -> bool:
    """Return True if transitioning from_state -> to_state is allowed by the state machine."""
    return to_state in ALLOWED_STATE_TRANSITIONS.get(from_state, frozenset())


class TradeExecutionError(BridgeError):
    """Structured fail-closed error for trade contract, store, or coordinator violations."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.detail = detail

    def __str__(self) -> str:
        return f"{self.code}: {self.detail}" if self.detail else self.code


def _require(condition: object, code: str, detail: str = "") -> None:
    if not condition:
        raise TradeExecutionError(code, detail)


def canonical_decimal_str(value: str | Decimal | int | None, field_name: str, *, allow_none: bool = False) -> str | None:
    if value is None:
        _require(allow_none, "TRADE_CONTRACT_DECIMAL_REQUIRED", field_name)
        return None
    if isinstance(value, bool):
        raise TradeExecutionError("TRADE_CONTRACT_INVALID_DECIMAL", field_name)
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, str):
        _require(bool(_DECIMAL_RE.fullmatch(value)), "TRADE_CONTRACT_INVALID_DECIMAL", field_name)
        try:
            dec = Decimal(value)
        except InvalidOperation as exc:
            raise TradeExecutionError("TRADE_CONTRACT_INVALID_DECIMAL", field_name) from exc
    else:
        raise TradeExecutionError("TRADE_CONTRACT_INVALID_DECIMAL", field_name)
    _require(dec.is_finite(), "TRADE_CONTRACT_INVALID_DECIMAL", field_name)
    if dec == 0:
        return "0"
    rendered = format(dec, "f")
    return rendered.rstrip("0").rstrip(".") if "." in rendered else rendered


def _check_safe_id(value: object, field_name: str) -> str:
    _require(isinstance(value, str) and bool(_SAFE_ID_RE.fullmatch(value)), "TRADE_CONTRACT_INVALID_ID", field_name)
    return value  # type: ignore[return-value]


def _check_timestamp_ms(value: object, field_name: str) -> int:
    _require(type(value) is int and 0 < value < 2**63, "TRADE_CONTRACT_INVALID_TIMESTAMP", field_name)
    return value  # type: ignore[return-value]


def _normalize_tp_targets(raw: Any) -> tuple[dict[str, Any], ...]:
    if raw is None:
        return ()
    _require(isinstance(raw, (list, tuple)), "TRADE_CONTRACT_INVALID_TP_TARGETS")
    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(raw):
        if isinstance(item, str):
            item = {"price": item}
        _require(isinstance(item, dict), "TRADE_CONTRACT_INVALID_TP_TARGETS", f"tp_targets[{idx}]")
        _require("price" in item, "TRADE_CONTRACT_INVALID_TP_TARGETS", f"tp_targets[{idx}].price")
        entry: dict[str, Any] = {
            "price": canonical_decimal_str(item["price"], f"tp_targets[{idx}].price"),
        }
        if "quantity" in item and item["quantity"] is not None:
            entry["quantity"] = canonical_decimal_str(item["quantity"], f"tp_targets[{idx}].quantity")
        if "fraction" in item and item["fraction"] is not None:
            entry["fraction"] = canonical_decimal_str(item["fraction"], f"tp_targets[{idx}].fraction")
        if "label" in item and item["label"] is not None:
            _require(isinstance(item["label"], str) and 1 <= len(item["label"]) <= 32, "TRADE_CONTRACT_INVALID_TP_TARGETS")
            entry["label"] = item["label"]
        normalized.append(entry)
    return tuple(normalized)


@dataclass(frozen=True, slots=True)
class TradeOrderRequestV1:
    """Locked transport submission contract (TRADE_EXECUTION_CONTRACT.md §3)."""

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

    def __post_init__(self) -> None:
        _check_safe_id(self.client_order_id, "client_order_id")
        _require(isinstance(self.symbol, str) and bool(_SYMBOL_RE.fullmatch(self.symbol)), "TRADE_CONTRACT_INVALID_SYMBOL")
        _require(self.side in _VALID_SIDES, "TRADE_CONTRACT_INVALID_SIDE", str(self.side))
        _require(self.position_side in _VALID_POSITION_SIDES, "TRADE_CONTRACT_INVALID_POSITION_SIDE")
        _require(isinstance(self.order_type, str) and bool(self.order_type), "TRADE_CONTRACT_INVALID_ORDER_TYPE")
        qty = canonical_decimal_str(self.quantity, "quantity")
        assert qty is not None
        _require(Decimal(qty) >= 0, "TRADE_CONTRACT_NEGATIVE_DECIMAL", "quantity")
        object.__setattr__(self, "quantity", qty)
        norm_price = canonical_decimal_str(self.price, "price", allow_none=True)
        if norm_price is not None:
            _require(Decimal(norm_price) > 0, "TRADE_CONTRACT_NON_POSITIVE_DECIMAL", "price")
        object.__setattr__(self, "price", norm_price)
        norm_stop = canonical_decimal_str(self.stop_price, "stop_price", allow_none=True)
        if norm_stop is not None:
            _require(Decimal(norm_stop) > 0, "TRADE_CONTRACT_NON_POSITIVE_DECIMAL", "stop_price")
        object.__setattr__(self, "stop_price", norm_stop)
        if self.time_in_force is not None:
            _require(isinstance(self.time_in_force, str) and bool(self.time_in_force), "TRADE_CONTRACT_INVALID_TIF")
        _require(type(self.reduce_only) is bool, "TRADE_CONTRACT_INVALID_BOOL", "reduce_only")
        _require(type(self.is_algo) is bool, "TRADE_CONTRACT_INVALID_BOOL", "is_algo")


@dataclass(frozen=True, slots=True)
class TradeOrderAckV1:
    """Locked transport acknowledgement contract (TRADE_EXECUTION_CONTRACT.md §3)."""

    status: str
    exchange_order_id: str | None = None
    client_order_id: str = ""
    executed_qty: str = "0"
    avg_price: str | None = None
    error_code: str | None = None
    ambiguous: bool = False

    def __post_init__(self) -> None:
        _require(isinstance(self.status, str) and bool(self.status), "TRADE_ACK_INVALID_STATUS")
        exec_qty = canonical_decimal_str(self.executed_qty, "executed_qty")
        assert exec_qty is not None
        _require(Decimal(exec_qty) >= 0, "TRADE_ACK_INVALID_EXECUTED_QTY")
        object.__setattr__(self, "executed_qty", exec_qty)
        object.__setattr__(self, "avg_price", canonical_decimal_str(self.avg_price, "avg_price", allow_none=True))
        _require(type(self.ambiguous) is bool, "TRADE_ACK_INVALID_AMBIGUOUS")


@runtime_checkable
class TradeOrderAckLike(Protocol):
    """Structural typing for TradeOrderAckV1 implementations across packages."""

    @property
    def status(self) -> str: ...
    @property
    def exchange_order_id(self) -> str | None: ...
    @property
    def client_order_id(self) -> str: ...
    @property
    def executed_qty(self) -> str | Decimal: ...
    @property
    def avg_price(self) -> str | Decimal | None: ...
    @property
    def error_code(self) -> str | None: ...
    @property
    def ambiguous(self) -> bool: ...


@runtime_checkable
class TradeTransport(Protocol):
    """Structural protocol for Layer 3 trade execution transport (TRADE-01A / fixture)."""

    @property
    def mode(self) -> TradeMode: ...

    def submit_order(self, request: TradeOrderRequestV1) -> TradeOrderAckLike: ...

    def query_order(
        self,
        *,
        symbol: str,
        client_order_id: str | None = None,
        exchange_order_id: str | None = None,
        is_algo: bool = False,
    ) -> TradeOrderAckLike: ...

    def cancel_order(
        self,
        *,
        symbol: str,
        client_order_id: str | None = None,
        exchange_order_id: str | None = None,
        is_algo: bool = False,
    ) -> TradeOrderAckLike: ...

    def amend_order(
        self,
        *,
        symbol: str,
        client_order_id: str | None = None,
        exchange_order_id: str | None = None,
        side: str,
        quantity: str,
        price: str,
    ) -> TradeOrderAckLike: ...


@dataclass(frozen=True, slots=True)
class TradeIntentV1:
    """Locked trade intent contract (TRADE_EXECUTION_CONTRACT.md §3)."""

    intent_id: str
    revision: int
    source: str
    episode_id: str | None
    symbol: str
    action: TradeAction
    side: str
    order_type: str
    quantity: str
    price: str | None
    tp_targets: tuple[dict[str, Any], ...]
    sl_price: str | None
    account_scope: str
    created_at_ms: int
    position_side: str = "BOTH"
    time_in_force: str | None = None
    target_order_id: str | None = None
    target_client_order_id: str | None = None
    existing_protection_order_ids: tuple[str, ...] = ()
    reduce_only: bool = False

    def __post_init__(self) -> None:
        _check_safe_id(self.intent_id, "intent_id")
        _require(type(self.revision) is int and self.revision >= 1, "TRADE_CONTRACT_INVALID_REVISION")
        source_val = self.source.value if isinstance(self.source, TradeIntentSource) else self.source
        _require(source_val in VALID_INTENT_SOURCES, "TRADE_CONTRACT_INVALID_SOURCE", str(self.source))
        object.__setattr__(self, "source", source_val)
        if self.episode_id is not None:
            _check_safe_id(self.episode_id, "episode_id")
        _require(isinstance(self.symbol, str) and bool(_SYMBOL_RE.fullmatch(self.symbol)), "TRADE_CONTRACT_INVALID_SYMBOL")
        if isinstance(self.action, TradeAction):
            action_val = self.action
        else:
            try:
                action_val = TradeAction(self.action)
            except ValueError as exc:
                raise TradeExecutionError("TRADE_CONTRACT_INVALID_ACTION", str(self.action)) from exc
        object.__setattr__(self, "action", action_val)
        _require(self.side in _VALID_SIDES, "TRADE_CONTRACT_INVALID_SIDE", str(self.side))
        _require(isinstance(self.order_type, str) and bool(self.order_type), "TRADE_CONTRACT_INVALID_ORDER_TYPE")
        object.__setattr__(self, "quantity", canonical_decimal_str(self.quantity, "quantity"))
        object.__setattr__(self, "price", canonical_decimal_str(self.price, "price", allow_none=True))
        object.__setattr__(self, "tp_targets", _normalize_tp_targets(self.tp_targets))
        object.__setattr__(self, "sl_price", canonical_decimal_str(self.sl_price, "sl_price", allow_none=True))
        _check_safe_id(self.account_scope, "account_scope")
        _check_timestamp_ms(self.created_at_ms, "created_at_ms")
        _require(self.position_side in _VALID_POSITION_SIDES, "TRADE_CONTRACT_INVALID_POSITION_SIDE")
        if self.target_order_id is not None:
            _check_safe_id(self.target_order_id, "target_order_id")
        if self.target_client_order_id is not None:
            _check_safe_id(self.target_client_order_id, "target_client_order_id")
        if isinstance(self.existing_protection_order_ids, list):
            object.__setattr__(self, "existing_protection_order_ids", tuple(self.existing_protection_order_ids))
        _require(
            isinstance(self.existing_protection_order_ids, tuple)
            and all(isinstance(oid, str) and bool(_SAFE_ID_RE.fullmatch(oid)) for oid in self.existing_protection_order_ids),
            "TRADE_CONTRACT_INVALID_PROTECTION_IDS",
        )
        _require(type(self.reduce_only) is bool, "TRADE_CONTRACT_INVALID_BOOL", "reduce_only")

    def to_dict(self) -> dict[str, Any]:
        return {
            "intent_id": self.intent_id,
            "revision": self.revision,
            "source": self.source,
            "episode_id": self.episode_id,
            "symbol": self.symbol,
            "action": self.action.value,
            "side": self.side,
            "order_type": self.order_type,
            "quantity": self.quantity,
            "price": self.price,
            "tp_targets": [dict(t) for t in self.tp_targets],
            "sl_price": self.sl_price,
            "account_scope": self.account_scope,
            "created_at_ms": self.created_at_ms,
            "position_side": self.position_side,
            "time_in_force": self.time_in_force,
            "target_order_id": self.target_order_id,
            "target_client_order_id": self.target_client_order_id,
            "existing_protection_order_ids": list(self.existing_protection_order_ids),
            "reduce_only": self.reduce_only,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> TradeIntentV1:
        return cls(
            intent_id=payload["intent_id"],
            revision=payload["revision"],
            source=payload["source"],
            episode_id=payload.get("episode_id"),
            symbol=payload["symbol"],
            action=TradeAction(payload["action"]),
            side=payload["side"],
            order_type=payload["order_type"],
            quantity=payload["quantity"],
            price=payload.get("price"),
            tp_targets=tuple(payload.get("tp_targets", ())),
            sl_price=payload.get("sl_price"),
            account_scope=payload["account_scope"],
            created_at_ms=payload["created_at_ms"],
            position_side=payload.get("position_side", "BOTH"),
            time_in_force=payload.get("time_in_force"),
            target_order_id=payload.get("target_order_id"),
            target_client_order_id=payload.get("target_client_order_id"),
            existing_protection_order_ids=tuple(payload.get("existing_protection_order_ids", ())),
            reduce_only=payload.get("reduce_only", False),
        )


@dataclass(frozen=True, slots=True)
class TradeConfirmationV1:
    """Locked Owner confirmation contract (TRADE_EXECUTION_CONTRACT.md §3)."""

    confirmation_id: str
    intent_id: str
    revision: int
    plan_sha256: str
    owner_principal: str
    confirmed_at_ms: int
    callback_token_id: str
    callback_hmac: str | None = None
    account_scope: str | None = None
    symbol: str | None = None
    action: TradeAction | None = None
    legs_sha256: str | None = None

    def __post_init__(self) -> None:
        _check_safe_id(self.confirmation_id, "confirmation_id")
        _check_safe_id(self.intent_id, "intent_id")
        _require(type(self.revision) is int and self.revision >= 1, "TRADE_CONTRACT_INVALID_REVISION")
        _require(isinstance(self.plan_sha256, str) and bool(_SHA256_RE.fullmatch(self.plan_sha256)), "TRADE_CONTRACT_INVALID_PLAN_SHA256")
        _check_safe_id(self.owner_principal, "owner_principal")
        _check_timestamp_ms(self.confirmed_at_ms, "confirmed_at_ms")
        _check_safe_id(self.callback_token_id, "callback_token_id")
        if self.callback_hmac is not None:
            _require(isinstance(self.callback_hmac, str) and bool(_SHA256_RE.fullmatch(self.callback_hmac)), "TRADE_CONTRACT_INVALID_HMAC")
        if self.account_scope is not None:
            _check_safe_id(self.account_scope, "account_scope")
        if self.symbol is not None:
            _require(isinstance(self.symbol, str) and bool(_SYMBOL_RE.fullmatch(self.symbol)), "TRADE_CONTRACT_INVALID_SYMBOL")
        if self.action is not None and not isinstance(self.action, TradeAction):
            try:
                object.__setattr__(self, "action", TradeAction(self.action))
            except ValueError as exc:
                raise TradeExecutionError("TRADE_CONTRACT_INVALID_ACTION", str(self.action)) from exc
        if self.legs_sha256 is not None:
            _require(isinstance(self.legs_sha256, str) and bool(_SHA256_RE.fullmatch(self.legs_sha256)), "TRADE_CONTRACT_INVALID_LEGS_SHA256")

    def to_dict(self) -> dict[str, Any]:
        return {
            "confirmation_id": self.confirmation_id,
            "intent_id": self.intent_id,
            "revision": self.revision,
            "plan_sha256": self.plan_sha256,
            "owner_principal": self.owner_principal,
            "confirmed_at_ms": self.confirmed_at_ms,
            "callback_token_id": self.callback_token_id,
            "callback_hmac": self.callback_hmac,
            "account_scope": self.account_scope,
            "symbol": self.symbol,
            "action": self.action.value if self.action is not None else None,
            "legs_sha256": self.legs_sha256,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> TradeConfirmationV1:
        raw_action = payload.get("action")
        return cls(
            confirmation_id=payload["confirmation_id"],
            intent_id=payload["intent_id"],
            revision=payload["revision"],
            plan_sha256=payload["plan_sha256"],
            owner_principal=payload["owner_principal"],
            confirmed_at_ms=payload["confirmed_at_ms"],
            callback_token_id=payload["callback_token_id"],
            callback_hmac=payload.get("callback_hmac"),
            account_scope=payload.get("account_scope"),
            symbol=payload.get("symbol"),
            action=TradeAction(raw_action) if raw_action is not None else None,
            legs_sha256=payload.get("legs_sha256"),
        )


def compute_confirmation_callback_hmac(
    signing_key: bytes,
    *,
    confirmation_id: str,
    intent_id: str,
    revision: int,
    plan_sha256: str,
    owner_principal: str,
    callback_token_id: str,
) -> str:
    """Compute domain-separated HMAC-SHA256 over Owner confirmation binding fields."""
    _require(isinstance(signing_key, bytes) and len(signing_key) >= 32, "TRADE_CONFIRMATION_KEY_INVALID")
    payload = digest(
        {
            "schema": "QUANT_TRADE_CONFIRMATION_CALLBACK_V1",
            "confirmation_id": confirmation_id,
            "intent_id": intent_id,
            "revision": revision,
            "plan_sha256": plan_sha256,
            "owner_principal": owner_principal,
            "callback_token_id": callback_token_id,
        }
    )
    return hmac.digest(signing_key, b"QUANT_TRADE_CONFIRMATION_V1\n" + payload.encode("ascii"), "sha256").hex()


def verify_confirmation_callback_hmac(signing_key: bytes, confirmation: TradeConfirmationV1) -> bool:
    """Verify confirmation callback_hmac using constant-time comparison."""
    if confirmation.callback_hmac is None:
        return False
    expected = compute_confirmation_callback_hmac(
        signing_key,
        confirmation_id=confirmation.confirmation_id,
        intent_id=confirmation.intent_id,
        revision=confirmation.revision,
        plan_sha256=confirmation.plan_sha256,
        owner_principal=confirmation.owner_principal,
        callback_token_id=confirmation.callback_token_id,
    )
    return hmac.compare_digest(confirmation.callback_hmac, expected)


@dataclass(frozen=True, slots=True)
class LegExecutionResultV1:
    """Per-leg execution outcome inside ExecutionResultV1.leg_results."""

    leg_index: int
    role: str
    client_order_id: str
    exchange_order_id: str | None
    state: TradeOrderState
    requested_qty: str
    executed_qty: str = "0"
    avg_price: str | None = None
    is_algo: bool = False
    reduce_only: bool = False
    error_code: str | None = None
    ambiguous: bool = False
    message: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.state, TradeOrderState):
            try:
                object.__setattr__(self, "state", TradeOrderState(self.state))
            except ValueError as exc:
                raise TradeExecutionError("TRADE_CONTRACT_INVALID_STATE", str(self.state)) from exc
        object.__setattr__(self, "requested_qty", canonical_decimal_str(self.requested_qty, "requested_qty"))
        object.__setattr__(self, "executed_qty", canonical_decimal_str(self.executed_qty, "executed_qty"))
        object.__setattr__(self, "avg_price", canonical_decimal_str(self.avg_price, "avg_price", allow_none=True))

    def to_dict(self) -> dict[str, Any]:
        return {
            "leg_index": self.leg_index,
            "role": self.role,
            "client_order_id": self.client_order_id,
            "exchange_order_id": self.exchange_order_id,
            "state": self.state.value,
            "requested_qty": self.requested_qty,
            "executed_qty": self.executed_qty,
            "avg_price": self.avg_price,
            "is_algo": self.is_algo,
            "reduce_only": self.reduce_only,
            "error_code": self.error_code,
            "ambiguous": self.ambiguous,
            "message": self.message,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> LegExecutionResultV1:
        return cls(
            leg_index=payload["leg_index"],
            role=payload["role"],
            client_order_id=payload["client_order_id"],
            exchange_order_id=payload.get("exchange_order_id"),
            state=TradeOrderState(payload["state"]),
            requested_qty=payload["requested_qty"],
            executed_qty=payload.get("executed_qty", "0"),
            avg_price=payload.get("avg_price"),
            is_algo=bool(payload.get("is_algo", False)),
            reduce_only=bool(payload.get("reduce_only", False)),
            error_code=payload.get("error_code"),
            ambiguous=bool(payload.get("ambiguous", False)),
            message=payload.get("message", ""),
        )


@dataclass(frozen=True, slots=True)
class ExecutionResultV1:
    """Locked trade execution result contract (TRADE_EXECUTION_CONTRACT.md §3)."""

    intent_id: str
    revision: int
    state: TradeOrderState
    mode: TradeMode
    leg_results: tuple[LegExecutionResultV1, ...]
    partial_failure: bool
    reconcile_required: bool
    journal_link_id: str | None
    message: str
    plan_sha256: str | None = None
    confirmation_id: str | None = None
    unguarded_window: bool = False
    duplicate_confirmation: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.state, TradeOrderState):
            try:
                object.__setattr__(self, "state", TradeOrderState(self.state))
            except ValueError as exc:
                raise TradeExecutionError("TRADE_CONTRACT_INVALID_STATE", str(self.state)) from exc
        if not isinstance(self.mode, TradeMode):
            try:
                object.__setattr__(self, "mode", TradeMode(self.mode))
            except ValueError as exc:
                raise TradeExecutionError("TRADE_CONTRACT_INVALID_MODE", str(self.mode)) from exc
        if isinstance(self.leg_results, list):
            object.__setattr__(self, "leg_results", tuple(self.leg_results))

    def to_dict(self) -> dict[str, Any]:
        return {
            "intent_id": self.intent_id,
            "revision": self.revision,
            "state": self.state.value,
            "mode": self.mode.value,
            "leg_results": [leg.to_dict() for leg in self.leg_results],
            "partial_failure": self.partial_failure,
            "reconcile_required": self.reconcile_required,
            "journal_link_id": self.journal_link_id,
            "message": self.message,
            "plan_sha256": self.plan_sha256,
            "confirmation_id": self.confirmation_id,
            "unguarded_window": self.unguarded_window,
            "duplicate_confirmation": self.duplicate_confirmation,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> ExecutionResultV1:
        return cls(
            intent_id=payload["intent_id"],
            revision=payload["revision"],
            state=TradeOrderState(payload["state"]),
            mode=TradeMode(payload["mode"]),
            leg_results=tuple(LegExecutionResultV1.from_dict(item) for item in payload.get("leg_results", ())),
            partial_failure=bool(payload["partial_failure"]),
            reconcile_required=bool(payload["reconcile_required"]),
            journal_link_id=payload.get("journal_link_id"),
            message=payload["message"],
            plan_sha256=payload.get("plan_sha256"),
            confirmation_id=payload.get("confirmation_id"),
            unguarded_window=bool(payload.get("unguarded_window", False)),
            duplicate_confirmation=bool(payload.get("duplicate_confirmation", False)),
        )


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
    """Construct a TradeIntentV1 from the shared TRADE-01 fields."""
    known = {field.name for field in fields(TradeIntentV1)}
    return TradeIntentV1(**{key: value for key, value in kwargs.items() if key in known})


def build_trade_confirmation(**kwargs: Any) -> TradeConfirmationV1:
    """Construct a TradeConfirmationV1 from the shared TRADE-01 fields."""
    known = {field.name for field in fields(TradeConfirmationV1)}
    return TradeConfirmationV1(**{key: value for key, value in kwargs.items() if key in known})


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
