"""Owner-approved USD-M account capture over signed GET only."""

import hmac
import http.client
import re
import sqlite3
import ssl
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from subprocess import TimeoutExpired

from .budget import boot_id
from .clock import TIMING_MODEL, SystemClock, VenueTime, check_elapsed
from .http_entity import BoundedRead, ResponseSocket, WireLimits, entity, json_body, remaining
from .layer2_store import ACCOUNT_CAPTURE, AUXILIARY_CAPTURE, Layer2Store
from .routes import HOST, PORT, TIME, SourceBlocked, is_symbol, parse_symbols, require
from .scope import (
    TransportProfile,
    absolute_path,
    bounded_int,
    fields,
    protected_file,
    reject_environment,
)
from .transport_v3 import pinned_context, proxy_connect, public_ipv4, resolve_direct, socket_to

BALANCE = "/fapi/v2/balance"
POSITION_RISK = "/fapi/v2/positionRisk"
ACCOUNT = "/fapi/v2/account"
OPEN_ORDERS = "/fapi/v1/openOrders"
# Conditional/Algo open orders — verify official Binance endpoint and read-only
# API key permissions before any live activation.
OPEN_ALGO_ORDERS = "/fapi/v1/openAlgoOrders"
USER_TRADES = "/fapi/v1/userTrades"
INCOME = "/fapi/v1/income"
ALL_ORDERS = "/fapi/v1/allOrders"
READ_ONLY_ROUTES = frozenset({BALANCE, POSITION_RISK, ACCOUNT})
OPEN_ORDER_ROUTES = frozenset({OPEN_ORDERS, OPEN_ALGO_ORDERS})
HISTORY_ROUTES = frozenset({USER_TRADES, INCOME, ALL_ORDERS})
ALL_READ_ONLY_ROUTES = READ_ONLY_ROUTES | OPEN_ORDER_ROUTES | HISTORY_ROUTES
HISTORY_WINDOW_MS = 7 * 86_400_000
HISTORY_PAGE_MAX = 1000
FETCH_ORDER = (ACCOUNT, BALANCE, POSITION_RISK)
OPEN_ORDER_FETCH_ORDER = (OPEN_ORDERS, OPEN_ALGO_ORDERS)
APPROVAL_SCHEMA = "QUANT_LAYER2_READONLY_APPROVAL_V1"
APPROVAL_FILENAME = "layer2-offline-approval.json"
OFFLINE_MODE = "OFFLINE_LOOPBACK"
LIVE_MODE = "LIVE_READONLY"
LIVE_APPROVAL_FILENAME = "layer2-readonly-approval.json"
LIVE_APPROVAL_SCHEMA = "QUANT_LAYER2_LIVE_READONLY_APPROVAL_V1"
MAX_APPROVAL_MS = 365 * 86_400_000
MAX_OFFLINE_APPROVAL_MS = 86_400_000
MAX_TIME_BODY = 512 * 1024
MAX_ACCOUNT_BODY = 4 * 1024 * 1024
CAPTURE_TIMEOUT_MS = 30_000
MAX_RECV_WINDOW_MS = 5000
CREDENTIAL_FILENAME = "synthetic-credentials.json"
CA_FILENAME = "synthetic-ca.pem"
_SHA = re.compile(r"[a-f0-9]{64}")
_SYNTHETIC_VALUE = re.compile(r"fixture_[A-Za-z0-9_-]{8,96}")

_DISCONNECTED = (ConnectionError, ssl.SSLEOFError, ssl.SSLZeroReturnError)
_RETAIN_SNAPSHOT = frozenset({
    "CONNECT_TIMEOUT", "READ_TIMEOUT", "TLS_ERROR", "REMOTE_DISCONNECTED", "HTTP_ERROR",
    "STORAGE_ERROR", "VENUE_COOLDOWN", "LAYER2_CAPTURE_DEADLINE", "DIRECT_DNS_FAILED",
})


def _pin(value):
    return type(value) is str and _SHA.fullmatch(value) is not None


def _approved_routes(routes):
    require(type(routes) is list and all(type(route) is str for route in routes)
            and len(routes) == len(set(routes))
            and READ_ONLY_ROUTES <= set(routes) <= ALL_READ_ONLY_ROUTES, "LAYER2_NOT_AUTHORIZED")
    return frozenset(routes)


