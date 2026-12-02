"""Bounded HTTP exchanges over a scan-scoped TLS connection."""

import hashlib
import http.client
import ipaddress
import os
import re
import socket
import ssl
import stat
import subprocess
import time
from contextlib import nullcontext, suppress
from dataclasses import dataclass

from .budget import BudgetLedger, PERMANENT, Spend
from .clock import SystemClock, TIMING_MODEL
from .http_entity import BoundedRead, ResponseSocket, WireLimits, audit_headers, entity, remaining
from .routes import HOST, INSTRUMENTS, PLAN_REQUEST_LIMIT, PORT, Request, SourceBlocked, require
from .scope import SYSTEM_CA, open_directory, reject_environment

PROFILE = "PERSONAL_TRANSPORT_V3"
MAX_PROXY_HEADER = 8192
MAX_CA_BYTES = 4_000_000


@dataclass(frozen=True)
class Reply:
    status: int
    headers: dict
    body: bytes
    tls: dict | None = None


def public_ipv4(value):
    try:
        ip = ipaddress.IPv4Address(value)
    except (ipaddress.AddressValueError, TypeError):
        return False
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_loopback)


def resolve_direct(deadline):
    """Use the OS NSS policy in a resolver process bounded by the connect deadline."""
    try:
        result = subprocess.run(
            ["/usr/bin/getent", "ahostsv4", HOST], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            check=True, timeout=remaining(deadline),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SourceBlocked("DIRECT_DNS_FAILED") from exc
    require(0 < len(result.stdout) <= 65_536, "DNS_ANSWER_SIZE")
    lines = [line.split() for line in result.stdout.decode("ascii").splitlines()]
    addresses = tuple(dict.fromkeys(line[0] for line in lines if len(line) >= 2 and line[1] == "STREAM"))
    require(addresses and len(addresses) <= 64 and all(map(public_ipv4, addresses)), "NON_PUBLIC_DIRECT_DNS")
    remaining(deadline)
    # A new TLS connection may see a new CDN address.
    return addresses[0]


def socket_to(host, port, deadline):
    conn = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        conn.settimeout(remaining(deadline))
        conn.connect((host, port))
        require(conn.getpeername()[:2] == (host, port), "TCP_PEER_MISMATCH")
        return conn
    except BaseException:
        conn.close()
        raise


def proxy_connect(conn, deadline, idle_ms, *, loopback_port=None):
    target = f"{HOST}:{PORT}"
    if loopback_port is not None:
        require(type(loopback_port) is int and 1024 <= loopback_port <= 65535, "LOCAL_TUNNEL_PORT_INVALID")
        target = f"127.0.0.1:{loopback_port}"
    conn.settimeout(min(remaining(deadline), idle_ms / 1000))
    conn.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode("ascii"))
    block = bytearray()
    while not block.endswith(b"\r\n\r\n"):
        require(len(block) < MAX_PROXY_HEADER, "PROXY_CONNECT_HEADER_TOO_LARGE")
        conn.settimeout(min(remaining(deadline), idle_ms / 1000))
        part = conn.recv(1)
        require(bool(part), "PROXY_CONNECT_TRUNCATED")
        block.extend(part)
    status, *lines = bytes(block[:-4]).split(b"\r\n")
    match = re.fullmatch(rb"HTTP/1\.1 ([0-9]{3})(?: [\x20-\x7e]*)?", status)
    require(match is not None, "PROXY_CONNECT_STATUS_INVALID")
    status_code = int(match[1])
    require(status_code == 200 or status_code in (PERMANENT | {429}), "PROXY_CONNECT_REFUSED", str(status_code))
    seen = set()
    headers = []
    for line in lines:
        header = re.fullmatch(rb"([!#$%&'*+.^_\x60|~0-9A-Za-z-]+):[ \t]*([\x20-\x7e\t]*)", line)
        require(header is not None, "PROXY_CONNECT_HEADER_INVALID")
        name = header[1].lower()
        require(name not in seen and name not in {b"transfer-encoding", b"proxy-authenticate"},
                "PROXY_CONNECT_HEADER_INVALID")
        require(name != b"content-length" or header[2].strip() == b"0", "PROXY_CONNECT_BODY_FORBIDDEN")
        seen.add(name)
        headers.append((name.decode("ascii"), header[2].decode("ascii").strip()))
    if status_code != 200:
        return Reply(status_code, audit_headers(headers), b"")
    return None


