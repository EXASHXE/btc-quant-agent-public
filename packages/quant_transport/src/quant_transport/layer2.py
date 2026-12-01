"""Owner-pinned, synthetic-only USD-M signed GET transport.

The address on both direct and tunneled paths is loopback. Binance's API
hostname is used only for the HTTP Host field and fixture TLS verification.
"""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from hashlib import sha256
import hmac
import http.client
from pathlib import Path
import re
import time

from .budget import boot_id
from .clock import SystemClock, TIMING_MODEL, VenueTime, check_elapsed
from .http_entity import BoundedRead, ResponseSocket, WireLimits, entity, json_body, remaining
from .layer2_store import Layer2Store
from .routes import HOST, TIME, SYMBOLS, SourceBlocked, parse_symbols, require
from .scope import TransportProfile, absolute_path, bounded_int, fields, protected_file, reject_environment
from .transport_v3 import pinned_context, proxy_connect, socket_to

BALANCE = "/fapi/v2/balance"
POSITION_RISK = "/fapi/v2/positionRisk"
ACCOUNT = "/fapi/v2/account"
READ_ONLY_ROUTES = frozenset({BALANCE, POSITION_RISK, ACCOUNT})
FETCH_ORDER = (ACCOUNT, BALANCE, POSITION_RISK)
APPROVAL_SCHEMA = "QUANT_LAYER2_READONLY_APPROVAL_V1"
APPROVAL_FILENAME = "layer2-offline-approval.json"
OFFLINE_MODE = "OFFLINE_LOOPBACK"
MAX_APPROVAL_MS = 86_400_000
MAX_BODY = 512 * 1024
CAPTURE_TIMEOUT_MS = 30_000
MAX_RECV_WINDOW_MS = 5000
CREDENTIAL_FILENAME = "synthetic-credentials.json"
CA_FILENAME = "synthetic-ca.pem"
_SHA = re.compile(r"[a-f0-9]{64}")
_SYNTHETIC_VALUE = re.compile(r"fixture_[A-Za-z0-9_-]{8,96}")


def _pin(value):
    return type(value) is str and _SHA.fullmatch(value) is not None


@dataclass(frozen=True, slots=True)
class Layer2Approval:
    sha256: str
    not_before_ms: int
    expires_ms: int
    profile: TransportProfile
    fixture_port: int
    ca_path: Path
    ca_sha256: str
    credential_path: Path
    symbols: tuple[str, ...]
    cache_ttl_seconds: int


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
        require(type(value) is dict and value.keys() <= {"enabled", "approval_path", "approval_sha256"},
                "INVALID_LAYER2_CONFIG")
        return cls(**value)

    def require_approval(self, now_ms: int) -> Layer2Approval:
        require(self.enabled and self.approval_path is not None, "LAYER2_NOT_AUTHORIZED")
        try:
            path = absolute_path(self.approval_path)
            require(path.name == APPROVAL_FILENAME, "LAYER2_NOT_AUTHORIZED")
            raw = protected_file(path)
            require(hmac.compare_digest(sha256(raw).hexdigest(), self.approval_sha256), "LAYER2_NOT_AUTHORIZED")
            data = fields(
                json_body(raw),
                "schema mode revoked not_before_ms expires_ms profile fixture_port ca_sha256 symbols cache_ttl_seconds",
                "LAYER2_NOT_AUTHORIZED",
            )
            require(data["schema"] == APPROVAL_SCHEMA and data["mode"] == OFFLINE_MODE and data["revoked"] is False,
                    "LAYER2_NOT_AUTHORIZED")
            started = bounded_int(data["not_before_ms"], 1, 2**63 - 1, "LAYER2_NOT_AUTHORIZED")
            expires = bounded_int(data["expires_ms"], started + 1, min(started + MAX_APPROVAL_MS, 2**63 - 1),
                                  "LAYER2_NOT_AUTHORIZED")
            require(type(now_ms) is int and started <= now_ms < expires and _pin(data["ca_sha256"]),
                    "LAYER2_NOT_AUTHORIZED")
            profile = TransportProfile.parse(data["profile"])
            fixture_port = bounded_int(data["fixture_port"], 1024, 65535, "LAYER2_NOT_AUTHORIZED")
            require(profile.proxy_port != fixture_port, "LAYER2_NOT_AUTHORIZED")
            return Layer2Approval(
                self.approval_sha256, started, expires, profile, fixture_port,
                path.with_name(CA_FILENAME), data["ca_sha256"], path.with_name(CREDENTIAL_FILENAME),
                parse_symbols(data["symbols"]), bounded_int(data["cache_ttl_seconds"], 1, 300, "LAYER2_NOT_AUTHORIZED"),
            )
        except (OSError, ValueError, TypeError):
            pass
        raise SourceBlocked("LAYER2_NOT_AUTHORIZED")

    def status(self, now_ms: int, *, symbols=None) -> str:
        if not self.enabled:
            return "LAYER2_LOCKED"
        try:
            approval = self.require_approval(now_ms)
            require(symbols is None or approval.symbols == symbols, "LAYER2_NOT_AUTHORIZED")
        except SourceBlocked:
            return "LAYER2_NOT_AUTHORIZED"
        return "LAYER2_OFFLINE_AUTHORIZED"


