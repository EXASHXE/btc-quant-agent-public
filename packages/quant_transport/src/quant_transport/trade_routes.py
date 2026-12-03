"""Exact Binance USD-M Layer 3 route allowlist."""

from .routes import HOST, PORT, require

OWNER_CONFIRMED_TRADE = "OWNER_CONFIRMED_TRADE"
ORDER = "/fapi/v1/order"
ALGO_ORDER = "/fapi/v1/algoOrder"
TRADE_ROUTES = frozenset({
    ("POST", ORDER), ("GET", ORDER), ("PUT", ORDER), ("DELETE", ORDER),
    ("POST", ALGO_ORDER), ("GET", ALGO_ORDER), ("DELETE", ALGO_ORDER),
})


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