def _raise_sanitized(code, *, route=None, step=None):
    # A generator's __exit__ can inject an active exception even after a local
    # except block has ended. Clear implicit chaining before a bare re-raise.
    failure = SourceBlocked(code)
    if step is not None:
        failure.capture_route, failure.capture_step = route, step
    try:
        raise failure from None
    except SourceBlocked:
        failure.__context__ = None
        raise


@dataclass(frozen=True, slots=True)
class Layer2Approval:
    sha256: str
    not_before_ms: int
    expires_ms: int
    profile: TransportProfile
    fixture_port: int | None
    ca_path: Path
    ca_sha256: str
    credential_path: Path
    symbols: tuple[str, ...]
    cache_ttl_seconds: int
    credential_sha256: str | None = None
    allowed_routes: frozenset[str] = READ_ONLY_ROUTES
    explicit_routes: bool = False


@dataclass(frozen=True, slots=True)
class Layer2Policy:
    enabled: bool = False
    approval_path: str | None = None
    approval_sha256: str | None = None

    def __post_init__(self):
        require(type(self.enabled) is bool and (self.approval_path is None) == (self.approval_sha256 is None),
                "INVALID_LAYER2_CONFIG")
        if self.approval_path is not None:
            absolute_path(self.approval_path)
            require(_pin(self.approval_sha256), "INVALID_LAYER2_CONFIG")

    @classmethod
    def parse(cls, value):
        require(type(value) is dict and value.keys() <= {"enabled", "approval_path", "approval_sha256", "mode"},
                "INVALID_LAYER2_CONFIG")
        config = dict(value)
        mode = config.pop("mode", OFFLINE_MODE)
        require(mode in (OFFLINE_MODE, LIVE_MODE), "INVALID_LAYER2_CONFIG")
        return (LiveLayer2Policy if mode == LIVE_MODE else cls)(**config)

    def require_approval(self, now_ms: int) -> Layer2Approval:
        require(self.enabled and self.approval_path is not None, "LAYER2_NOT_AUTHORIZED")
        try:
            path = absolute_path(self.approval_path)
            require(path.name == APPROVAL_FILENAME, "LAYER2_NOT_AUTHORIZED")
            raw = protected_file(path)
            require(hmac.compare_digest(sha256(raw).hexdigest(), self.approval_sha256), "LAYER2_NOT_AUTHORIZED")
            payload = json_body(raw)
            require(type(payload) is dict, "LAYER2_NOT_AUTHORIZED")
            explicit_routes = "allowed_get_routes" in payload
            routes = payload.pop("allowed_get_routes") if explicit_routes else list(
                READ_ONLY_ROUTES | OPEN_ORDER_ROUTES
            )
            ca_path = absolute_path(payload.pop("ca_path")) if "ca_path" in payload else path.with_name(CA_FILENAME)
            data = fields(
                payload,
                "schema mode revoked not_before_ms expires_ms profile fixture_port ca_sha256 symbols cache_ttl_seconds",
                "LAYER2_NOT_AUTHORIZED",
            )
            require(data["schema"] == APPROVAL_SCHEMA and data["mode"] == OFFLINE_MODE and data["revoked"] is False,
                    "LAYER2_NOT_AUTHORIZED")
            started = bounded_int(data["not_before_ms"], 1, 2**63 - 1, "LAYER2_NOT_AUTHORIZED")
            expires = bounded_int(data["expires_ms"], started + 1, min(started + MAX_OFFLINE_APPROVAL_MS, 2**63 - 1),
                                  "LAYER2_NOT_AUTHORIZED")
            require(type(now_ms) is int and started <= now_ms < expires and _pin(data["ca_sha256"]),
                    "LAYER2_NOT_AUTHORIZED")
            profile = TransportProfile.parse(data["profile"])
            fixture_port = bounded_int(data["fixture_port"], 1024, 65535, "LAYER2_NOT_AUTHORIZED")
            require(profile.proxy_port != fixture_port, "LAYER2_NOT_AUTHORIZED")
            return Layer2Approval(
                self.approval_sha256, started, expires, profile, fixture_port,
                ca_path, data["ca_sha256"], path.with_name(CREDENTIAL_FILENAME),
                parse_symbols(data["symbols"]), bounded_int(data["cache_ttl_seconds"], 1, 300, "LAYER2_NOT_AUTHORIZED"),
                allowed_routes=_approved_routes(routes), explicit_routes=explicit_routes,
            )
        except (OSError, ValueError, TypeError):
            pass
        _raise_sanitized("LAYER2_NOT_AUTHORIZED")

    def status(self, now_ms: int, *, symbols=None) -> str:
        if not self.enabled:
            return "LAYER2_LOCKED"
        try:
            approval = self.require_approval(now_ms)
            require(symbols is None or approval.symbols == symbols, "LAYER2_NOT_AUTHORIZED")
            pinned_context(approval.ca_path, approval.ca_sha256, private_ca=True)
        except (OSError, ValueError):
            return "LAYER2_NOT_AUTHORIZED"
        return "LAYER2_OFFLINE_AUTHORIZED"


