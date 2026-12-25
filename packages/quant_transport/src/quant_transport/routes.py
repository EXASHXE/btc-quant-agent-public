"""Exact USD-M public GET contract and request debit calculation."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from urllib.parse import urlencode

HOST = "fapi.binance.com"
PORT = 443
SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
DAILY_USE_SYMBOLS = (*SYMBOLS, "HYPEUSDT", "LINKUSDT")
MAX_SYMBOLS = 10
DEFAULT_PLAN_REQUEST_LIMIT = 39
PLAN_REQUEST_LIMIT = 3 + 12 * MAX_SYMBOLS
DAILY_REQUEST_LIMIT = 288 * PLAN_REQUEST_LIMIT
DAILY_WEIGHT_LIMIT = 288 * 240
_SYMBOL = re.compile(r"[A-Z0-9]{2,20}USDT")

INTERVALS = MappingProxyType({"1d": 86_400_000, "4h": 14_400_000, "1h": 3_600_000, "15m": 900_000, "5m": 300_000})
TIME = "/fapi/v1/time"
INSTRUMENTS = "/fapi/v1/exchangeInfo"
KLINES = "/fapi/v1/klines"
PREMIUM_KLINES = "/fapi/v1/premiumIndexKlines"
TICKER = "/fapi/v1/ticker/24hr"
QUOTE = "/fapi/v1/ticker/bookTicker"
DEPTH = "/fapi/v1/depth"
OI = "/fapi/v1/openInterest"
OI_HISTORY = "/futures/data/openInterestHist"
FUNDING = "/fapi/v1/fundingRate"
MARK = "/fapi/v1/premiumIndex"
FUNDING_WINDOW_MS = 3 * 86_400_000
FUNDING_LIMIT = 256
OI_PERIOD_MS = 300_000
OI_LIMIT = 5
FAMILIES = MappingProxyType({OI_HISTORY: ("OI_HISTORY", 1000), FUNDING: ("FUNDING_SHARED", 500)})
DEPTH_WEIGHTS = MappingProxyType({5: 2, 10: 2, 20: 2, 50: 2, 100: 5, 500: 10, 1000: 20})
FIXED_WEIGHTS = MappingProxyType({TIME: 1, INSTRUMENTS: 1, TICKER: 1, QUOTE: 2, OI: 1, MARK: 1, OI_HISTORY: 0})
ROUTES = MappingProxyType({
    TIME: frozenset(), INSTRUMENTS: frozenset(),
    KLINES: frozenset(("symbol", "interval", "startTime", "endTime", "limit")),
    DEPTH: frozenset(("symbol", "limit")),
    FUNDING: frozenset(("symbol", "startTime", "endTime", "limit")),
    OI_HISTORY: frozenset(("symbol", "startTime", "endTime", "limit", "period")),
    **{route: frozenset(("symbol",)) for route in (TICKER, QUOTE, OI, MARK)},
})
PUBLIC_ROUTES = MappingProxyType({
    **ROUTES,
    PREMIUM_KLINES: frozenset(("symbol", "interval", "startTime", "endTime", "limit")),
})
WINDOW_MS = {"SECOND": 1000, "MINUTE": 60_000, "HOUR": 3_600_000, "DAY": 86_400_000}
Params = Mapping[str, str | int]


class SourceBlocked(ValueError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code, self.detail = code, detail


def require(condition: object, code: str, detail: str = "") -> None:
    if not condition:
        raise SourceBlocked(code, detail)


def is_symbol(value: object) -> bool:
    return type(value) is str and _SYMBOL.fullmatch(value) is not None


def scan_request_limit(symbols: tuple[str, ...]) -> int:
    return max(DEFAULT_PLAN_REQUEST_LIMIT, 3 + 12 * len(symbols))


def is_symbol_rejection(status: int, request: "Request") -> bool:
    return status == 400 and "symbol" in request.params


def parse_symbols(value: object) -> tuple[str, ...]:
    require(
        type(value) in (tuple, list) and 1 <= len(value) <= MAX_SYMBOLS
        and all(is_symbol(symbol) for symbol in value) and len(set(value)) == len(value),
        "INVALID_SYMBOL_UNIVERSE",
    )
    return tuple(value)


@dataclass(frozen=True)
class Request:
    route: str
    params: Params
    method: str = "GET"
    host: str = HOST
    port: int = PORT

    def __post_init__(self):
        object.__setattr__(self, "params", MappingProxyType(dict(self.params)))

    def validate(self, funding_debit: int, symbols: tuple[str, ...] = SYMBOLS) -> tuple[int, bytes]:
        require(self.method == "GET" and type(self.route) is str and self.route in PUBLIC_ROUTES, "FORBIDDEN_ROUTE")
        require(self.host == HOST and type(self.port) is int and self.port == PORT, "ORIGIN_NOT_APPROVED")
        require(self.params.keys() == PUBLIC_ROUTES[self.route], "FORBIDDEN_QUERY")
        if "symbol" in self.params:
            require(is_symbol(self.params["symbol"]) and self.params["symbol"] in symbols, "FORBIDDEN_SYMBOL")
        weight = self._weight(funding_debit)
        query = urlencode(sorted(self.params.items()))
        target = self.route + ("?" + query if query else "")
        return weight, (
            f"GET {target} HTTP/1.1\r\nHost: {HOST}\r\n"
            "Accept: application/json\r\nAccept-Encoding: gzip\r\nConnection: keep-alive\r\n\r\n"
        ).encode("ascii")

    def _weight(self, funding_debit: int) -> int:
        if self.route in FIXED_WEIGHTS and self.route != OI_HISTORY:
            return FIXED_WEIGHTS[self.route]
        limit = self.params["limit"]
        require(type(limit) is int and limit >= 1, "FORBIDDEN_LIMIT")
        if self.route == DEPTH:
            require(limit in DEPTH_WEIGHTS, "FORBIDDEN_DEPTH_LIMIT")
            return DEPTH_WEIGHTS[limit]
        start, end = self.params["startTime"], self.params["endTime"]
        require(type(start) is int and type(end) is int and 0 < start <= end < 2**63, "FORBIDDEN_TIME_WINDOW")
        if self.route in (KLINES, PREMIUM_KLINES):
            interval = self.params["interval"]
            require(type(interval) is str and interval in INTERVALS, "FORBIDDEN_INTERVAL")
            width = INTERVALS[interval]
            require(start % width == end % width == 0 and (end - start) // width + 1 == limit <= 1500,
                    "FORBIDDEN_KLINE_WINDOW")
            if limit < 100:
                return 1
            if limit < 500:
                return 2
            return 5 if limit <= 1000 else 10
        if self.route == OI_HISTORY:
            require(self.params["period"] == "5m" and limit <= 500 and end - start <= OI_LIMIT * OI_PERIOD_MS,
                    "FORBIDDEN_OI_WINDOW")
            return FIXED_WEIGHTS[OI_HISTORY]
        require(type(funding_debit) is int and funding_debit >= 1 and limit <= 1000
                and end - start <= FUNDING_WINDOW_MS, "FORBIDDEN_FUNDING_WINDOW_OR_DEBIT")
        return funding_debit

    def data(self):
        return {"route": self.route, "params": dict(self.params), "method": self.method,
                "host": self.host, "port": self.port}
