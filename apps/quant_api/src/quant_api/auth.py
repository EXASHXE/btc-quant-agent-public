"""Lean single-owner personal authentication (optional Bearer token or frictionless loopback)."""

import hmac
import re
import sqlite3

from fastapi import Request
from fastapi.responses import JSONResponse

from .schemas import envelope

OWNER_SCOPES: frozenset[str] = frozenset(
    ("public_read", "private_read", "ai_advisory", "sim_command")
)
_BEARER_RE = re.compile(r"^Bearer\s+(\S+)$", re.IGNORECASE)
PROXY_FORWARDING_HEADERS: frozenset[str] = frozenset(
    {
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-proto",
        "forwarded",
        "tailscale-user-login",
        "tailscale-user-name",
        "tailscale-user-profile-pic",
        "x-real-ip",
    }
)


def _has_proxy_headers(request: Request) -> bool:
    return any(name.lower() in PROXY_FORWARDING_HEADERS for name in request.headers)


class AuthError(Exception):
    def __init__(self, status, reason, freshness="UNAVAILABLE"):
        self.status, self.reason, self.freshness = status, reason, freshness

    def response(self):
        return JSONResponse(
            envelope(["terminal_app"], status=self.freshness, reason=self.reason),
            status_code=self.status,
            headers={"WWW-Authenticate": "Bearer"} if self.status == 401 else {},
        )


def _extract_bearer(request: Request) -> str | None:
    headers = request.headers.getlist("authorization")
    if not headers:
        return None
    if len(headers) != 1:
        raise AuthError(401, "BEARER_REQUIRED")
    match = _BEARER_RE.fullmatch(headers[0].strip())
    if not match or not match.group(1):
        raise AuthError(401, "BEARER_REQUIRED")
    return match.group(1)


def authenticate_principal(request: Request, scope=None) -> tuple[frozenset[str], str]:
    """Authenticate personal owner request.

    - Rejects query-string tokens to prevent accidental URL/log leakage.
    - When ``Config.require_auth`` is ``True`` or ``Config.api_token`` is set, ALWAYS requires
      a valid Bearer token (constant-time check against ``api_token`` or active persistent
      token in ``terminal_app.sqlite``) and never allows anonymous loopback bypass.
    - Even when ``Config.api_token`` is ``None`` and ``bind == '127.0.0.1'``, rejects
      (``401 BEARER_REQUIRED``) any request carrying reverse-proxy/Tailscale forwarding
      headers so a misconfigured Tailscale Serve / Caddy proxy can never silently inherit
      ``LOCAL_LOOPBACK`` owner scope.
    - When unproxied on ``127.0.0.1`` with ``api_token is None`` and ``require_auth=False``,
      allows frictionless local loopback requests without an Authorization header
      (``LOCAL_LOOPBACK``); if a Bearer header IS supplied, it is still verified against
      ``terminal_app.sqlite`` so revoked/invalid tokens fail cleanly.
    - Live execution is gated strictly by ``TRADE_MODE`` (never by fake scope matrices).
    """
    if any(
        re.sub(r"[-_]", "", k.casefold())
        in {"token", "accesstoken", "authtoken", "authorization", "bearer", "apikey"}
        for k in request.query_params
    ):
        raise AuthError(401, "QUERY_TOKEN_FORBIDDEN")

    config = request.app.state.config
    token = _extract_bearer(request)

    if token is None:
        if (
            not config.require_auth
            and config.api_token is None
            and config.bind == "127.0.0.1"
            and not _has_proxy_headers(request)
        ):
            return OWNER_SCOPES, "local-loopback"
        raise AuthError(401, "BEARER_REQUIRED")

    if config.api_token is not None and hmac.compare_digest(token, config.api_token):
        return OWNER_SCOPES, "owner"

    try:
        state, scopes, device_id = request.app.state.store.lookup_principal(
            token, request.app.state.now()
        )
    except (ValueError, OSError, sqlite3.Error):
        raise AuthError(401, "AUTH_UNAVAILABLE") from None

    if state != "AVAILABLE" or not device_id:
        raise AuthError(401, "TOKEN_INVALID", state)
    # Single-owner model: any valid personal token grants full owner access.
    effective_scopes = OWNER_SCOPES if not scopes else (scopes | OWNER_SCOPES)
    return effective_scopes, device_id


def authenticate(request: Request, scope=None):
    scopes, _ = authenticate_principal(request, scope)
    return scopes
