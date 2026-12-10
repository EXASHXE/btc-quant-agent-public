"""Exact Binance USD-M Layer 3 route allowlist and core order value types."""

from dataclasses import dataclass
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
