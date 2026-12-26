"""In-memory one-time pairing endpoints matching quant CLI and Terminal apiClient."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
from collections import OrderedDict, deque

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import Field, StrictInt, StrictStr

from ..auth import _extract_bearer, authenticate_principal
from ..schemas import StrictModel, envelope

router = APIRouter(tags=["auth"])

MAX_ACTIVE_PAIR_CODES = 16
MAX_BURNED_TOMBSTONES = 128
RATE_LIMIT_MAX_FAILURES = 10
RATE_LIMIT_WINDOW_MS = 60_000


def _digest(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


class PairingCodeStore:
    """Bounded in-memory single-use pairing code store with constant-time lookup & burn."""

    def __init__(
        self,
        *,
        max_active: int = MAX_ACTIVE_PAIR_CODES,
        max_tombstones: int = MAX_BURNED_TOMBSTONES,
        max_failures: int = RATE_LIMIT_MAX_FAILURES,
        failure_window_ms: int = RATE_LIMIT_WINDOW_MS,
    ) -> None:
        self._lock = threading.Lock()
        self._max_active = max_active
        self._max_tombstones = max_tombstones
        self._max_failures = max_failures
        self._failure_window_ms = failure_window_ms
        self._active: dict[str, tuple[str, int]] = {}
        self._burned: OrderedDict[str, int] = OrderedDict()
        self._failures: deque[int] = deque()

    def _record_tombstone(self, code: str, now_ms: int) -> None:
        d = _digest(code)
        self._burned[d] = now_ms
        self._burned.move_to_end(d)
        while len(self._burned) > self._max_tombstones:
            self._burned.popitem(last=False)

    def _prune_expired(self, now_ms: int) -> None:
        expired = [c for c, (_, exp) in self._active.items() if now_ms >= exp]
        for c in expired:
            del self._active[c]
            self._record_tombstone(c, now_ms)

    def create(self, token: str, *, ttl_sec: int, now_ms: int) -> tuple[str | None, int | None]:
        with self._lock:
            self._prune_expired(now_ms)
            if len(self._active) >= self._max_active:
                return None, None
            for _ in range(8):
                code = secrets.token_urlsafe(24)
                if code not in self._active and token not in code and code not in token:
                    expires_at_ms = now_ms + int(ttl_sec) * 1000
                    self._active[code] = (token, expires_at_ms)
                    return code, expires_at_ms
            return None, None

    def exchange(self, code: str, *, now_ms: int) -> tuple[str, str | None]:
        with self._lock:
            cutoff = now_ms - self._failure_window_ms
            while self._failures and self._failures[0] < cutoff:
                self._failures.popleft()
            if len(self._failures) >= self._max_failures:
                return "RATE_LIMITED", None

            matched_key: str | None = None
            matched_token: str | None = None
            matched_exp: int = 0
            # Constant-time scan over every active code (never short-circuit).
            for active_code, (bound_token, exp_ms) in list(self._active.items()):
                if hmac.compare_digest(active_code, code):
                    matched_key = active_code
                    matched_token = bound_token
                    matched_exp = exp_ms

            if matched_key is not None:
                del self._active[matched_key]
                self._record_tombstone(matched_key, now_ms)
                if now_ms >= matched_exp:
                    return "EXPIRED", None
                return "OK", matched_token

            d = _digest(code)
            burned_hit = False
            for seen_digest in self._burned:
                if hmac.compare_digest(seen_digest, d):
                    burned_hit = True
            if burned_hit:
                return "USED_OR_EXPIRED", None

            self._failures.append(now_ms)
            return "INVALID", None


class PairCreateRequest(StrictModel):
    ttl_sec: StrictInt = Field(default=120, ge=1, le=300)


class PairExchangeRequest(StrictModel):
    code: StrictStr = Field(pattern=r"^[A-Za-z0-9_-]{4,256}$")


_NO_STORE_HEADERS = {"Cache-Control": "no-store"}


@router.post("/v1/auth/pair")
def create_pair_code(request: Request, payload: PairCreateRequest):
    authenticate_principal(request)
    state = request.app.state
    now_ms = state.now()
    bearer = _extract_bearer(request) or state.config.api_token
    if not bearer:
        return JSONResponse(
            envelope(["quant_api"], now_ms, status="UNAVAILABLE", reason="PAIRING_REQUIRES_API_TOKEN"),
            status_code=400,
            headers=_NO_STORE_HEADERS,
        )
    code, expires_at_ms = state.pairing_store.create(
        bearer, ttl_sec=payload.ttl_sec, now_ms=now_ms
    )
    if code is None or expires_at_ms is None:
        return JSONResponse(
            envelope(["quant_api"], now_ms, status="UNAVAILABLE", reason="PAIR_CAPACITY_EXCEEDED"),
            status_code=429,
            headers=_NO_STORE_HEADERS,
        )
    return JSONResponse(
        envelope(
            ["quant_api"],
            now_ms,
            code=code,
            expires_at_ms=expires_at_ms,
            ttl_sec=payload.ttl_sec,
        ),
        status_code=201,
        headers=_NO_STORE_HEADERS,
    )


@router.post("/v1/auth/pair/exchange")
def exchange_pair_code(request: Request, payload: PairExchangeRequest):
    state = request.app.state
    now_ms = state.now()
    status, token = state.pairing_store.exchange(payload.code, now_ms=now_ms)
    if status == "OK" and token is not None:
        return JSONResponse(
            envelope(["quant_api"], now_ms, token=token),
            status_code=200,
            headers=_NO_STORE_HEADERS,
        )
    if status == "RATE_LIMITED":
        return JSONResponse(
            envelope(["quant_api"], now_ms, status="UNAVAILABLE", reason="PAIR_RATE_LIMITED"),
            status_code=429,
            headers=_NO_STORE_HEADERS,
        )
    if status in ("EXPIRED", "USED_OR_EXPIRED"):
        return JSONResponse(
            envelope(["quant_api"], now_ms, status="UNAVAILABLE", reason="PAIR_CODE_EXPIRED_OR_USED"),
            status_code=410,
            headers=_NO_STORE_HEADERS,
        )
    return JSONResponse(
        envelope(["quant_api"], now_ms, status="UNAVAILABLE", reason="PAIR_CODE_INVALID"),
        status_code=401,
        headers=_NO_STORE_HEADERS,
    )
