"""Exact Binance USD-M Layer 3 route allowlist, order value types, and kernel state mapping."""

from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum

from .routes import HOST, PORT, require

OWNER_CONFIRMED_TRADE = "OWNER_CONFIRMED_TRADE"
ORDER = "/fapi/v1/order"
ALGO_ORDER = "/fapi/v1/algoOrder"
TRADE_ROUTES = frozenset({
    ("POST", ORDER), ("GET", ORDER), ("PUT", ORDER), ("DELETE", ORDER),
    ("POST", ALGO_ORDER), ("GET", ALGO_ORDER), ("DELETE", ALGO_ORDER),
})

POST_ONLY_TIF = "GTX"
LIMIT_TIME_IN_FORCE = frozenset({"GTC", "GTX", "IOC", "FOK"})


@dataclass(frozen=True, slots=True)
class TradeCredentials:
    """Explicit Layer 3 credentials. The offline adapter has no credential loader."""

    api_key: str = field(repr=False)
    api_secret: str = field(repr=False)


class TradeMode(StrEnum):
    DISABLED = "DISABLED"
    SIMULATION = "SIMULATION"
    LIVE_OWNER_CONFIRMED = "LIVE_OWNER_CONFIRMED"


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


class KernelOrderState(StrEnum):
    """Canonical 11-state execution kernel order FSM (aligned with quant_core.execution_kernel)."""

    CREATED = "CREATED"
    VALIDATED = "VALIDATED"
    RESERVED = "RESERVED"
    SUBMIT_UNKNOWN = "SUBMIT_UNKNOWN"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    PARTIAL = "PARTIAL"
    FILLED = "FILLED"
    CANCEL_PENDING = "CANCEL_PENDING"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"


TRADE_TO_KERNEL_ORDER_STATE: dict[TradeOrderState, KernelOrderState] = {
    TradeOrderState.DRAFT: KernelOrderState.CREATED,
    TradeOrderState.PREVIEWED: KernelOrderState.VALIDATED,
    TradeOrderState.CONFIRMED: KernelOrderState.RESERVED,
    TradeOrderState.SUBMITTING: KernelOrderState.SUBMIT_UNKNOWN,
    TradeOrderState.ACKNOWLEDGED: KernelOrderState.ACKNOWLEDGED,
    TradeOrderState.PARTIALLY_FILLED: KernelOrderState.PARTIAL,
    TradeOrderState.FILLED: KernelOrderState.FILLED,
    TradeOrderState.CANCELED: KernelOrderState.CANCELED,
    TradeOrderState.EXPIRED: KernelOrderState.EXPIRED,
    TradeOrderState.UNKNOWN: KernelOrderState.SUBMIT_UNKNOWN,
    TradeOrderState.REJECTED: KernelOrderState.REJECTED,
}

KERNEL_TO_TRADE_ORDER_STATE: dict[KernelOrderState, TradeOrderState] = {
    KernelOrderState.CREATED: TradeOrderState.DRAFT,
    KernelOrderState.VALIDATED: TradeOrderState.PREVIEWED,
    KernelOrderState.RESERVED: TradeOrderState.CONFIRMED,
    KernelOrderState.SUBMIT_UNKNOWN: TradeOrderState.UNKNOWN,
    KernelOrderState.ACKNOWLEDGED: TradeOrderState.ACKNOWLEDGED,
    KernelOrderState.PARTIAL: TradeOrderState.PARTIALLY_FILLED,
    KernelOrderState.FILLED: TradeOrderState.FILLED,
    KernelOrderState.CANCEL_PENDING: TradeOrderState.ACKNOWLEDGED,
    KernelOrderState.CANCELED: TradeOrderState.CANCELED,
    KernelOrderState.REJECTED: TradeOrderState.REJECTED,
    KernelOrderState.EXPIRED: TradeOrderState.EXPIRED,
}


def map_trade_state_to_kernel(
    state: TradeOrderState,
    *,
    cancel_pending: bool = False,
) -> KernelOrderState:
    """Map transport ``TradeOrderState`` to canonical 11-state ``KernelOrderState``."""
    if cancel_pending and state in (
        TradeOrderState.ACKNOWLEDGED,
        TradeOrderState.PARTIALLY_FILLED,
    ):
        return KernelOrderState.CANCEL_PENDING
    return TRADE_TO_KERNEL_ORDER_STATE[state]


def map_kernel_state_to_trade(
    state: KernelOrderState | str,
    *,
    has_partial_fills: bool = False,
) -> TradeOrderState:
    """Map canonical 11-state ``KernelOrderState`` to transport ``TradeOrderState``."""
    resolved = state if isinstance(state, KernelOrderState) else KernelOrderState(state)
    if resolved is KernelOrderState.CANCEL_PENDING and has_partial_fills:
        return TradeOrderState.PARTIALLY_FILLED
    return KERNEL_TO_TRADE_ORDER_STATE[resolved]


@dataclass(frozen=True, slots=True)
class TradeOrderRequestV1:
    client_order_id: str
    symbol: str
    side: str
    position_side: str
    order_type: str
    quantity: Decimal | str | int
    price: Decimal | str | int | None = None
    stop_price: Decimal | str | int | None = None
    reduce_only: bool = False
    time_in_force: str | None = None
    is_algo: bool = False


@dataclass(frozen=True, slots=True)
class TradeOrderAckV1:
    status: TradeOrderState
    exchange_order_id: str | None
    client_order_id: str
    executed_qty: Decimal = Decimal(0)
    avg_price: Decimal | None = None
    error_code: str | None = None
    ambiguous: bool = False


def require_trade_route(
    method: str,
    path: str,
    *,
    host: str = HOST,
    port: int = PORT,
    scope: str = OWNER_CONFIRMED_TRADE,
) -> str:
    require(scope == OWNER_CONFIRMED_TRADE, "TRADE_SCOPE_FORBIDDEN")
    require(host == HOST and type(port) is int and port == PORT, "TRADE_ORIGIN_FORBIDDEN")
    require(
        type(method) is str and type(path) is str and (method, path) in TRADE_ROUTES,
        "TRADE_ROUTE_FORBIDDEN",
    )
    return path


def order_route(method: str, *, is_algo: bool) -> str:
    require(type(is_algo) is bool, "TRADE_ROUTE_FORBIDDEN")
    return require_trade_route(method, ALGO_ORDER if is_algo else ORDER)