class LiveLayer2Policy(Layer2Policy):
    """Foreground-only policy. The regular Radar config cannot select it."""

    __slots__ = ()

    @classmethod
    def from_path(cls, value):
        try:
            path = absolute_path(value)
            require(path.name == LIVE_APPROVAL_FILENAME, "LAYER2_NOT_AUTHORIZED")
            return cls(True, value, sha256(protected_file(path, root_owned=True)).hexdigest())
        except (OSError, ValueError, TypeError):
            pass
        _raise_sanitized("LAYER2_NOT_AUTHORIZED")

    def require_approval(self, now_ms):
        try:
            require(self.enabled and self.approval_path is not None, "LAYER2_NOT_AUTHORIZED")
            path = absolute_path(self.approval_path)
            require(path.name == LIVE_APPROVAL_FILENAME, "LAYER2_NOT_AUTHORIZED")
            raw = protected_file(path, root_owned=True)
            require(hmac.compare_digest(sha256(raw).hexdigest(), self.approval_sha256), "LAYER2_NOT_AUTHORIZED")
            data = fields(
                json_body(raw),
                "schema mode revoked not_before_ms expires_ms host port allowed_get_routes profile "
                "ca_path ca_sha256 credential_path credential_sha256 symbols cache_ttl_seconds",
                "LAYER2_NOT_AUTHORIZED",
            )
            routes = _approved_routes(data["allowed_get_routes"])
            require(data["schema"] == LIVE_APPROVAL_SCHEMA and data["mode"] == LIVE_MODE
                    and data["revoked"] is False and data["host"] == HOST
                    and type(data["port"]) is int and data["port"] == PORT, "LAYER2_NOT_AUTHORIZED")
            started = bounded_int(data["not_before_ms"], 1, 2**63 - 1, "LAYER2_NOT_AUTHORIZED")
            expires = bounded_int(data["expires_ms"], started + 1, min(started + MAX_APPROVAL_MS, 2**63 - 1),
                                  "LAYER2_NOT_AUTHORIZED")
            require(type(now_ms) is int and started <= now_ms < expires
                    and _pin(data["ca_sha256"]) and _pin(data["credential_sha256"]), "LAYER2_NOT_AUTHORIZED")
            return Layer2Approval(
                self.approval_sha256, started, expires, TransportProfile.parse(data["profile"]), None,
                absolute_path(data["ca_path"]), data["ca_sha256"], absolute_path(data["credential_path"]),
                parse_symbols(data["symbols"]), bounded_int(data["cache_ttl_seconds"], 1, 300, "LAYER2_NOT_AUTHORIZED"),
                data["credential_sha256"], routes, explicit_routes=True,
            )
        except (OSError, ValueError, TypeError):
            pass
        _raise_sanitized("LAYER2_NOT_AUTHORIZED")

    def status(self, now_ms, *, symbols=None):
        status = super().status(now_ms, symbols=symbols)
        return "LAYER2_LIVE_READONLY_AUTHORIZED" if status == "LAYER2_OFFLINE_AUTHORIZED" else status


def require_read_only(route: str, method: str) -> None:
    require(type(method) is str and method == "GET", "LAYER2_GET_REQUIRED")
    require(type(route) is str and route in ALL_READ_ONLY_ROUTES, "LAYER2_ROUTE_FORBIDDEN")


