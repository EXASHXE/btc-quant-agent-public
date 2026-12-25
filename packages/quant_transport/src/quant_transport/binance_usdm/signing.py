"""Pure-stdlib USD-M signing, decimal/ID validation, TLS policy, and HTTPS opener."""

from __future__ import annotations

import hmac
import http.client
import re
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Context, Decimal, InvalidOperation
from hashlib import sha256
from typing import Protocol
from urllib.parse import urlsplit

from ..clock import TIMING_MODEL
from ..layer2 import (
    ACCOUNT,
    BALANCE,
    INCOME,
    OPEN_ALGO_ORDERS,
    OPEN_ORDERS,
    POSITION_RISK,
    USER_TRADES,
)
from ..routes import HOST, PORT, TIME, SourceBlocked, require
from ..trade_routes import TRADE_ROUTES, TradeCredentials, TradeMode
from ..transport_v3 import Reply

TESTNET_HOST = "testnet.binancefuture.com"
ALLOWED_LIVE_HOSTS = frozenset({HOST, TESTNET_HOST})
_MAX_BODY_BYTES = 4_194_304
_MAX_TIMEOUT_MS = 30_000
_READ = frozenset(
    {ACCOUNT, BALANCE, POSITION_RISK, OPEN_ORDERS, OPEN_ALGO_ORDERS, USER_TRADES, INCOME}
)
_CLIENT_ID = re.compile(r"[A-Za-z0-9_-]{1,30}")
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
    require(
        type(api_secret) is str
        and api_secret.isascii()
        and api_secret not in ("", "NOT_CONFIGURED"),
        "TRADE_LIVE_CREDENTIALS_REQUIRED",
    )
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
