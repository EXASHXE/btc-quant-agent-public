"""Bounded HTTP entity parsing carried forward from the sealed public runtime."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import re
import ssl
import time
import zlib
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from .routes import SourceBlocked, require

WEIGHT_HEADER = re.compile(r"x-mbx-used-weight-(\d{1,4}[smhd])")


def strict_json_loads(raw: bytes | str, *, label: str = "JSON", reject_duplicates: bool = False) -> object:
    """Parse JSON rejecting NaN/Infinity and optionally duplicate object keys."""
    if isinstance(raw, (bytes, bytearray)):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"{label}: invalid UTF-8") from exc
    elif isinstance(raw, str):
        text = raw
    else:
        raise ValueError(f"{label}: expected bytes or str")  # noqa: TRY004 - uniform parse error

    def _reject_constant(token: str) -> object:
        raise ValueError(f"{label}: non-finite JSON constant {token!r}")

    def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"{label}: duplicate JSON key {key!r}")
            result[key] = value
        return result

    kwargs: dict[str, object] = {"parse_constant": _reject_constant}
    if reject_duplicates:
        kwargs["object_pairs_hook"] = _unique_pairs
    try:
        return json.loads(text, **kwargs)  # type: ignore[arg-type]
    except ValueError as exc:
        if str(exc).startswith(f"{label}:"):
            raise
        raise ValueError(f"{label}: malformed JSON") from exc


def canonical_json_bytes(obj: object) -> bytes:
    """Serialize obj to deterministic canonical UTF-8 JSON bytes (no NaN/Inf)."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def canonical_sha256(obj: object) -> str:
    """Return hex SHA-256 digest of canonical_json_bytes(obj)."""
    return hashlib.sha256(canonical_json_bytes(obj)).hexdigest()


def json_body(raw: bytes) -> object:
    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for name, value in pairs:
            require(name not in result, "DUPLICATE_JSON_KEY", name)
            result[name] = value
        return result

    def invalid(_: str) -> object:
        raise SourceBlocked("NONFINITE_JSON")

    def finite(value: str) -> Decimal:
        try:
            number = Decimal(value)
        except InvalidOperation as exc:
            raise SourceBlocked("INVALID_JSON_NUMBER") from exc
        require(len(value) <= 64 and abs(number.adjusted()) <= 60, "JSON_NUMBER_RANGE")
        return number

    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid, parse_float=finite)
    except (ValueError, RecursionError) as exc:
        if isinstance(exc, SourceBlocked):
            raise
        raise SourceBlocked("MALFORMED_JSON") from exc


@dataclass(frozen=True)
class WireLimits:
    connect_ms: int = 600
    idle_ms: int = 400
    max_transfer_bytes: int = 4_200_000
    max_decoded_bytes: int = 4_000_000

    def __post_init__(self) -> None:
        if any(type(v) is not int or v <= 0 for v in vars(self).values()):
            raise ValueError("positive finite wire limits required")


def remaining(deadline: float) -> float:
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("public request deadline")
    return seconds


class BoundedRead(io.RawIOBase):
    """Enforce raw wire cap and absolute/idle deadlines even beneath buffered HTTP parsing."""

    def __init__(self, sock: ssl.SSLSocket, deadline: float, policy: WireLimits) -> None:
        super().__init__()
        self.sock = sock
        self.deadline = deadline
        self.policy = policy
        self.seen = 0
        self.read_ahead = 0

    def tell(self) -> int:
        return self.seen

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:  # type: ignore[override]
        self.sock.settimeout(min(remaining(self.deadline), self.policy.idle_ms / 1000))
        room = self.policy.max_transfer_bytes - self.seen
        max_bytes = min(len(b), max(1, room))
        size = self.sock.recv_into(b, max_bytes)
        self.seen += size
        require(self.seen <= self.policy.max_transfer_bytes, "ENCODED_TRANSFER_TOO_LARGE")
        return size


class ResponseReader(io.BufferedReader):
    def close(self) -> None:
        if not self.closed:
            # HTTPResponse closes its file at the entity boundary. Account for
            # any bytes the buffer fetched beyond it before they are discarded.
            self.raw.read_ahead = self.raw.seen - self.tell()
        super().close()


@dataclass
class ResponseSocket:
    raw: BoundedRead

    def makefile(self, _mode: str) -> io.BufferedReader:
        return ResponseReader(self.raw)


def entity(response: http.client.HTTPResponse, limit: int, deadline: float) -> tuple[bytes, bytes | None]:
    encoding = response.getheader("Content-Encoding", "identity").lower()
    require(encoding in {"identity", "gzip"}, "UNSUPPORTED_CONTENT_ENCODING")
    require(not (response.chunked and response.getheader("Content-Length") is not None), "AMBIGUOUS_HTTP_LENGTH")
    transfer = response.getheaders()
    require(all(len(response.headers.get_all(name, [])) <= 1 for name in ("Content-Length", "Transfer-Encoding",
                                                                          "Content-Encoding", "Content-Type")),
            "AMBIGUOUS_HTTP_HEADERS")
    require(not any(key.lower() == "transfer-encoding" and value.lower() != "chunked" for key, value in transfer),
            "UNSUPPORTED_TRANSFER_ENCODING")
    size_header = response.getheader("Content-Length")
    if size_header is not None:
        require(re.fullmatch(r"[0-9]{1,12}", size_header) is not None, "INVALID_CONTENT_LENGTH")
    original_length = response.length
    encoded = bytearray()
    decoded = bytearray()
    inflater = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None
    while True:
        remaining(deadline)
        chunk = response.read1(8192)
        if not chunk:
            break
        try:
            if inflater is None:
                decoded.extend(chunk)
            else:
                encoded.extend(chunk)
                decoded.extend(inflater.decompress(chunk, limit - len(decoded) + 1))
                require(not inflater.unconsumed_tail, "DECODED_PAYLOAD_TOO_LARGE")
                require(not inflater.unused_data, "INVALID_GZIP_TRAILING_DATA")
        except zlib.error as exc:
            raise SourceBlocked("INVALID_GZIP") from exc
        require(len(decoded) <= limit, "DECODED_PAYLOAD_TOO_LARGE")
    if original_length is not None:
        require(response.length == 0, "TRUNCATED_HTTP_BODY")
    if inflater is not None:
        require(inflater.eof, "TRUNCATED_GZIP")
    return bytes(decoded), bytes(encoded) if inflater is not None else None


def audit_headers(headers: list[tuple[str, str]]) -> dict[str, str]:
    selected: dict[str, str] = {}
    for key, value in headers:
        name = key.lower()
        if name in {"retry-after", "date", "content-type", "content-encoding", "location"}:
            if name == "retry-after" and name in selected:
                # Ambiguous cooldown input gets the conservative parser fallback.
                value = "INVALID_DUPLICATE"
            selected[name] = value
        elif WEIGHT_HEADER.fullmatch(name) and re.fullmatch(r"[0-9]{1,10}", value):
            selected[name] = str(max(int(value), int(selected.get(name, "0"))))
    return selected