def require_read_only(route: str, method: str) -> None:
    require(type(method) is str and method == "GET", "LAYER2_GET_REQUIRED")
    require(type(route) is str and route in READ_ONLY_ROUTES, "LAYER2_ROUTE_FORBIDDEN")


def _no_private_serialization(self, protocol):
    raise TypeError("LAYER2_PRIVATE_VALUE")


class SignedGET:
    """Opaque wire bytes. Ordinary repr and JSON encoding expose no credentials."""

    __slots__ = ("_wire",)
    __reduce_ex__ = _no_private_serialization

    def __init__(self, wire: bytes):
        self._wire = wire


class SyntheticCredentials:
    __slots__ = ("_key", "_secret")
    __reduce_ex__ = _no_private_serialization

    def __init__(self, key: str, secret: str):
        require(all(type(value) is str and _SYNTHETIC_VALUE.fullmatch(value) for value in (key, secret)),
                "LAYER2_SYNTHETIC_CREDENTIALS_REQUIRED")
        self._key = key.encode("ascii")
        self._secret = secret.encode("ascii")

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
        raise SourceBlocked("LAYER2_CREDENTIALS_UNAVAILABLE")

    def sign(self, route: str, *, method: str = "GET", timestamp: int, recv_window: int = MAX_RECV_WINDOW_MS):
        require_read_only(route, method)
        bounded_int(timestamp, 1, 2**63 - 1, "LAYER2_TIMESTAMP_INVALID")
        bounded_int(recv_window, 1, MAX_RECV_WINDOW_MS, "LAYER2_RECV_WINDOW_INVALID")
        query = f"timestamp={timestamp}&recvWindow={recv_window}".encode("ascii")
        signature = hmac.new(self._secret, query, sha256).hexdigest().encode("ascii")
        target = route.encode("ascii") + b"?" + query + b"&signature=" + signature
        return SignedGET(_wire_get(target, api_key=self._key))


def _wire_get(target, *, api_key=None):
    private = b"X-MBX-APIKEY: " + api_key + b"\r\n" if api_key is not None else b""
    return (b"GET " + target + f" HTTP/1.1\r\nHost: {HOST}\r\n".encode("ascii")
            + private + b"Accept: application/json\r\nConnection: close\r\n\r\n")


class AccountCapture:
    """Verified in-memory bodies and the transaction for their normalized snapshot."""

    __slots__ = ("approval", "captured", "boot", "_bodies", "_db")

    def __init__(self, approval, captured, boot, bodies, db):
        self.approval, self.captured, self.boot = approval, captured, boot
        self._bodies, self._db = bodies, db

    @property
    def captured_ms(self):
        return self.captured.wall_ms

    def _read_json(self, route):
        require_read_only(route, "GET")
        try:
            return json_body(self._bodies[route])
        except (KeyError, ValueError):
            pass
        raise SourceBlocked("LAYER2_RESPONSE_INVALID")