@dataclass(frozen=True, slots=True)
class HistoryPage:
    route: str
    symbol: str
    start_ms: int
    end_ms: int
    limit: int
    page: int = 1

    def __post_init__(self):
        require(type(self.route) is str and self.route in HISTORY_ROUTES and is_symbol(self.symbol),
                "LAYER2_HISTORY_QUERY_INVALID")
        bounded_int(self.start_ms, 1, 253_402_300_799_999, "LAYER2_HISTORY_QUERY_INVALID")
        bounded_int(self.end_ms, self.start_ms, min(self.start_ms + HISTORY_WINDOW_MS - 1, 253_402_300_799_999),
                    "LAYER2_HISTORY_QUERY_INVALID")
        bounded_int(self.limit, 1, HISTORY_PAGE_MAX, "LAYER2_HISTORY_QUERY_INVALID")
        bounded_int(self.page, 1, 1000 if self.route == INCOME and self.start_ms == self.end_ms else 1,
                    "LAYER2_HISTORY_QUERY_INVALID")

    def query(self):
        query = f"symbol={self.symbol}&startTime={self.start_ms}&endTime={self.end_ms}&limit={self.limit}"
        if self.route == INCOME:
            query += f"&page={self.page}"
        return query.encode("ascii")


def _no_private_serialization(self, protocol):
    raise TypeError("LAYER2_PRIVATE_VALUE")


class SignedGET:
    """Opaque wire bytes. Ordinary repr and JSON encoding expose no credentials."""

    __slots__ = ("_wire",)
    __reduce_ex__ = _no_private_serialization

    def __init__(self, wire: bytes):
        self._wire = wire


class _Credentials:
    __slots__ = ("_key", "_secret")
    __reduce_ex__ = _no_private_serialization

    def __init__(self, key, secret):
        self._key = key.encode("ascii")
        self._secret = secret.encode("ascii")

    def sign(self, route: str, *, method: str = "GET", timestamp: int, recv_window: int = MAX_RECV_WINDOW_MS,
             history_page: HistoryPage | None = None):
        require_read_only(route, method)
        require(route not in HISTORY_ROUTES or history_page is not None, "LAYER2_ROUTE_FORBIDDEN")
        require((route not in HISTORY_ROUTES and history_page is None)
                or (type(history_page) is HistoryPage and history_page.route == route), "LAYER2_HISTORY_QUERY_INVALID")
        bounded_int(timestamp, 1, 2**63 - 1, "LAYER2_TIMESTAMP_INVALID")
        bounded_int(recv_window, 1, MAX_RECV_WINDOW_MS, "LAYER2_RECV_WINDOW_INVALID")
        query = f"timestamp={timestamp}&recvWindow={recv_window}".encode("ascii")
        if history_page is not None:
            query = history_page.query() + b"&" + query
        signature = hmac.new(self._secret, query, sha256).hexdigest().encode("ascii")
        target = route.encode("ascii") + b"?" + query + b"&signature=" + signature
        return SignedGET(_wire_get(target, api_key=self._key))

class SyntheticCredentials(_Credentials):
    __slots__ = ()

    def __init__(self, key: str, secret: str):
        require(all(type(value) is str and _SYNTHETIC_VALUE.fullmatch(value) for value in (key, secret)),
                "LAYER2_SYNTHETIC_CREDENTIALS_REQUIRED")
        super().__init__(key, secret)

    @classmethod
    def load(cls, path: str):
        try:
            target = absolute_path(path)
            require(target.name == CREDENTIAL_FILENAME, "LAYER2_CREDENTIALS_UNAVAILABLE")
            raw = protected_file(target)
            data = fields(json_body(raw), "api_key api_secret", "LAYER2_CREDENTIALS_UNAVAILABLE")
            return cls(data["api_key"], data["api_secret"])
        except (OSError, ValueError):
            pass
        # Parser exceptions can retain raw documents in their exception chain.
        _raise_sanitized("LAYER2_CREDENTIALS_UNAVAILABLE")


def _live_credentials(approval):
    try:
        raw = protected_file(approval.credential_path, root_owned=True)
        require(hmac.compare_digest(sha256(raw).hexdigest(), approval.credential_sha256),
                "LAYER2_CREDENTIALS_UNAVAILABLE")
        data = fields(json_body(raw), "api_key api_secret", "LAYER2_CREDENTIALS_UNAVAILABLE")
        require(all(type(value) is str and re.fullmatch(r"[A-Za-z0-9_-]{16,128}", value)
                    for value in data.values()), "LAYER2_CREDENTIALS_UNAVAILABLE")
        return _Credentials(data["api_key"], data["api_secret"])
    except (OSError, ValueError, TypeError):
        pass
    _raise_sanitized("LAYER2_CREDENTIALS_UNAVAILABLE")