def pinned_context(path, expected, *, private_ca=False):
    if private_ca:
        require(path is not None and path.is_absolute() and ".." not in path.parts
                and not path.is_relative_to("/etc/ssl/certs"), "CA_BUNDLE_DEDICATED_PATH_REQUIRED")
    if path is None:
        reject_environment()
        require(expected == SYSTEM_CA, "CA_BUNDLE_PIN_MISMATCH")
        context = ssl.create_default_context()
    else:
        try:
            parent = open_directory(path.parent) if private_ca else nullcontext(None)
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
            with parent as directory, os.fdopen(
                os.open(path.name if private_ca else path, flags, dir_fd=directory), "rb",
            ) as stream:
                info = os.fstat(stream.fileno())
                require(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= MAX_CA_BYTES, "CA_BUNDLE_FILE")
                if private_ca:
                    require(info.st_uid == os.geteuid() and info.st_nlink == 1
                            and (info.st_uid != 0 or info.st_gid == 0)
                            and stat.S_IMODE(info.st_mode) == 0o600, "CA_BUNDLE_PERMISSIONS")
                pem = stream.read(MAX_CA_BYTES + 1)
                if private_ca:
                    after = os.fstat(stream.fileno())
                    require(len(pem) == info.st_size and after.st_ctime_ns == info.st_ctime_ns,
                            "CA_BUNDLE_CHANGED")
        except (OSError, SourceBlocked) as exc:
            if isinstance(exc, SourceBlocked) and exc.code != "PROTECTED_DIRECTORY_OPEN_FAILED":
                raise
            raise SourceBlocked("CA_BUNDLE_OPEN_FAILED", type(exc).__name__) from exc
        require(len(pem) <= MAX_CA_BYTES and hashlib.sha256(pem).hexdigest() == expected, "CA_BUNDLE_PIN_MISMATCH")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cadata=pem.decode("ascii"))
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.verify_mode = ssl.CERT_REQUIRED
    context.check_hostname = True
    context.hostname_checks_common_name = False
    context.set_alpn_protocols(["http/1.1"])
    return context


# One tunnel, at most one full ten-symbol Plan A, with no cross-scan reuse.
PROXY_KEEPALIVE_REQUEST_LIMIT = PLAN_REQUEST_LIMIT