class Layer2Transport:
    """Fixed loopback routes, verified clock brackets, and a durable stop guard."""

    def __init__(self, policy: Layer2Policy, store: Layer2Store, *, clock=None, boot=None, recv_window=5000):
        self.policy = policy
        self.store = store
        self.clock = SystemClock() if clock is None else clock
        self.boot = boot
        self.recv_window = bounded_int(recv_window, 1, MAX_RECV_WINDOW_MS, "LAYER2_RECV_WINDOW_INVALID")

    @contextmanager
    def capture(self):
        initial = self.clock.sample()
        approval = self.policy.require_approval(initial.wall_ms)
        boot = self.boot if self.boot is not None else boot_id()
        failure = None
        with self.store.connection(write=True) as db:
            self.store.require_ready(db, initial, boot)
            db.execute("DELETE FROM account_snapshot")
            bodies = {}
            try:
                reject_environment(approval.profile)
                tls = pinned_context(approval.ca_path, approval.ca_sha256)
                creds = SyntheticCredentials.load(str(approval.credential_path))
                deadline = time.monotonic() + CAPTURE_TIMEOUT_MS / 1000
                sent, received, body = self._request(db, boot, approval, tls, initial, deadline, TIME)
                first = VenueTime.bracket(sent, received, self._venue_ms(body))
                for route in FETCH_ORDER:
                    _, _, bodies[route] = self._request(
                        db, boot, approval, tls, initial, deadline, route, first, creds,
                    )
                sent, received, body = self._request(db, boot, approval, tls, initial, deadline, TIME)
                closing = VenueTime.bracket(sent, received, self._venue_ms(body))
                first.reconcile(closing).check_width()
                self._recheck(approval, received.wall_ms)
                yield AccountCapture(approval, first.anchor, boot, bodies, db)
                completed = self.clock.sample()
                check_elapsed(received, completed, TIMING_MODEL)
                self._recheck(approval, completed.wall_ms)
            except SourceBlocked as exc:
                failure = SourceBlocked(exc.code)
            except (OSError, ValueError, http.client.HTTPException):
                failure = SourceBlocked("LAYER2_CAPTURE_FAILED")
            finally:
                bodies.clear()
            if failure is not None:
                db.execute("DELETE FROM account_snapshot")
        if failure is not None:
            raise failure from None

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

    def _request(self, db, boot, approval, context, initial, capture_deadline, route, first=None, credentials=None):
        started = time.monotonic()
        sent = self.clock.sample()
        self._recheck(approval, sent.wall_ms)
        check_elapsed(initial, sent, TIMING_MODEL)
        elapsed = sent.mono_ms - initial.mono_ms
        require(elapsed < CAPTURE_TIMEOUT_MS, "LAYER2_CAPTURE_DEADLINE")
        deadline = min(capture_deadline, started + TIMING_MODEL.request_timeout_ms / 1000)
        conn_deadline = min(deadline, started + TIMING_MODEL.connect_ms / 1000)
        with ExitStack() as stack:
            port = approval.profile.proxy_port or approval.fixture_port
            conn = stack.enter_context(socket_to("127.0.0.1", port, conn_deadline))
            if approval.profile.mode == "EXPLICIT_LOCAL_PROXY":
                terminal = proxy_connect(conn, conn_deadline, TIMING_MODEL.idle_ms, loopback_port=approval.fixture_port)
                if terminal is not None:
                    self.store.require_success(db, terminal.status, terminal.headers.get("retry-after"),
                                               self.clock.sample(), boot)
            conn.settimeout(remaining(conn_deadline))
            tls = stack.enter_context(context.wrap_socket(conn, server_hostname=HOST))
            require(tls.version() in {"TLSv1.2", "TLSv1.3"} and tls.selected_alpn_protocol() in {None, "http/1.1"}
                    and bool(tls.getpeercert(binary_form=True)), "TLS_PROTOCOL_INVALID")
            wire_time = self.clock.sample()
            self._recheck(approval, wire_time.wall_ms)
            check_elapsed(sent, wire_time, TIMING_MODEL)
            if credentials is not None:
                check_elapsed(first.anchor, wire_time, TIMING_MODEL)
                venue = first.projected(wire_time)
                venue.check_width()
                require(venue.upper_ms - venue.lower_ms < self.recv_window, "CLOCK_UNCERTAIN")
                wire = credentials.sign(route, timestamp=venue.lower_ms, recv_window=self.recv_window)._wire
            else:
                require(route == TIME, "LAYER2_ROUTE_FORBIDDEN")
                wire = _wire_get(TIME.encode("ascii"))
            tls.settimeout(min(remaining(deadline), TIMING_MODEL.idle_ms / 1000))
            tls.sendall(wire)
            limits = WireLimits(connect_ms=TIMING_MODEL.connect_ms, idle_ms=TIMING_MODEL.idle_ms)
            raw = BoundedRead(tls, deadline, limits)
            with http.client.HTTPResponse(ResponseSocket(raw), method="GET") as response:
                response.begin()
                retries = response.headers.get_all("Retry-After", [])
                self.store.require_success(db, response.status, retries[0] if len(retries) == 1 else None,
                                           self.clock.sample(), boot)
                require(response.getheader("Content-Type", "").split(";", 1)[0].strip().lower() == "application/json",
                        "LAYER2_RESPONSE_TYPE")
                body, _ = entity(response, MAX_BODY, deadline)
                remaining(deadline)
        received = self.clock.sample()
        check_elapsed(sent, received, TIMING_MODEL)
        check_elapsed(initial, received, TIMING_MODEL)
        require(received.mono_ms - initial.mono_ms <= CAPTURE_TIMEOUT_MS
                and received.mono_ms - sent.mono_ms <= TIMING_MODEL.request_timeout_ms, "LAYER2_CAPTURE_DEADLINE")
        if first is not None:
            first.projected(received).check_width()
        return sent, received, body