def _wire_get(target, *, api_key=None):
    private = b"X-MBX-APIKEY: " + api_key + b"\r\n" if api_key is not None else b""
    return (b"GET " + target + f" HTTP/1.1\r\nHost: {HOST}\r\n".encode("ascii")
            + private + b"Accept: application/json\r\nConnection: keep-alive\r\n\r\n")


class AccountCapture:
    """Verified in-memory bodies and the transaction for their normalized snapshot."""

    __slots__ = ("_bodies", "_db", "_route_statuses", "approval", "boot", "captured")

    def __init__(self, approval, captured, boot, bodies, db, route_statuses=None):
        self.approval, self.captured, self.boot = approval, captured, boot
        self._bodies, self._db = bodies, db
        self._route_statuses = dict(route_statuses) if route_statuses is not None else {
            route: "OK" for route in bodies
        }

    @property
    def captured_ms(self):
        return self.captured.wall_ms

    def has_route(self, route: str) -> bool:
        require_read_only(route, "GET")
        return route in self._bodies

    def route_status(self, route: str) -> str:
        require_read_only(route, "GET")
        return self._route_statuses.get(route, "UNQUERIED")

    def _read_json(self, route):
        require_read_only(route, "GET")
        try:
            return json_body(self._bodies[route])
        except (KeyError, ValueError):
            pass
        raise SourceBlocked("LAYER2_RESPONSE_INVALID")