class TransportV3:
    def __init__(self, confirmation):
        confirmation.check()
        self.scope = confirmation.scope
        reject_environment(self.scope.transport_profile)
        self.context = pinned_context(self.scope.ca_bundle_path, self.scope.ca_bundle_sha256)
        self._conn = self._tls = self._proof = self._scan = None
        self._reuse_count = 0
        self._reuse_until = 0.0

    def begin_scan(self, ledger):
        self._scan_health = None
        if self.scope.transport_profile.mode != "EXPLICIT_LOCAL_PROXY":
            return "DISABLED"
        return ledger.proxy_scan_begin(self.scope.transport_profile)

    def end_scan(self, ledger, breaker_state):
        if breaker_state == "DISABLED":
            return breaker_state
        return ledger.proxy_scan_end(
            self.scope.transport_profile, breaker_state, failed=self._scan_health == "FAILED",
            reached_venue=self._scan_health == "REACHED",
        )

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        tls, connection = self._tls, self._conn
        self._conn = self._tls = self._proof = self._scan = None
        self._reuse_count = 0
        self._reuse_until = 0.0
        for sock in (tls, connection):
            if sock is not None:
                with suppress(OSError):
                    sock.close()

    def send(self, spend, deadline):
        wire_started = False
        try:
            require(type(spend) is Spend and type(spend.request) is Request and type(spend.ledger) is BudgetLedger,
                    "SPEND_REQUIRED_OR_ALREADY_SENT")
            request = spend.request
            weight, payload = request.validate(self.scope.funding.assumed_debit_d, self.scope.symbols)
            require(spend.weight == weight, "SPEND_REQUEST_MISMATCH")
            reject_environment(self.scope.transport_profile)
            policy = TIMING_MODEL
            route_timeout = policy.exchange_info_timeout_ms if request.route == INSTRUMENTS else policy.request_timeout_ms
            start = time.monotonic()
            request_deadline = min(deadline, start + route_timeout / 1000)
            connect_deadline = min(request_deadline, start + policy.connect_ms / 1000)
            spend.ledger.begin_wire(spend, self.scope)
            wire_started = True

            scan = (spend.ledger, spend.scan)
            if self._tls is not None and (self._scan != scan or self._proxy_reuse_exhausted() or not self._peer_open()):
                self.close()
            if self._tls is None:
                terminal = self._connect(connect_deadline)
                if terminal is not None:
                    self.close()
                    return terminal
                self._scan = scan
            reply = self._request(payload, request_deadline)
            if self._tls is not None:
                self._reuse_count += 1
                self._reuse_until = time.monotonic() + policy.idle_ms / 1000
            self._scan_health = "REACHED"
            return reply
        except (OSError, http.client.HTTPException) as exc:
            if wire_started:
                self._scan_health = "FAILED"
            self.close()
            raise SourceBlocked("TLS_OR_WIRE_FAILURE", type(exc).__name__) from exc
        except SourceBlocked as exc:
            if wire_started and exc.code != "SCOPE_INACTIVE":
                self._scan_health = "FAILED"
            self.close()
            raise
        except BaseException:
            self.close()
            raise

    def _proxy_reuse_exhausted(self):
        return self.scope.transport_profile.mode == "EXPLICIT_LOCAL_PROXY" and (
            self._reuse_count >= PROXY_KEEPALIVE_REQUEST_LIMIT or time.monotonic() >= self._reuse_until
        )

    def _peer_open(self):
        tls = self._tls
        if tls.fileno() < 0:
            return False
        # SSLSocket does not support MSG_PEEK. With no pipelining, any
        # application bytes before the next request are unsolicited.
        tls.setblocking(False)
        try:
            data = tls.recv(1)
        except ssl.SSLWantReadError:
            return True
        except (ssl.SSLZeroReturnError, ConnectionResetError):
            return False
        require(not data, "UNEXPECTED_HTTP_DATA")
        return False

    def _connect(self, deadline):
        profile = self.scope.transport_profile
        if profile.mode == "DIRECT":
            peer, port = resolve_direct(deadline), PORT
            require(public_ipv4(peer), "NON_PUBLIC_DIRECT_DNS")
        else:
            peer, port = "127.0.0.1", profile.proxy_port
            require(profile.mode == "EXPLICIT_LOCAL_PROXY" and 1024 <= port <= 65535, "LOCAL_PROXY_URI_FORBIDDEN")
        self._conn = socket_to(peer, port, deadline)
        if profile.mode == "EXPLICIT_LOCAL_PROXY":
            terminal = proxy_connect(self._conn, deadline, TIMING_MODEL.idle_ms)
            if terminal is not None:
                return terminal
        self._conn.settimeout(remaining(deadline))
        tls = self._tls = self.context.wrap_socket(self._conn, server_hostname=HOST)
        version = tls.version()
        require(version in {"TLSv1.2", "TLSv1.3"} and tls.selected_alpn_protocol() in {None, "http/1.1"},
                "TLS_PROTOCOL_INVALID")
        cert = tls.getpeercert(binary_form=True)
        require(bool(cert), "TLS_PEER_CERTIFICATE_MISSING")
        self._proof = {
            "profile": PROFILE, "mode": profile.mode, "peer": peer, "peer_port": port,
            "tls_version": version, "verification": "CERT_REQUIRED_AND_HOSTNAME", "sni": HOST,
            "certificate_sha256": hashlib.sha256(cert).hexdigest(), "ca_bundle_sha256": self.scope.ca_bundle_sha256,
            "connect_target": f"{HOST}:{PORT}" if profile.proxy_uri else None,
        }
        return None

    def _request(self, payload, deadline):
        tls, proof = self._tls, self._proof.copy()
        policy = TIMING_MODEL
        limits = WireLimits(connect_ms=policy.connect_ms, idle_ms=policy.idle_ms)
        self.scope.require_active(SystemClock().sample().wall_ms)
        tls.settimeout(min(remaining(deadline), policy.idle_ms / 1000))
        tls.sendall(payload)
        raw = BoundedRead(tls, deadline, limits)
        with http.client.HTTPResponse(ResponseSocket(raw), method="GET") as response:
            response.begin()
            status = response.status
            headers = audit_headers(response.getheaders())
            body = b""
            if status == 200:
                require(headers.get("content-type", "").split(";", 1)[0].strip().lower() == "application/json",
                        "RESPONSE_TYPE_INVALID")
                body, _ = entity(response, limits.max_decoded_bytes, deadline)
                remaining(deadline)
            # Denials are returned without reading a body and never reused.
            explicit_close = any(token.strip().lower() == "close"
                                 for value in response.headers.get_all("Connection", [])
                                 for token in value.split(","))
            reusable = status == 200 and response.version == 11 and not response.will_close and not explicit_close
        if reusable:
            require(raw.read_ahead == 0, "UNEXPECTED_HTTP_DATA")
        else:
            self.close()
        return Reply(status, headers, body, proof)
