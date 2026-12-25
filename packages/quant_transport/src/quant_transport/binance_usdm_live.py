"""Explicit, single-writer USD-M transport. No default network or credential provider."""

from __future__ import annotations

import hmac
import http.client
import re
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Context, Decimal, InvalidOperation, localcontext
from hashlib import sha256
from threading import RLock
from typing import Protocol
from urllib.parse import urlencode, urlsplit

from .clock import TIMING_MODEL, Sample, SystemClock, VenueTime, check_elapsed
from .http_entity import json_body
from .layer2 import (
    ACCOUNT,
    BALANCE,
    HISTORY_WINDOW_MS,
    INCOME,
    OPEN_ALGO_ORDERS,
    OPEN_ORDERS,
    POSITION_RISK,
    USER_TRADES,
)
from .routes import HOST, PORT, TIME, SourceBlocked, is_symbol, require
from .trade_routes import (
    ALGO_ORDER,
    LIMIT_TIME_IN_FORCE,
    ORDER,
    TRADE_ROUTES,
    TradeCredentials,
    TradeMode,
    TradeOrderAckV1,
    TradeOrderRequestV1,
    TradeOrderState,
    order_route,
    require_trade_route,
)
from .transport_v3 import Reply

TESTNET_HOST = "testnet.binancefuture.com"
ALLOWED_LIVE_HOSTS = frozenset({HOST, TESTNET_HOST})
_MAX_BODY_BYTES = 4_194_304
_MAX_TIMEOUT_MS = 30_000
_MAX_TRADE_HISTORY_WINDOWS = 4
_READ = frozenset(
    {ACCOUNT, BALANCE, POSITION_RISK, OPEN_ORDERS, OPEN_ALGO_ORDERS, USER_TRADES, INCOME}
)
_CLIENT_ID = re.compile(r"[A-Za-z0-9_-]{1,30}")
_ALGO_TRANSIENT_STATES = frozenset({"TRIGGERING", "TRIGGERED"})
_ALGO_TRANSIENT_CODES = frozenset({f"ALGO_{s}" for s in _ALGO_TRANSIENT_STATES})
_STATES = {
    "NEW": TradeOrderState.ACKNOWLEDGED,
    "PARTIALLY_FILLED": TradeOrderState.PARTIALLY_FILLED,
    "FILLED": TradeOrderState.FILLED,
    "CANCELED": TradeOrderState.CANCELED,
    "EXPIRED": TradeOrderState.EXPIRED,
    "EXPIRED_IN_MATCH": TradeOrderState.EXPIRED,
    "REJECTED": TradeOrderState.REJECTED,
}
_ERRORS = {
    -1021: "TIMESTAMP_DRIFT",
    -5022: "GTX_POST_ONLY_REJECTED",
    -2019: "INSUFFICIENT_MARGIN",
    -2021: "WOULD_IMMEDIATELY_TRIGGER",
    -2011: "NO_SUCH_ORDER",
    -2013: "NO_SUCH_ORDER",
}
_POLICY = "MARGIN_OR_LEVERAGE_POLICY_VIOLATION"
_STALE = "STALE_RECONCILIATION_SNAPSHOT"
_INVALID = "INVALID_VENUE_RESPONSE"
_ZERO = Decimal(0)
_MONEY = Context(prec=40, rounding=ROUND_HALF_EVEN)


def number(value, *, positive=False) -> Decimal:
    """Bound decimal expansion before formatting and never echo untrusted input."""
    require(type(value) in (Decimal, str, int), "INVALID_DECIMAL")
    if type(value) is str:
        require(
            len(value) <= 64 and re.fullmatch(r"-?[0-9]+(?:[.][0-9]+)?", value), "INVALID_DECIMAL"
        )
    try:
        n = Decimal(value)
    except (ValueError, InvalidOperation):
        n = None
    require(
        n is not None
        and n.is_finite()
        and len(n.as_tuple().digits) <= 20
        and -18 <= n.as_tuple().exponent <= 18
        and (not positive or n > 0),
        "INVALID_DECIMAL",
    )
    return n