class Layer2Transport:
    """Fixed origins, verified clock brackets, and a durable stop guard."""

    def __init__(self, policy: Layer2Policy, store: Layer2Store, *, clock=None, boot=None, recv_window=5000):
        self.policy = policy
        self.store = store
        self.clock = SystemClock() if clock is None else clock
        self.boot = boot
        self.recv_window = bounded_int(recv_window, 1, MAX_RECV_WINDOW_MS, "LAYER2_RECV_WINDOW_INVALID")

    @contextmanager
    def capture(self, *, include_open_orders: bool = False, include_algo_orders: bool = False,
                allow_algo_unsupported: bool = True):
        # File/SQLite/HTTP exceptions can carry private values in their detail or chain.
        routes = list(FETCH_ORDER)
        if include_open_orders:
            routes.append(OPEN_ORDERS)
        if include_algo_orders:
            routes.append(OPEN_ALGO_ORDERS)
        optional = frozenset({OPEN_ALGO_ORDERS}) if include_algo_orders and allow_algo_unsupported else frozenset()
        with self._capture(routes=tuple(routes), optional_unsupported=optional) as snapshot:
            yield snapshot

    @contextmanager
    def capture_guardian(self, approval):
        """Capture portfolio risk and explicitly granted protection routes together."""
        orders = tuple(route for route in OPEN_ORDER_FETCH_ORDER
                       if approval.explicit_routes and route in approval.allowed_routes)
        with self._capture(routes=(*FETCH_ORDER, *orders), optional_unsupported=frozenset(orders),
                           expected_approval=approval) as capture:
            yield capture

    @contextmanager
    def capture_open_orders(self, *, include_algo_orders: bool = True, allow_algo_unsupported: bool = True):
        """Lightweight signed-GET capture for normal and optional conditional/Algo open orders."""
        routes = (OPEN_ORDERS, OPEN_ALGO_ORDERS) if include_algo_orders else (OPEN_ORDERS,)
        optional = {OPEN_ORDERS}
        if include_algo_orders and allow_algo_unsupported:
            optional.add(OPEN_ALGO_ORDERS)
        with self._capture(routes=routes, optional_unsupported=frozenset(optional),
                           account_capture=False) as snapshot:
            yield snapshot

    def require_history_approval(self, page: HistoryPage):
        require(type(page) is HistoryPage, "LAYER2_HISTORY_QUERY_INVALID")
        now = self.clock.sample().wall_ms
        approval = self.policy.require_approval(now)
        self._check_history_scope(page, approval, now)

    def history_scope(self, symbol):
        """Verify the local route approval and stop guard without sending a request."""
        stamp = self.clock.sample()
        approval = self.policy.require_approval(stamp.wall_ms)
        require(symbol in approval.symbols, "LAYER2_NOT_AUTHORIZED")
        routes = HISTORY_ROUTES & approval.allowed_routes
        if routes:
            with self.store.connection() as db:
                self.store.require_ready(db, stamp, self.boot if self.boot is not None else boot_id())
        return routes

    @staticmethod
    def _check_history_scope(page, approval, now):
        require(page.route in approval.allowed_routes and page.symbol in approval.symbols, "LAYER2_NOT_AUTHORIZED")
        require(page.end_ms <= now, "LAYER2_HISTORY_QUERY_INVALID")

    def history_page(self, page: HistoryPage) -> list:
        """Fetch one verified history page without clearing the account snapshot."""
        require(type(page) is HistoryPage, "LAYER2_HISTORY_QUERY_INVALID")
        with self._capture(routes=(page.route,), account_capture=False, history_page=page) as snapshot:
            rows = snapshot._read_json(page.route)
            require(type(rows) is list and len(rows) <= page.limit, "LAYER2_HISTORY_RESPONSE_INVALID")
        return rows

    @contextmanager
    def _capture(self, *, routes=FETCH_ORDER, optional_unsupported=frozenset(), account_capture=True,
                 history_page=None, expected_approval=None):
        scope = ACCOUNT_CAPTURE if account_capture else AUXILIARY_CAPTURE
        route, step = None, 0
        failure = None
        try:
            initial = self.clock.sample()
            try:
                approval = self.policy.require_approval(initial.wall_ms)
                require(expected_approval is None or approval == expected_approval, "LAYER2_NOT_AUTHORIZED")
            except SourceBlocked:
                if account_capture and self.store.path.exists():
                    with self.store.connection(write=True) as db:
                        self.store.start_capture(db, scope)
                        db.execute("DELETE FROM account_snapshot")
                        self.store.finish_capture(db, scope, "FAILED", reason="LAYER2_NOT_AUTHORIZED", step=0)
                raise
            require(type(routes) is tuple and len(routes) > 0, "LAYER2_ROUTE_FORBIDDEN")
            for requested in routes:
                require_read_only(requested, "GET")
                require(requested in approval.allowed_routes, "LAYER2_NOT_AUTHORIZED")
            if history_page is not None:
                self._check_history_scope(history_page, approval, initial.wall_ms)
            boot = self.boot if self.boot is not None else boot_id()
            if account_capture:
                # Commit the lockout before network I/O. It survives a failed
                # capture transaction or an interrupted process.
                with self.store.connection(write=True) as db:
                    attempt = self.store.start_capture(db, scope)
            with self.store.connection(write=True) as db:
                if account_capture:
                    require(db.execute(
                        "SELECT attempt,status FROM capture_status WHERE id=?", (scope,),
                    ).fetchone() == (attempt, "PENDING"), "LAYER2_CAPTURE_SUPERSEDED")
                else:
                    self.store.start_capture(db, scope)
                bodies = {}
                route_statuses = {}
                try:
                    self.store.require_ready(db, initial, boot)
                    reject_environment(approval.profile)
                    context = pinned_context(approval.ca_path, approval.ca_sha256, private_ca=True)
                    self._recheck(approval, self.clock.sample().wall_ms)
                    creds = (SyntheticCredentials.load(str(approval.credential_path))
                             if approval.fixture_port is not None else _live_credentials(approval))
                    deadline = time.monotonic() + CAPTURE_TIMEOUT_MS / 1000
                    with ExitStack() as connection:
                        route, step = TIME, 1
                        sent, received, body, tls = self._request(
                            db, boot, approval, context, initial, deadline, route, connection, None,
                        )
                        first = VenueTime.bracket(sent, received, self._venue_ms(body))
                        for step, route in enumerate(routes, 2):
                            _, _, body, tls = self._request(
                                db, boot, approval, context, initial, deadline, route, connection, tls, first, creds,
                                allow_unsupported=route in optional_unsupported, history_page=history_page,
                            )
                            if body is not None:
                                bodies[route] = body
                            route_statuses[route] = "UNSUPPORTED" if body is None else "OK"
                        route, step = TIME, step + 1
                        sent, received, body, _ = self._request(
                            db, boot, approval, context, initial, deadline, route, connection, tls,
                        )
                        closing = VenueTime.bracket(sent, received, self._venue_ms(body))
                        first.reconcile(closing).check_width()
                        self._recheck(approval, received.wall_ms)
                    route, step = None, step + 1
                    db.execute("SAVEPOINT normalize_snapshot")
                    try:
                        yield AccountCapture(approval, first.anchor, boot, bodies, db, route_statuses)
                        completed = self.clock.sample()
                        check_elapsed(received, completed, TIMING_MODEL)
                        self._recheck(approval, completed.wall_ms)
                    except BaseException:
                        db.execute("ROLLBACK TO normalize_snapshot")
                        raise
                    finally:
                        db.execute("RELEASE normalize_snapshot")
                except (OSError, ValueError, TypeError, sqlite3.Error, http.client.HTTPException) as exc:
                    failure = self._capture_failure_code(exc)
                finally:
                    bodies.clear()
                if failure is not None:
                    if failure == "STICKY_VENUE_STOP" or (account_capture and failure not in _RETAIN_SNAPSHOT):
                        db.execute("DELETE FROM account_snapshot")
                    self.store.finish_capture(db, scope, "FAILED", reason=failure, route=route, step=step)
                else:
                    self.store.finish_capture(db, scope, "NO_SNAPSHOT" if account_capture else "AVAILABLE",
                                              pending_only=True)
        except (OSError, ValueError, TypeError, sqlite3.Error, http.client.HTTPException) as exc:
            failure = self._capture_failure_code(exc)
        if failure is not None:
            _raise_sanitized(failure, route=route, step=step)

    @staticmethod
    def _capture_failure_code(exc):
        if isinstance(exc, SourceBlocked):
            return exc.code
        if isinstance(exc, ssl.SSLError):
            return "TLS_ERROR"
        if isinstance(exc, (sqlite3.Error, OSError)):
            return "STORAGE_ERROR"
        if isinstance(exc, http.client.HTTPException):
            return "HTTP_ERROR"
        return "PARSE_OR_CONTRACT_ERROR"

    def _recheck(self, approval, now_ms):
        require(self.policy.require_approval(now_ms) == approval, "LAYER2_NOT_AUTHORIZED")

    @staticmethod
    def _venue_ms(body):
        try:
            parsed = fields(json_body(body), "serverTime", "LAYER2_TIME_SCHEMA")
            return parsed["serverTime"]
        except ValueError:
            pass
        raise SourceBlocked("LAYER2_TIME_SCHEMA")

    def _connect(self, db, boot, approval, context, deadline, connection):
        if approval.profile.proxy_port is not None or approval.fixture_port is not None:
            peer, port = "127.0.0.1", approval.profile.proxy_port or approval.fixture_port
        else:
            peer, port = resolve_direct(deadline), PORT
            require(public_ipv4(peer), "NON_PUBLIC_DIRECT_DNS")
        conn = connection.enter_context(socket_to(peer, port, deadline))
        if approval.profile.mode == "EXPLICIT_LOCAL_PROXY":
            terminal = proxy_connect(conn, deadline, TIMING_MODEL.idle_ms, loopback_port=approval.fixture_port)
            if terminal is not None:
                self.store.require_success(db, terminal.status, terminal.headers.get("retry-after"),
                                           self.clock.sample(), boot)
        conn.settimeout(remaining(deadline))
        tls = connection.enter_context(context.wrap_socket(conn, server_hostname=HOST))
        require(tls.version() in {"TLSv1.2", "TLSv1.3"} and tls.selected_alpn_protocol() in {None, "http/1.1"}
                and bool(tls.getpeercert(binary_form=True)), "TLS_PROTOCOL_INVALID")
        return tls

    @staticmethod
    def _peer_open(tls):
        # With no pipelining, bytes here would precede the next request.
        tls.setblocking(False)
        try:
            data = tls.recv(1)
        except ssl.SSLWantReadError:
            return True
        except _DISCONNECTED:
            return False
        require(not data, "UNEXPECTED_HTTP_DATA")
        return False

    def _request(self, db, boot, approval, context, initial, capture_deadline, route, connection, tls,
                 first=None, credentials=None, *, allow_unsupported=False, history_page=None):
        started = time.monotonic()
        sent = self.clock.sample()
        self._recheck(approval, sent.wall_ms)
        check_elapsed(initial, sent, TIMING_MODEL)
        require(sent.mono_ms - initial.mono_ms < CAPTURE_TIMEOUT_MS, "LAYER2_CAPTURE_DEADLINE")
        deadline = min(capture_deadline, started + TIMING_MODEL.request_timeout_ms / 1000)
        conn_deadline = min(deadline, started + TIMING_MODEL.connect_ms / 1000)
        limits = WireLimits(
            connect_ms=TIMING_MODEL.connect_ms,
            idle_ms=TIMING_MODEL.idle_ms,
            max_transfer_bytes=MAX_ACCOUNT_BODY,
            max_decoded_bytes=MAX_ACCOUNT_BODY if route in ALL_READ_ONLY_ROUTES else MAX_TIME_BODY,
        )
        timeout_code = "CONNECT_TIMEOUT"
        try:
            if tls is not None and not self._peer_open(tls):
                connection.close()
                tls = None
            while True:
                reused = tls is not None
                if not reused:
                    timeout_code = "CONNECT_TIMEOUT"
                    tls = self._connect(db, boot, approval, context, conn_deadline, connection)
                timeout_code = "READ_TIMEOUT"
                wire_time = self.clock.sample()
                self._recheck(approval, wire_time.wall_ms)
                check_elapsed(sent, wire_time, TIMING_MODEL)
                if credentials is not None:
                    check_elapsed(first.anchor, wire_time, TIMING_MODEL)
                    venue = first.projected(wire_time)
                    venue.check_width()
                    require(venue.upper_ms - venue.lower_ms < self.recv_window, "CLOCK_UNCERTAIN")
                    wire = credentials.sign(
                        route, timestamp=venue.lower_ms, recv_window=self.recv_window, history_page=history_page,
                    )._wire
                else:
                    require(route == TIME, "LAYER2_ROUTE_FORBIDDEN")
                    wire = _wire_get(TIME.encode("ascii"))
                tls.settimeout(min(remaining(deadline), TIMING_MODEL.idle_ms / 1000))
                # Only reconnect before any request bytes are accepted by
                # TLS. A response failure after send consumes this GET.
                try:
                    written = tls.send(wire)
                except _DISCONNECTED:
                    if not reused:
                        raise
                    written = 0
                if written == 0 and reused:
                    connection.close()
                    tls = None
                    continue
                require(written > 0, "REMOTE_DISCONNECTED")
                if written < len(wire):
                    tls.settimeout(min(remaining(deadline), TIMING_MODEL.idle_ms / 1000))
                    tls.sendall(wire[written:])
                break

            raw = BoundedRead(tls, deadline, limits)
            with http.client.HTTPResponse(ResponseSocket(raw), method="GET") as response:
                response.begin()
                retries = response.headers.get_all("Retry-After", [])
                if allow_unsupported and response.status in (400, 404, 501):
                    body = None
                else:
                    self.store.require_success(db, response.status, retries[0] if len(retries) == 1 else None,
                                               self.clock.sample(), boot)
                    require(response.getheader("Content-Type", "").split(";", 1)[0].strip().lower() == "application/json",
                            "LAYER2_RESPONSE_TYPE")
                    body, _ = entity(response, limits.max_decoded_bytes, deadline)
                    remaining(deadline)
                explicit_close = any(token.strip().lower() == "close"
                                     for value in response.headers.get_all("Connection", [])
                                     for token in value.split(","))
                reusable = body is not None and response.version == 11 and not response.will_close and not explicit_close
            if reusable:
                require(raw.read_ahead == 0, "UNEXPECTED_HTTP_DATA")
            else:
                connection.close()
                tls = None
        except SourceBlocked as exc:
            if exc.code == "DIRECT_DNS_FAILED" and isinstance(exc.__cause__, TimeoutExpired):
                raise SourceBlocked("CONNECT_TIMEOUT") from None
            if exc.code in {"TRUNCATED_HTTP_BODY", "PROXY_CONNECT_TRUNCATED"}:
                raise SourceBlocked("REMOTE_DISCONNECTED") from None
            raise
        except TimeoutError:
            raise SourceBlocked(timeout_code) from None
        except (*_DISCONNECTED, http.client.IncompleteRead) as exc:
            if timeout_code == "CONNECT_TIMEOUT" and isinstance(exc, ssl.SSLError):
                raise SourceBlocked("TLS_ERROR") from None
            raise SourceBlocked("REMOTE_DISCONNECTED") from None
        except ssl.SSLError:
            raise SourceBlocked("TLS_ERROR") from None
        except (http.client.HTTPException, OSError):
            raise SourceBlocked("HTTP_ERROR") from None
        received = self.clock.sample()
        check_elapsed(sent, received, TIMING_MODEL)
        check_elapsed(initial, received, TIMING_MODEL)
        require(received.mono_ms - initial.mono_ms <= CAPTURE_TIMEOUT_MS
                and received.mono_ms - sent.mono_ms <= TIMING_MODEL.request_timeout_ms, "LAYER2_CAPTURE_DEADLINE")
        if first is not None:
            first.projected(received).check_width()
        return sent, received, body, tls
