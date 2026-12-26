"""Bearer-authenticated, redirect-free API calls and single-owner pairing."""

import json
import os
import re
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .layout import OpsError

LOOPBACK = "http://127.0.0.1:8765"


def base_url(value: str) -> str:
    url = urlsplit(value)
    host = url.hostname or ""
    local = host in ("127.0.0.1", "localhost", "::1")
    tailnet = url.scheme == "https" and re.fullmatch(r"[a-z0-9.-]+\.ts\.net", host)
    authority = "[::1]" if host == "::1" else host
    if url.port is not None:
        authority += f":{url.port}"
    if (
        url.netloc.lower() != authority
        or not (local or tailnet)
        or url.scheme not in ("http", "https")
        or url.username is not None
        or url.path not in ("", "/")
        or url.query
        or url.fragment
        or url.port == 0
        or not re.fullmatch(r"[a-zA-Z0-9.\[\]:/-]+", value)
    ):
        raise OpsError("UNSAFE_API_URL")
    return value.rstrip("/")


def bearer(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name):
        raise OpsError("INVALID_TOKEN_ENV")
    token = os.getenv(name, "")
    if token and (not token.isascii() or not token.isprintable() or " " in token):
        raise OpsError("INVALID_TOKEN")
    return token


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise OpsError("REDIRECT_FORBIDDEN")


def request(url: str, token: str = "", payload: dict | None = None) -> tuple[int, dict]:
    headers = {"Accept": "application/json", "Cache-Control": "no-store"}
    if token:
        headers["Authorization"] = "Bearer " + token
    body = None
    if payload is not None:
        body = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(Request(url, body, headers), timeout=3) as response:
            raw = response.read(1048577)
            if len(raw) > 1048576:
                raise OpsError("API_RESPONSE_TOO_LARGE")
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise OpsError("INVALID_API_RESPONSE")
            return response.status, data
    except HTTPError as exc:
        exc.close()
        return exc.code, {}


def pair(url: str, name: str, ttl: int, offline: bool) -> dict:
    if not 1 <= ttl <= 300:
        raise OpsError("TTL_OUT_OF_RANGE")
    token = bearer(name)
    params = {"base_url": url}
    result = {}
    if not offline:
        if not token:
            raise OpsError("API_TOKEN_REQUIRED")
        status, body = request(url + "/v1/auth/pair", token, {"ttl_sec": ttl})
        if status in (200, 201):
            code = body.get("code")
            if (
                not isinstance(code, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{4,256}", code)
                or token in code
            ):
                raise OpsError("INVALID_PAIR_CODE")
            params["code"] = code
            result.update(mode="online", ttl_sec=ttl)
        elif status != 404:
            raise OpsError("PAIR_REQUEST_FAILED")
    if "code" not in params:
        # The receiving client prompts for the token over a separate trusted channel.
        params.update(mode="single-owner", token_env=name)
        result.update(
            mode="offline",
            fallback=not offline,
            requires_manual_token=True,
            warning="Single-owner only. Transfer the long-lived bearer separately "
            "over a trusted channel. No one-time code or expiry protection.",
        )
    result["uri"] = "quant-pair://v1?" + urlencode(params)
    return result
