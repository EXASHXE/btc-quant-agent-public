"""Header-only bearer authentication with per-request scope checks."""

import re
import sqlite3

from fastapi import Request
from fastapi.responses import JSONResponse

from .schemas import envelope


class AuthError(Exception):
    def __init__(self, status, reason, freshness="UNAVAILABLE"):
        self.status, self.reason, self.freshness = status, reason, freshness

    def response(self):
        return JSONResponse(
            envelope(["terminal_app"], status=self.freshness, reason=self.reason),
            status_code=self.status,
            headers={"WWW-Authenticate": "Bearer"} if self.status == 401 else {},
        )


def authenticate_principal(request: Request, scope=None) -> tuple[frozenset[str], str]:
    if any(
        re.sub(r"[-_]", "", k.casefold())
        in {"token", "accesstoken", "authtoken", "authorization", "bearer", "apikey"}
        for k in request.query_params
    ):
        raise AuthError(401, "QUERY_TOKEN_FORBIDDEN")
    headers = request.headers.getlist("authorization")
    if len(headers) != 1 or not re.fullmatch(
        r"Bearer [A-Za-z0-9_-]{43}", headers[0], re.IGNORECASE
    ):
        raise AuthError(401, "BEARER_REQUIRED")
    try:
        state, scopes, device_id = request.app.state.store.lookup_principal(
            headers[0].split()[1], request.app.state.now()
        )
    except (ValueError, OSError, sqlite3.Error):
        raise AuthError(401, "AUTH_UNAVAILABLE") from None
    if state != "AVAILABLE" or not device_id:
        raise AuthError(401, "TOKEN_INVALID", state)
    if scope == "live_command_disabled" or (scope is not None and scope not in scopes):
        raise AuthError(403, "SCOPE_REQUIRED")
    return scopes, device_id


def authenticate(request: Request, scope=None):
    scopes, _ = authenticate_principal(request, scope)
    return scopes