def _wire(value) -> str:
    text = format(number(value, positive=True), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _client(value) -> str:
    require(type(value) is str and _CLIENT_ID.fullmatch(value), "INVALID_CLIENT_ORDER_ID")
    return value


def venue_id(value) -> str:
    require(type(value) in (str, int) and re.fullmatch("[0-9]{1,22}", str(value)), _INVALID)
    return str(value)


def _rows(value) -> list[dict]:
    require(type(value) is list and all(type(row) is dict for row in value), _INVALID)
    return value


def _validate_credentials(creds: TradeCredentials | None) -> TradeCredentials:
    require(
        type(creds) is TradeCredentials
        and all(
            type(s) is str
            and s.isascii()
            and s.isprintable()
            and not any(c.isspace() for c in s)
            and s not in ("", "NOT_CONFIGURED")
            for s in (creds.api_key, creds.api_secret)
        ),
        "TRADE_LIVE_CREDENTIALS_REQUIRED",
    )
    return creds


def sign_usdm_query(query: str, api_secret: str) -> str:
    """Compute Binance USD-M HMAC-SHA256 hex digest over an ASCII query string."""
    require(type(query) is str and query.isascii(), "INVALID_QUERY")
    require(type(api_secret) is str and api_secret.isascii() and api_secret not in ("", "NOT_CONFIGURED"), "TRADE_LIVE_CREDENTIALS_REQUIRED")
    return hmac.new(api_secret.encode("ascii"), query.encode("ascii"), sha256).hexdigest()


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise SourceBlocked("REDIRECTS_FORBIDDEN")


def _default_https_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.check_hostname = True
    ctx.hostname_checks_common_name = False
    return ctx


class HttpsLiveOpener:
    """Pure-stdlib HTTPS LiveOpener with strict origin allowlist, TLS, timeout, and secret redaction.

    Refuses construction or dispatch unless explicitly armed in ``TradeMode.LIVE_OWNER_CONFIRMED``
    with ``live_opt_in=True``.
    """

    def __init__(
        self,
        *,
        mode: TradeMode = TradeMode.DISABLED,
        live_opt_in: bool = False,
        host: str = HOST,
        port: int = PORT,
        verify_tls: bool = True,
        follow_redirects: bool = False,
        timeout_ms: int = TIMING_MODEL.request_timeout_ms,
        trade_credentials: TradeCredentials | None = None,
        ssl_context: ssl.SSLContext | None = None,
        url_opener: urllib.request.OpenerDirector | None = None,
    ) -> None:
        require(mode is TradeMode.LIVE_OWNER_CONFIRMED, "TRADE_DISABLED")
        require(live_opt_in is True, "TRADE_LIVE_OPT_IN_REQUIRED")
        require(
            type(host) is str
            and host in ALLOWED_LIVE_HOSTS
            and type(port) is int
            and port == PORT
            and verify_tls is True
            and follow_redirects is False,
            "TRADE_ORIGIN_FORBIDDEN",
        )
        require(
            type(timeout_ms) is int and 1 <= timeout_ms <= _MAX_TIMEOUT_MS,
            "INVALID_TIMEOUT",
        )
        creds = _validate_credentials(trade_credentials) if trade_credentials is not None else None
        ctx = _default_https_ssl_context() if ssl_context is None else ssl_context
        require(
            isinstance(ctx, ssl.SSLContext)
            and ctx.verify_mode == ssl.CERT_REQUIRED
            and ctx.check_hostname is True
            and ctx.minimum_version >= ssl.TLSVersion.TLSv1_2,
            "TRADE_TLS_POLICY_VIOLATION",
        )
        if url_opener is None:
            director = urllib.request.OpenerDirector()
            director.add_handler(urllib.request.ProxyHandler({}))
            director.add_handler(urllib.request.HTTPSHandler(context=ctx))
            director.add_handler(_NoRedirectHandler())
            director.add_handler(urllib.request.HTTPErrorProcessor())
            director.add_handler(urllib.request.HTTPDefaultErrorHandler())
        else:
            require(
                isinstance(url_opener, urllib.request.OpenerDirector),
                "INVALID_URL_OPENER",
            )
            director = url_opener

        self._mode = mode
        self._live_opt_in = live_opt_in
        self.host = host
        self.port = port
        self.verify_tls = verify_tls
        self.follow_redirects = follow_redirects
        self.timeout_ms = timeout_ms
        self._credentials = creds
        self._ssl_context = ctx
        self._url_opener = director

    def __repr__(self) -> str:
        return (
            f"HttpsLiveOpener(host={self.host!r}, port={self.port}, "
            f"mode={self._mode.value!r}, timeout_ms={self.timeout_ms}, "
            f"verify_tls={self.verify_tls}, follow_redirects={self.follow_redirects})"
        )

    __str__ = __repr__

    @staticmethod
    def _validate_path(method: str, path: str) -> None:
        require(
            type(method) is str
            and method in ("GET", "POST", "PUT", "DELETE")
            and type(path) is str
            and path.startswith("/")
            and path.isascii()
            and not any(tok in path for tok in ("..", "?", "#", "@", "://"))
            and not any(c.isspace() or ord(c) < 32 for c in path),
            "TRADE_ROUTE_FORBIDDEN",
        )
        if path == TIME or path in _READ:
            require(method == "GET", "LAYER2_GET_REQUIRED")
        else:
            require((method, path) in TRADE_ROUTES, "TRADE_ROUTE_FORBIDDEN")

    def __call__(self, request: LiveRequest) -> Reply:
        require(self._mode is TradeMode.LIVE_OWNER_CONFIRMED, "TRADE_DISABLED")
        require(self._live_opt_in is True, "TRADE_LIVE_OPT_IN_REQUIRED")
        require(isinstance(request, LiveRequest), "INVALID_LIVE_REQUEST")
        require(
            request.host == self.host
            and request.host in ALLOWED_LIVE_HOSTS
            and type(request.port) is int
            and request.port == self.port == PORT
            and request.verify_tls is True
            and request.follow_redirects is False,
            "TRADE_ORIGIN_FORBIDDEN",
        )
        require(
            type(request.timeout_ms) is int and 1 <= request.timeout_ms <= _MAX_TIMEOUT_MS,
            "INVALID_TIMEOUT",
        )
        self._validate_path(request.method, request.path)
        query = request.query
        require(
            type(query) is str
            and query.isascii()
            and not any(c.isspace() or ord(c) < 32 for c in query),
            "INVALID_QUERY",
        )
        headers = {str(k): str(v) for k, v in request.headers.items()}
        if self._credentials is not None and request.path != TIME:
            if query and "&signature=" not in query and not query.startswith("signature="):
                digest = sign_usdm_query(query, self._credentials.api_secret)
                query = f"{query}&signature={digest}"
            headers.setdefault("X-MBX-APIKEY", self._credentials.api_key)
        headers.setdefault("Accept", "application/json")
        url = f"https://{self.host}:{self.port}{request.path}"
        if query:
            url = f"{url}?{query}"
        parsed = urlsplit(url)
        require(
            parsed.scheme == "https"
            and parsed.hostname == self.host
            and parsed.port == PORT
            and parsed.username is None
            and parsed.password is None,
            "TRADE_ORIGIN_FORBIDDEN",
        )
        timeout_s = min(self.timeout_ms, request.timeout_ms) / 1000.0
        req = urllib.request.Request(url, headers=headers, method=request.method)
        reply: Reply | None = None
        error_code: str | None = None
        try:
            with self._url_opener.open(req, timeout=timeout_s) as resp:
                status = int(resp.status)
                if 300 <= status < 400:
                    error_code = "REDIRECTS_FORBIDDEN"
                else:
                    body = resp.read(_MAX_BODY_BYTES + 1)
                    if len(body) > _MAX_BODY_BYTES:
                        error_code = _INVALID
                    else:
                        resp_headers = dict(resp.headers.items()) if resp.headers is not None else {}
                        reply = Reply(status=status, headers=resp_headers, body=body)
        except SourceBlocked as exc:
            error_code = exc.code
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            try:
                if 300 <= status < 400:
                    error_code = "REDIRECTS_FORBIDDEN"
                else:
                    body = exc.read(_MAX_BODY_BYTES + 1)
                    if len(body) > _MAX_BODY_BYTES:
                        error_code = _INVALID
                    else:
                        resp_headers = dict(exc.headers.items()) if exc.headers is not None else {}
                        reply = Reply(status=status, headers=resp_headers, body=body)
            except Exception:  # noqa: BLE001 - never leak raw urllib/HTTP error details
                error_code = "VENUE_IO_UNKNOWN"
            finally:
                exc.close()
        except (
            urllib.error.URLError,
            http.client.HTTPException,
            ssl.SSLError,
            TimeoutError,
            OSError,
        ):
            # Never propagate raw exception details, URLs, signatures, or headers.
            error_code = "VENUE_IO_UNKNOWN"
        if error_code is not None:
            raise SourceBlocked(error_code)
        require(reply is not None, "VENUE_IO_UNKNOWN")
        return reply


@dataclass(frozen=True, slots=True)
class LiveRiskCaps:
    principal_usdt: Decimal
    max_order_notional: Decimal
    max_leverage: int
    symbols: frozenset[str]

    def __post_init__(self):
        principal = number(self.principal_usdt, positive=True)
        limit = number(self.max_order_notional, positive=True)
        require(
            type(self.max_leverage) is int
            and 1 <= self.max_leverage <= 5
            and principal <= 500
            and limit <= _MONEY.multiply(principal, Decimal(self.max_leverage))
            and type(self.symbols) is frozenset
            and 0 < len(self.symbols) <= 10
            and all(map(is_symbol, self.symbols)),
            "INVALID_LIVE_RISK_CAPS",
        )
        object.__setattr__(self, "principal_usdt", principal)
        object.__setattr__(self, "max_order_notional", limit)


@dataclass(frozen=True, slots=True)
class LiveRequest:
    method: str
    path: str
    query: str = field(repr=False)
    headers: dict[str, str] = field(repr=False)
    host: str = HOST
    port: int = PORT
    verify_tls: bool = True
    follow_redirects: bool = False
    timeout_ms: int = TIMING_MODEL.request_timeout_ms


class LiveOpener(Protocol):
    """Trusted single HTTPS exchange, no redirects, proxies, retries or request logging."""

    host: str
    port: int
    verify_tls: bool
    follow_redirects: bool

    def __call__(self, request: LiveRequest) -> Reply: ...


@dataclass(frozen=True, slots=True)
class VenueOrder:
    ack: TradeOrderAckV1
    symbol: str
    side: str
    order_type: str
    quantity: Decimal
    reduce_only: bool
    price: Decimal | None
    stop: Decimal | None
    tif: str | None
    is_algo: bool
    updated_ms: int
    child_order_id: str | None

    def coverage(self, symbol: str, position: Decimal, bound: Decimal | None) -> Decimal:
        if (
            self.symbol == symbol
            and self.reduce_only
            and self.order_type == "STOP_MARKET"
            and self.side == ("SELL" if position > 0 else "BUY")
            and self.stop is not None
            and bound is not None
            and (self.stop >= bound if position > 0 else self.stop <= bound)
            and self.ack.status in (TradeOrderState.ACKNOWLEDGED, TradeOrderState.PARTIALLY_FILLED)
            and position
        ):
            return self.quantity - self.ack.executed_qty
        return _ZERO

    def covers(self, symbol: str, position: Decimal, bound: Decimal) -> bool:
        return self.coverage(symbol, position, bound) >= abs(position) > 0


@dataclass(frozen=True, slots=True)
class VenueSnapshot:
    captured_ms: int
    cash: Decimal
    positions: dict[str, Decimal]
    marks: dict[str, Decimal]
    orders: tuple[VenueOrder, ...]
    trades: tuple[dict, ...] = field(repr=False)
    income: tuple[dict, ...] = field(repr=False)


def _ack(row, algo, *, symbol=None, client=None):
    require(type(row) is dict, _INVALID)
    cid = _client(row.get("clientAlgoId" if algo else "clientOrderId"))
    require(
        (client is None or client == cid)
        and is_symbol(row.get("symbol"))
        and (symbol is None or symbol == row["symbol"]),
        _INVALID,
    )
    status = row.get("algoStatus" if algo else "status")
    if algo and status in _ALGO_TRANSIENT_STATES:
        executed = number(row.get("actualQty", row.get("executedQty", "0")))
        require(executed >= 0, _INVALID)
        avg = number(row.get("avgPrice", "0"))
        return TradeOrderAckV1(
            TradeOrderState.UNKNOWN,
            venue_id(row.get("algoId")),
            cid,
            executed,
            avg or None,
            error_code=f"ALGO_{status}",
            ambiguous=True,
        )
    if algo and status == "FINISHED":
        # A triggered conditional is not itself a fill. Require actual execution evidence.
        require(row.get("actualOrderId") and row.get("actualQty"), _INVALID)
        status = "FILLED"
        row = {**row, "executedQty": row["actualQty"]}
    require(type(status) is str and status in _STATES, _INVALID)
    executed = number(row.get("executedQty", "0" if algo else None))
    require(
        executed >= 0
        and (status not in ("NEW", "REJECTED") or executed == 0)
        and (status not in ("FILLED", "PARTIALLY_FILLED") or executed > 0),
        _INVALID,
    )
    avg = number(row.get("avgPrice", "0"))
    return TradeOrderAckV1(
        _STATES[status],
        venue_id(row.get("algoId" if algo else "orderId")),
        cid,
        executed,
        avg or None,
    )


def _order(row, algo, *, symbol=None, client=None):
    ack = _ack(row, algo, symbol=symbol, client=client)
    qty = number(row.get("quantity" if algo else "origQty"), positive=True)
    kind = row.get("orderType" if algo else "type")
    reduce = row.get("reduceOnly")
    updated = row.get("updateTime")
    is_transient_algo = algo and ack.error_code in _ALGO_TRANSIENT_CODES
    require(
        row.get("side") in ("BUY", "SELL")
        and row.get("positionSide") == "BOTH"
        and kind in ("LIMIT", "MARKET", "STOP_MARKET", "TAKE_PROFIT_MARKET")
        and type(reduce) is bool
        and type(updated) is int
        and updated > 0
        and ack.executed_qty <= qty
        and (is_transient_algo or (ack.status == TradeOrderState.FILLED) == (qty == ack.executed_qty)),
        _INVALID,
    )
    price = number(row.get("price"), positive=True) if kind == "LIMIT" else None
    stop = (
        number(row.get("triggerPrice" if algo else "stopPrice"), positive=True)
        if kind in ("STOP_MARKET", "TAKE_PROFIT_MARKET")
        else None
    )
    return VenueOrder(
        ack,
        row["symbol"],
        row["side"],
        kind,
        qty,
        reduce,
        price,
        stop,
        row.get("timeInForce"),
        algo,
        updated,
        venue_id(row["actualOrderId"]) if algo and row.get("actualOrderId") else None,
    )


class BinanceUsdmLiveAdapter:
    """One explicitly approved origin and a closed set of wire operations."""

    mode = TradeMode.LIVE_OWNER_CONFIRMED

    def __init__(
        self,
        *,
        mode=TradeMode.DISABLED,
        live_opt_in=False,
        trade_credentials: TradeCredentials | None = None,
        risk_caps: LiveRiskCaps | None = None,
        opener: LiveOpener | None = None,
        clock: SystemClock | None = None,
        recv_window=5000,
    ):
        require(mode is self.mode, "TRADE_DISABLED")
        require(live_opt_in is True, "TRADE_LIVE_OPT_IN_REQUIRED")
        _validate_credentials(trade_credentials)
        require(type(risk_caps) is LiveRiskCaps, "TRADE_LIVE_UNAVAILABLE_RISK_CAPS_REQUIRED")
        require(type(recv_window) is int and 1 <= recv_window <= 5000, "INVALID_RECV_WINDOW")
        self._opener = opener
        self._check_origin()
        self.caps = risk_caps
        self._credentials = trade_credentials
        self._clock = clock if clock is not None else SystemClock()
        self._window = recv_window
        self._venue: VenueTime | None = None
        self._last_timestamp = 0
        self._cooldown = 0
        self._last_capture = 0
        self._sent: dict[str, TradeOrderRequestV1] = {}
        self._unknown: dict[str, int] = {}
        self._lock = RLock()

    def _check_origin(self):
        op = self._opener
        require(
            callable(op)
            and getattr(op, "host", None) in ALLOWED_LIVE_HOSTS
            and type(getattr(op, "port", None)) is int
            and op.port == PORT
            and getattr(op, "verify_tls", None) is True
            and getattr(op, "follow_redirects", None) is False,
            "TRADE_ORIGIN_FORBIDDEN",
        )

    def _send(self, method, path, params=None):
        if path in _READ or path == TIME:
            require(method == "GET", "LAYER2_GET_REQUIRED")
        else:
            require_trade_route(method, path)
        self._check_origin()
        require(self._clock.sample().mono_ms >= self._cooldown, "VENUE_COOLDOWN")
        headers = {}
        query = ""
        if path != TIME:
            stamp = self.now_ms()
            self._last_timestamp = stamp
            query = urlencode(
                sorted({**(params or {}), "timestamp": stamp, "recvWindow": self._window}.items())
            )
            digest = sign_usdm_query(query, self._credentials.api_secret)
            query += "&signature=" + digest
            headers["X-MBX-APIKEY"] = self._credentials.api_key
        # Do not propagate the opener's exception, URL, response text or exception context.
        try:
            reply = self._opener(
                LiveRequest(
                    method,
                    path,
                    query,
                    headers,
                    host=self._opener.host,
                    port=self._opener.port,
                )
            )
        except Exception:  # noqa: BLE001 - never propagate opener details
            reply = None
        require(
            isinstance(reply, Reply) and type(reply.status) is int and type(reply.headers) is dict,
            "VENUE_IO_UNKNOWN",
        )
        if reply.status in (418, 429):
            delay = 120 if reply.status == 418 else 60
            for key, value in reply.headers.items():
                if (
                    type(key) is str
                    and key.lower() == "retry-after"
                    and re.fullmatch("[0-9]{1,10}", str(value))
                ):
                    delay = max(1, int(value))
            self._cooldown = self._clock.sample().mono_ms + delay * 1000
            raise SourceBlocked("IP_BANNED" if reply.status == 418 else "RATE_LIMITED")
        require(reply.status < 500 and reply.status != 408, "VENUE_IO_UNKNOWN")
        require(type(reply.body) is bytes and len(reply.body) <= 4_194_304, _INVALID)
        try:
            body = json_body(reply.body)
        except ValueError:
            body = None
        require(type(body) in (dict, list), _INVALID)
        code = body.get("code") if type(body) is dict else None
        if type(code) is int and code < 0 and (reply.status == 200 or 400 <= reply.status < 500):
            if code == -1021 and path != TIME:
                self._venue = None
                self.sync()
            raise SourceBlocked(_ERRORS.get(code, "VENUE_IO_UNKNOWN"))
        require(reply.status == 200, "VENUE_IO_UNKNOWN")
        return body

    def sync(self) -> VenueTime:
        start: Sample = self._clock.sample()
        body = self._send("GET", TIME)
        require(type(body) is dict, _INVALID)
        end = self._clock.sample()
        bracket = VenueTime.bracket(start, end, body.get("serverTime"))
        if self._venue is not None:
            check_elapsed(self._venue.anchor, end, TIMING_MODEL)
            prior = self._venue.projected(end)
            require(
                bracket.lower_ms >= self._venue.lower_ms
                and bracket.upper_ms >= prior.lower_ms - TIMING_MODEL.edge_skew_ms,
                _STALE,
            )
            self._venue.reconcile(bracket)
        self._venue = bracket
        return bracket

    def now_ms(self) -> int:
        venue = self._venue or self.sync()
        now = self._clock.sample()
        check_elapsed(venue.anchor, now, TIMING_MODEL)
        if now.mono_ms - venue.anchor.mono_ms > TIMING_MODEL.fast_freshness_ms:
            venue = self.sync()
            now = venue.anchor
        projected = venue.projected(now)
        projected.check_width(TIMING_MODEL)
        return (projected.lower_ms + projected.upper_ms) // 2

    def local_ms(self) -> int:
        """Local receipt/ledger time must remain available during a venue outage or cooldown."""
        sample = self._clock.sample()
        if self._venue is None:
            return sample.wall_ms
        projected = self._venue.projected(sample)
        return (projected.lower_ms + projected.upper_ms) // 2

    def _symbol(self, symbol):
        require(is_symbol(symbol) and symbol in self.caps.symbols, "SYMBOL_NOT_ALLOWED")
        return symbol

    def _account(self):
        account = self._send("GET", ACCOUNT)
        require(type(account) is dict, _INVALID)
        wallet = number(account.get("totalWalletBalance"))
        require(0 < wallet <= self.caps.principal_usdt, "PRINCIPAL_CAP_EXCEEDED")
        risks = _rows(self._send("GET", POSITION_RISK))
        positions, marks, leverage_by_symbol = {}, {}, {}
        cash = wallet
        for row in risks:
            symbol = row.get("symbol")
            pos = number(row.get("positionAmt"))
            if not pos and symbol not in self.caps.symbols:
                continue
            self._symbol(symbol)
            leverage = number(row.get("leverage"))
            require(
                symbol not in marks
                and row.get("marginType") == "isolated"
                and row.get("positionSide") == "BOTH"
                and leverage == int(leverage)
                and 1 <= leverage <= self.caps.max_leverage,
                _POLICY,
            )
            leverage_by_symbol[symbol] = leverage
            marks[symbol] = number(row.get("markPrice"), positive=True)
            if pos:
                positions[symbol] = pos
                # The kernel carries signed inventory at cost, USD-M reports wallet balance.
                cash -= pos * number(row.get("entryPrice"), positive=True)
        require(marks.keys() == self.caps.symbols, _POLICY)
        for row in _rows(account.get("positions", [])):
            symbol = row.get("symbol")
            require(symbol in marks or number(row.get("positionAmt")) == 0, _POLICY)
            if symbol in marks:
                require(
                    row.get("isolated") is True
                    and row.get("positionSide") == "BOTH"
                    and number(row.get("leverage")) == leverage_by_symbol[symbol]
                    and number(row.get("positionAmt")) == positions.get(symbol, _ZERO),
                    _POLICY,
                )
        return account, wallet, cash, positions, marks

    def open_orders(self):
        started = self.now_ms()
        result = []
        for route in (OPEN_ORDERS, OPEN_ALGO_ORDERS):
            for row in _rows(self._send("GET", route)):
                item = _order(row, route == OPEN_ALGO_ORDERS)
                self._symbol(item.symbol)
                require(item.updated_ms <= self.now_ms() + TIMING_MODEL.edge_skew_ms, _STALE)
                require(
                    item.ack.status
                    in (TradeOrderState.ACKNOWLEDGED, TradeOrderState.PARTIALLY_FILLED)
                    or (item.is_algo and item.ack.error_code in _ALGO_TRANSIENT_CODES),
                    _INVALID,
                )
                result.append(item)
        require(len({o.ack.client_order_id for o in result}) == len(result), _INVALID)
        require(self.now_ms() - started <= TIMING_MODEL.fast_freshness_ms, _STALE)
        return tuple(result)

    @staticmethod
    def _exact_symbol_cost(rows: list[dict], expected_pos: Decimal) -> Decimal | None:
        """Derive exact Decimal signed inventory cost basis from attributed USER_TRADES fills.

        Returns ``None`` if trade rows are incomplete, malformed, or do not net to ``expected_pos``
        so callers fall back to venue ``entryPrice`` (and downstream trade verification fails closed).
        """
        if not expected_pos:
            return _ZERO
        if not rows:
            return None
        try:
            ordered = sorted(
                rows,
                key=lambda r: (
                    r["time"] if type(r.get("time")) is int else -1,
                    int(venue_id(r.get("id"))),
                ),
            )
            net_qty = _ZERO
            signed_cost = _ZERO
            for row in ordered:
                side = row.get("side")
                if side not in ("BUY", "SELL"):
                    return None
                qty = number(row.get("qty"), positive=True)
                px = number(row.get("price"), positive=True)
                delta = qty if side == "BUY" else -qty
                if "realizedPnl" in row and row["realizedPnl"] is not None:
                    signed_cost += delta * px + number(row["realizedPnl"])
                    net_qty += delta
                elif net_qty == _ZERO or (net_qty > 0) == (delta > 0):
                    signed_cost += delta * px
                    net_qty += delta
                else:
                    new_qty = net_qty + delta
                    if new_qty == _ZERO:
                        signed_cost = _ZERO
                    elif (new_qty > 0) == (net_qty > 0):
                        signed_cost = signed_cost * new_qty / net_qty
                    else:
                        signed_cost = new_qty * px
                    net_qty = new_qty
        except SourceBlocked:
            return None
        return signed_cost if net_qty == expected_pos else None

    def _fetch_symbol_trades_windowed(
        self,
        symbol: str,
        *,
        end_ms: int,
        open_ms: int,
        seed_rows: list[dict],
    ) -> list[dict]:
        """Walk backward in bounded 7-day windows (up to 28d) for positions older than 7 days."""
        by_id: dict[int, dict] = {}
        for row in seed_rows:
            by_id[int(venue_id(row.get("id")))] = row
        floor_ms = max(open_ms, end_ms - _MAX_TRADE_HISTORY_WINDOWS * HISTORY_WINDOW_MS)
        chunk_end = end_ms - HISTORY_WINDOW_MS
        for _ in range(_MAX_TRADE_HISTORY_WINDOWS - 1):
            if chunk_end < floor_ms:
                break
            chunk_start = max(floor_ms, chunk_end - HISTORY_WINDOW_MS + 1)
            rows = _rows(
                self._send(
                    "GET",
                    USER_TRADES,
                    {
                        "symbol": symbol,
                        "startTime": chunk_start,
                        "endTime": chunk_end,
                        "limit": 1000,
                    },
                )
            )
            require(
                len(rows) < 1000 and all(r.get("symbol") == symbol for r in rows),
                "INCOMPLETE_TRADE_HISTORY",
            )
            for row in rows:
                by_id[int(venue_id(row.get("id")))] = row
            if chunk_start <= floor_ms:
                break
            chunk_end = chunk_start - 1
        return sorted(
            by_id.values(),
            key=lambda r: (
                r["time"] if type(r.get("time")) is int else -1,
                int(venue_id(r.get("id"))),
            ),
        )

    def capture(
        self,
        *,
        previous_ms=0,
        position_open_ms_by_symbol: dict[str, int] | None = None,
    ) -> VenueSnapshot:
        with self._lock, localcontext(_MONEY):
            start = self.sync()
            account, wallet, fallback_cash, positions, marks = self._account()
            balances = _rows(self._send("GET", BALANCE))
            require(
                [number(row.get("balance")) for row in balances if row.get("asset") == "USDT"]
                == [wallet],
                "BALANCE_MISMATCH",
            )
            orders = self.open_orders()
            trades = []
            trades_by_symbol: dict[str, list[dict]] = {}
            for symbol in sorted(self.caps.symbols):
                rows = _rows(self._send("GET", USER_TRADES, {"symbol": symbol, "limit": 1000}))
                require(
                    len(rows) < 1000 and all(r.get("symbol") == symbol for r in rows),
                    "INCOMPLETE_TRADE_HISTORY",
                )
                trades_by_symbol[symbol] = rows
                trades.extend(rows)
            # Derive exact inventory cost basis from USER_TRADES so 8dp positionRisk.entryPrice
            # rounding on non-terminating average fills does not create spurious cash_diff.
            exact_costs: list[Decimal] = []
            exact_ok = True
            expanded = False
            for symbol, pos in positions.items():
                cost = self._exact_symbol_cost(trades_by_symbol.get(symbol, []), pos)
                if (
                    cost is None
                    and position_open_ms_by_symbol is not None
                    and symbol in position_open_ms_by_symbol
                ):
                    open_ms = position_open_ms_by_symbol[symbol]
                    if type(open_ms) is int and 0 <= open_ms < start.lower_ms - HISTORY_WINDOW_MS:
                        merged = self._fetch_symbol_trades_windowed(
                            symbol,
                            end_ms=start.upper_ms,
                            open_ms=open_ms,
                            seed_rows=trades_by_symbol.get(symbol, []),
                        )
                        trades_by_symbol[symbol] = merged
                        expanded = True
                        cost = self._exact_symbol_cost(merged, pos)
                if cost is None:
                    exact_ok = False
                    break
                exact_costs.append(cost)
            if expanded:
                trades = [
                    r for sym in sorted(self.caps.symbols) for r in trades_by_symbol.get(sym, [])
                ]
            cash = wallet - sum(exact_costs, _ZERO) if exact_ok else fallback_cash
            income = _rows(self._send("GET", INCOME, {"limit": 1000}))
            require(len(income) < 1000, "INCOMPLETE_INCOME_HISTORY")
            end = self.sync()
            # updateTime on a position/order is a mutation time, not a snapshot timestamp.
            stamp = account.get("snapshotTime", start.lower_ms + 1)
            require(
                type(stamp) is int
                and stamp >= max(previous_ms, self._last_capture)
                and stamp >= start.lower_ms - TIMING_MODEL.edge_skew_ms
                and stamp <= end.upper_ms
                and end.upper_ms - min(stamp, start.lower_ms) <= TIMING_MODEL.fast_freshness_ms,
                _STALE,
            )
            self._last_capture = stamp
            return VenueSnapshot(
                stamp, cash, positions, marks, orders, tuple(trades), tuple(income)
            )

    def _params(self, request):
        require(
            type(request) is TradeOrderRequestV1
            and request.side in ("BUY", "SELL")
            and request.position_side == "BOTH"
            and type(request.reduce_only) is bool
            and type(request.is_algo) is bool,
            "INVALID_ORDER",
        )
        cid = _client(request.client_order_id)
        params = {
            "symbol": self._symbol(request.symbol),
            "side": request.side,
            "positionSide": "BOTH",
            "type": request.order_type,
            "quantity": _wire(request.quantity),
            "reduceOnly": "true" if request.reduce_only else "false",
        }
        if request.is_algo:
            require(
                request.reduce_only
                and request.order_type in ("STOP_MARKET", "TAKE_PROFIT_MARKET")
                and request.price is None
                and request.time_in_force is None,
                "INVALID_ALGO_PROTECTION",
            )
            params.update(
                algoType="CONDITIONAL", clientAlgoId=cid, triggerPrice=_wire(request.stop_price)
            )
        else:
            require(
                request.order_type in ("MARKET", "LIMIT") and request.stop_price is None,
                "INVALID_ORDER",
            )
            params["newClientOrderId"] = cid
            if request.order_type == "LIMIT":
                require(request.time_in_force in LIMIT_TIME_IN_FORCE, "INVALID_TIME_IN_FORCE")
                params.update(timeInForce=request.time_in_force, price=_wire(request.price))
            else:
                require(
                    request.price is None and request.time_in_force is None, "INVALID_MARKET_ORDER"
                )
        return params

    def _risk(self, request, *, amend=False):
        account, wallet, _, positions, marks = self._account()
        stamp = account.get("snapshotTime", self.now_ms())
        require(
            type(stamp) is int
            and max(self._last_capture, self.now_ms() - TIMING_MODEL.fast_freshness_ms)
            <= stamp
            <= self.now_ms() + TIMING_MODEL.edge_skew_ms,
            _STALE,
        )
        pos = positions.get(request.symbol, _ZERO)
        qty = number(request.quantity, positive=True)
        px = number(request.price or request.stop_price or marks[request.symbol], positive=True)
        require(qty * px <= self.caps.max_order_notional, "ORDER_NOTIONAL_CAP_EXCEEDED")
        if request.reduce_only:
            require(
                pos and request.side == ("SELL" if pos > 0 else "BUY") and qty <= abs(pos),
                "REDUCE_ONLY_VIOLATION",
            )
            if request.order_type in ("LIMIT", "TAKE_PROFIT_MARKET"):
                require(
                    any(o.covers(request.symbol, pos, o.stop) for o in self.open_orders()),
                    "UNVERIFIED_PROTECTION",
                )
        else:
            require(not self._unknown, "QUERY_BEFORE_RETRY")
            require(not pos or amend, "POSITION_ALREADY_OPEN")
            gross = sum(abs(p) * marks[s] for s, p in positions.items())
            for order in self.open_orders():
                if order.ack.client_order_id == request.client_order_id:
                    require(amend, "QUERY_BEFORE_RETRY")
                    continue
                if not order.reduce_only:
                    gross += (order.quantity - order.ack.executed_qty) * (
                        order.price or marks[order.symbol]
                    )
            require(gross + qty * px <= wallet * self.caps.max_leverage, "GROSS_CAP_EXCEEDED")

    def _dispatch(self, method, path, params, symbol, cid):
        try:
            row = self._send(method, path, params)
            return _ack(row, path == ALGO_ORDER, symbol=symbol, client=cid)
        except SourceBlocked as exc:
            if method == "POST" and exc.code in {
                "GTX_POST_ONLY_REJECTED",
                "INSUFFICIENT_MARGIN",
                "WOULD_IMMEDIATELY_TRIGGER",
                "TIMESTAMP_DRIFT",
                "RATE_LIMITED",
                "IP_BANNED",
            }:
                return TradeOrderAckV1(TradeOrderState.REJECTED, None, cid, error_code=exc.code)
            return TradeOrderAckV1(
                TradeOrderState.UNKNOWN, None, cid, error_code=exc.code, ambiguous=True
            )

    def submit(self, request: TradeOrderRequestV1) -> TradeOrderAckV1:
        with self._lock, localcontext(_MONEY):
            params = self._params(request)
            cid = request.client_order_id
            require(cid not in self._sent, "QUERY_BEFORE_RETRY")
            self._risk(request)
            stamp = self.now_ms()
            self._sent[cid] = request
            self._unknown[cid] = stamp
            ack = self._dispatch(
                "POST", order_route("POST", is_algo=request.is_algo), params, request.symbol, cid
            )
            if ack.ambiguous:
                self._unknown[cid] = max(stamp, self._last_timestamp)
            else:
                del self._unknown[cid]
            return ack

    def _identity(self, symbol, client_order_id, is_algo, exchange_order_id):
        self._symbol(symbol)
        require(type(is_algo) is bool and exchange_order_id is None, "CLIENT_ID_REQUIRED")
        cid = _client(client_order_id)
        known = self._sent.get(cid)
        require(
            not known or (known.symbol == symbol and known.is_algo == is_algo), "ORDER_ID_MISMATCH"
        )
        return {"clientAlgoId": cid} if is_algo else {"symbol": symbol, "origClientOrderId": cid}

    def lookup(self, symbol, cid, *, is_algo=False, submitted_ms=None) -> VenueOrder | None:
        """None means two exact negative queries, the latter past the signed acceptance window."""
        with self._lock:
            params = self._identity(symbol, cid, is_algo, None)
            path = order_route("GET", is_algo=is_algo)
            for attempt in range(2):
                try:
                    row = self._send("GET", path, params)
                except SourceBlocked as exc:
                    if exc.code != "NO_SUCH_ORDER":
                        raise
                else:
                    item = _order(row, is_algo, symbol=symbol, client=cid)
                    self._unknown.pop(cid, None)
                    return item
                settled = self.sync()
                sent = self._unknown.get(cid, submitted_ms)
                require(
                    type(sent) is int and settled.lower_ms > sent + self._window,
                    "ORDER_SETTLEMENT_PENDING",
                )
                if attempt:
                    self._unknown.pop(cid, None)
                    return None

    def query(self, symbol, client_order_id=None, *, is_algo=False, exchange_order_id=None):
        self._identity(symbol, client_order_id, is_algo, exchange_order_id)
        try:
            item = self.lookup(symbol, client_order_id, is_algo=is_algo)
        except SourceBlocked as exc:
            return TradeOrderAckV1(
                TradeOrderState.UNKNOWN, None, client_order_id, error_code=exc.code, ambiguous=True
            )
        return (
            item.ack
            if item
            else TradeOrderAckV1(
                TradeOrderState.REJECTED, None, client_order_id, error_code="NO_SUCH_ORDER"
            )
        )

    def amend(self, request):
        with self._lock, localcontext(_MONEY):
            params = self._params(request)
            require(not request.is_algo and request.order_type == "LIMIT", "LIMIT_AMEND_ONLY")
            cid = request.client_order_id
            existing = self.lookup(request.symbol, cid)
            require(
                existing
                and existing.order_type == "LIMIT"
                and existing.side == request.side
                and existing.reduce_only == request.reduce_only
                and existing.tif == request.time_in_force
                and existing.ack.executed_qty < number(request.quantity) <= existing.quantity,
                "INVALID_AMEND",
            )
            self._risk(request, amend=True)
            # USD-M modify keeps the original TIF/reduceOnly. Never send a replacement POST.
            fields = {k: params[k] for k in ("symbol", "side", "quantity", "price")}
            fields["origClientOrderId"] = cid
            return self._dispatch("PUT", ORDER, fields, request.symbol, cid)

    def amend_order(self, symbol, *, client_order_id, exchange_order_id, side, quantity, price):
        self._identity(symbol, client_order_id, False, exchange_order_id)
        request = self._sent.get(client_order_id)
        require(request and request.side == side, "INVALID_AMEND")
        return self.amend(
            TradeOrderRequestV1(
                client_order_id,
                symbol,
                side,
                "BOTH",
                "LIMIT",
                quantity,
                price,
                reduce_only=request.reduce_only,
                time_in_force=request.time_in_force,
            )
        )

    def cancel(self, symbol, client_order_id=None, *, is_algo=False, exchange_order_id=None):
        with self._lock, localcontext(_MONEY):
            cid = client_order_id
            params = self._identity(symbol, cid, is_algo, exchange_order_id)
            require(cid not in self._unknown, "QUERY_BEFORE_RETRY")
            if is_algo or cid not in self._sent:
                old = self.lookup(symbol, cid, is_algo=is_algo)
                require(old is not None, "UNKNOWN_ALGO_ORDER")
                pos = self._account()[3].get(symbol, _ZERO)
                if pos and old.order_type == "STOP_MARKET":
                    require(
                        any(
                            o.ack.client_order_id != cid and o.covers(symbol, pos, old.stop)
                            for o in self.open_orders()
                        ),
                        "UNVERIFIED_REPLACEMENT",
                    )
            return self._dispatch(
                "DELETE", order_route("DELETE", is_algo=is_algo), params, symbol, cid
            )
