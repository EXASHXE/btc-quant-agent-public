#!/usr/bin/env python3
"""Pure-stdlib VPS deploy preflight checker automating tailscale-serve.md §4.

Zero third-party imports, zero host mutations. Verifies:
  1. GET /v1/health contract (HTTP 200, liveness=OK, auth_mode=BEARER_TOKEN, expected trade_mode).
  2. Negative auth controls (all MUST return HTTP 401):
       - Unauthenticated GET /v1/ops
       - Unauthenticated GET /v1/events (status-only probe; never blocks on SSE body)
       - Query-string token attempt GET /v1/ops?token=leaked
       - Forged Tailscale/proxy headers (Tailscale-User-Login + X-Forwarded-For) on loopback/base
  3. Positive auth control: GET /v1/ops with Authorization: Bearer <token> returns HTTP 200 JSON.
  4. Tailscale Serve Funnel=OFF check (via --tailscale-status-file offline or `tailscale serve status`).
  5. Optional ntfy health check (--ntfy-health-url).

Distinct exit codes:
  0: ALL_CHECKS_PASSED
  2: CONFIG_ERROR
  3: HEALTH_CHECK_FAILED
  4: AUTH_NEGATIVE_CHECK_FAILED
  5: AUTH_POSITIVE_CHECK_FAILED
  6: TAILSCALE_FUNNEL_OR_SERVE_FAILED
  7: NTFY_HEALTH_CHECK_FAILED
"""

from __future__ import annotations

import argparse
import json
import os
import re
import ssl
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

EXIT_OK = 0
EXIT_CONFIG_ERROR = 2
EXIT_HEALTH_FAILED = 3
EXIT_AUTH_NEGATIVE_FAILED = 4
EXIT_AUTH_POSITIVE_FAILED = 5
EXIT_TAILSCALE_FAILED = 6
EXIT_NTFY_FAILED = 7

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

HttpFetcher = Callable[[str, Mapping[str, str], float, bool], tuple[int, bytes]]

_FUNNEL_ON_RE = re.compile(
    r"\bfunnel\s*(?:on|enabled)\b|\(funnel\s+on\)|\bfunnel\s*[:=]\s*(?:on|true|yes|enabled)\b",
    re.IGNORECASE,
)
_FUNNEL_MENTION_RE = re.compile(r"\bfunnel\b", re.IGNORECASE)
_FUNNEL_SAFE_RE = re.compile(
    r"\bfunnel\s*(?:is\s*)?(?:off|disabled|false|no|not\s+(?:enabled|on))\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class CheckOutcome:
    name: str
    ok: bool
    exit_code: int
    detail: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ok": self.ok,
            "detail": self.detail,
        }


def validate_url(raw_url: str, *, allow_loopback_http: bool = True) -> str:
    parsed = urlsplit(raw_url.strip())
    host = (parsed.hostname or "").lower()
    is_loopback_http = allow_loopback_http and parsed.scheme == "http" and host in LOOPBACK_HOSTS
    if (
        (parsed.scheme != "https" and not is_loopback_http)
        or not host
        or parsed.username
        or parsed.password
        or parsed.fragment
    ):
        raise ValueError(f"URL_MUST_BE_HTTPS_OR_LOOPBACK_HTTP: {raw_url!r}")
    return raw_url.strip().rstrip("/")


MAX_PREFLIGHT_BODY_BYTES = 1_048_576  # 1 MiB


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError(f"REDIRECTS_FORBIDDEN:HTTP_{code}")


def _build_preflight_opener() -> urllib.request.OpenerDirector:
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.check_hostname = True
    director = urllib.request.OpenerDirector()
    director.add_handler(urllib.request.ProxyHandler({}))
    director.add_handler(urllib.request.HTTPHandler())
    director.add_handler(urllib.request.HTTPSHandler(context=ctx))
    director.add_handler(_NoRedirectHandler())
    director.add_handler(urllib.request.HTTPErrorProcessor())
    director.add_handler(urllib.request.HTTPDefaultErrorHandler())
    return director


def _default_http_fetch(
    url: str,
    headers: Mapping[str, str],
    timeout_sec: float,
    read_body: bool = True,
) -> tuple[int, bytes]:
    req = urllib.request.Request(url, method="GET", headers=dict(headers))
    opener = _build_preflight_opener()
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            status = int(resp.status)
            if 300 <= status < 400:
                raise RuntimeError(f"REDIRECTS_FORBIDDEN:HTTP_{status}")
            if not read_body:
                return status, b""
            body = resp.read(MAX_PREFLIGHT_BODY_BYTES + 1)
            if len(body) > MAX_PREFLIGHT_BODY_BYTES:
                raise RuntimeError("RESPONSE_BODY_TOO_LARGE")
            return status, body
    except urllib.error.HTTPError as exc:
        try:
            status = int(exc.code)
            if 300 <= status < 400:
                raise RuntimeError(f"REDIRECTS_FORBIDDEN:HTTP_{status}") from exc
            if not read_body:
                return status, b""
            body = exc.read(MAX_PREFLIGHT_BODY_BYTES + 1)
            if len(body) > MAX_PREFLIGHT_BODY_BYTES:
                raise RuntimeError("RESPONSE_BODY_TOO_LARGE") from exc
            return status, body
        finally:
            exc.close()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"NETWORK_ERROR:{exc}") from exc


def _parse_json_object(raw: bytes) -> dict[str, Any]:
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise TypeError("EXPECTED_JSON_OBJECT")
    return data


def check_tailscale_serve_status_text(
    status_text: str,
    *,
    expect_upstream: str | None = None,
) -> CheckOutcome:
    """Fail closed if Tailscale Funnel appears enabled or status text is empty."""
    cleaned = status_text.strip()
    if not cleaned:
        return CheckOutcome(
            "tailscale_serve_funnel_off",
            False,
            EXIT_TAILSCALE_FAILED,
            {"reason": "EMPTY_TAILSCALE_STATUS"},
        )

    funnel_lines: list[str] = []
    for line in cleaned.splitlines():
        if _FUNNEL_ON_RE.search(line) or (
            _FUNNEL_MENTION_RE.search(line) and not _FUNNEL_SAFE_RE.search(line)
        ):
            funnel_lines.append(line.strip())

    if funnel_lines:
        return CheckOutcome(
            "tailscale_serve_funnel_off",
            False,
            EXIT_TAILSCALE_FAILED,
            {"reason": "TAILSCALE_FUNNEL_ENABLED_OR_AMBIGUOUS", "matching_lines": funnel_lines},
        )

    if expect_upstream and expect_upstream not in cleaned:
        return CheckOutcome(
            "tailscale_serve_funnel_off",
            False,
            EXIT_TAILSCALE_FAILED,
            {"reason": "EXPECTED_UPSTREAM_NOT_FOUND", "expect_upstream": expect_upstream},
        )

    return CheckOutcome(
        "tailscale_serve_funnel_off",
        True,
        EXIT_OK,
        {"funnel": "OFF", "expect_upstream": expect_upstream},
    )


def run_preflight(
    base_url: str,
    token: str | None,
    *,
    loopback_url: str | None = None,
    expected_trade_mode: str = "SIMULATION",
    tailscale_status_file: Path | None = None,
    skip_tailscale: bool = False,
    expect_upstream: str | None = "127.0.0.1:8765",
    ntfy_health_url: str | None = None,
    timeout_sec: float = 10.0,
    fetcher: HttpFetcher = _default_http_fetch,
) -> dict[str, Any]:
    checks: list[CheckOutcome] = []

    try:
        clean_base = validate_url(base_url)
        clean_loopback = validate_url(loopback_url) if loopback_url else clean_base
        clean_ntfy = validate_url(ntfy_health_url) if ntfy_health_url else None
    except ValueError as exc:
        return {
            "schema_version": "VPS_DEPLOY_PREFLIGHT_V1",
            "ok": False,
            "exit_code": EXIT_CONFIG_ERROR,
            "reason": str(exc),
            "checks": [],
        }

    if not isinstance(token, str) or not token.strip() or any(c.isspace() for c in token):
        return {
            "schema_version": "VPS_DEPLOY_PREFLIGHT_V1",
            "ok": False,
            "exit_code": EXIT_CONFIG_ERROR,
            "reason": "MISSING_OR_INVALID_API_TOKEN",
            "checks": [],
        }
    if timeout_sec <= 0:
        return {
            "schema_version": "VPS_DEPLOY_PREFLIGHT_V1",
            "ok": False,
            "exit_code": EXIT_CONFIG_ERROR,
            "reason": "INVALID_TIMEOUT",
            "checks": [],
        }

    # 1. /v1/health contract
    try:
        h_status, h_body = fetcher(
            f"{clean_base}/v1/health",
            {"Accept": "application/json", "Cache-Control": "no-store"},
            timeout_sec,
            True,
        )
        h_json = _parse_json_object(h_body) if h_status == 200 else {}
        health_ok = (
            h_status == 200
            and h_json.get("liveness") == "OK"
            and h_json.get("auth_mode") == "BEARER_TOKEN"
            and (expected_trade_mode == "" or h_json.get("trade_mode") == expected_trade_mode)
        )
        checks.append(
            CheckOutcome(
                "health_contract",
                health_ok,
                EXIT_OK if health_ok else EXIT_HEALTH_FAILED,
                {
                    "http_status": h_status,
                    "liveness": h_json.get("liveness"),
                    "auth_mode": h_json.get("auth_mode"),
                    "trade_mode": h_json.get("trade_mode"),
                    "expected_trade_mode": expected_trade_mode,
                },
            )
        )
    except (RuntimeError, TypeError, ValueError, UnicodeDecodeError) as exc:
        checks.append(
            CheckOutcome(
                "health_contract",
                False,
                EXIT_HEALTH_FAILED,
                {"error": str(exc)},
            )
        )

    # 2. Negative auth controls (MUST all return 401)
    neg_probes = (
        ("unauth_ops", f"{clean_base}/v1/ops", {"Accept": "application/json"}, True),
        ("unauth_events_sse", f"{clean_base}/v1/events", {"Accept": "text/event-stream"}, False),
        ("query_token_forbidden", f"{clean_base}/v1/ops?token=leaked", {"Accept": "application/json"}, True),
        (
            "forged_proxy_headers",
            f"{clean_loopback}/v1/ops",
            {
                "Accept": "application/json",
                "Tailscale-User-Login": "owner@example.com",
                "X-Forwarded-For": "100.64.0.10",
            },
            True,
        ),
    )
    for probe_name, probe_url, probe_headers, read_body in neg_probes:
        try:
            status, body = fetcher(probe_url, probe_headers, timeout_sec, read_body)
            ok = status == 401
            detail: dict[str, Any] = {"url": probe_url, "http_status": status, "expected_status": 401}
            if read_body and body:
                try:
                    detail["reason"] = _parse_json_object(body).get("reason")
                except (TypeError, ValueError, UnicodeDecodeError):
                    pass
            checks.append(
                CheckOutcome(
                    probe_name,
                    ok,
                    EXIT_OK if ok else EXIT_AUTH_NEGATIVE_FAILED,
                    detail,
                )
            )
        except RuntimeError as exc:
            checks.append(
                CheckOutcome(
                    probe_name,
                    False,
                    EXIT_AUTH_NEGATIVE_FAILED,
                    {"url": probe_url, "error": str(exc)},
                )
            )

    # 3. Positive auth control: Bearer /v1/ops -> 200 JSON object
    try:
        p_status, p_body = fetcher(
            f"{clean_base}/v1/ops",
            {
                "Accept": "application/json",
                "Authorization": f"Bearer {token}",
                "Cache-Control": "no-store",
            },
            timeout_sec,
            True,
        )
        p_json = _parse_json_object(p_body) if p_status == 200 else {}
        pos_ok = p_status == 200 and isinstance(p_json, dict) and bool(p_json)
        checks.append(
            CheckOutcome(
                "auth_positive_ops",
                pos_ok,
                EXIT_OK if pos_ok else EXIT_AUTH_POSITIVE_FAILED,
                {"http_status": p_status, "expected_status": 200, "has_body": bool(p_json)},
            )
        )
    except (RuntimeError, TypeError, ValueError, UnicodeDecodeError) as exc:
        checks.append(
            CheckOutcome(
                "auth_positive_ops",
                False,
                EXIT_AUTH_POSITIVE_FAILED,
                {"error": str(exc)},
            )
        )

    # 4. Tailscale Serve Funnel=OFF check
    if not skip_tailscale:
        try:
            if tailscale_status_file is not None:
                status_text = tailscale_status_file.read_text(encoding="utf-8")
            else:
                proc = subprocess.run(
                    ["tailscale", "serve", "status"],
                    capture_output=True,
                    text=True,
                    timeout=timeout_sec,
                    check=False,
                )
                if proc.returncode != 0:
                    raise RuntimeError(f"TAILSCALE_CMD_RC_{proc.returncode}: {proc.stderr.strip()}")
                status_text = proc.stdout
            checks.append(
                check_tailscale_serve_status_text(status_text, expect_upstream=expect_upstream)
            )
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            checks.append(
                CheckOutcome(
                    "tailscale_serve_funnel_off",
                    False,
                    EXIT_TAILSCALE_FAILED,
                    {"error": str(exc)},
                )
            )

    # 5. Optional ntfy health check
    if clean_ntfy is not None:
        try:
            n_status, n_body = fetcher(
                clean_ntfy,
                {"Accept": "application/json", "Cache-Control": "no-store"},
                timeout_sec,
                True,
            )
            ntfy_ok = n_status == 200
            detail = {"url": clean_ntfy, "http_status": n_status}
            if n_status == 200 and n_body:
                try:
                    n_json = _parse_json_object(n_body)
                    if "healthy" in n_json:
                        ntfy_ok = n_json["healthy"] is True
                        detail["healthy"] = n_json["healthy"]
                except (TypeError, ValueError, UnicodeDecodeError):
                    pass
            checks.append(
                CheckOutcome(
                    "ntfy_health",
                    ntfy_ok,
                    EXIT_OK if ntfy_ok else EXIT_NTFY_FAILED,
                    detail,
                )
            )
        except RuntimeError as exc:
            checks.append(
                CheckOutcome(
                    "ntfy_health",
                    False,
                    EXIT_NTFY_FAILED,
                    {"url": clean_ntfy, "error": str(exc)},
                )
            )

    first_failure = next((c for c in checks if not c.ok), None)
    overall_ok = first_failure is None
    return {
        "schema_version": "VPS_DEPLOY_PREFLIGHT_V1",
        "ok": overall_ok,
        "exit_code": EXIT_OK if overall_ok else first_failure.exit_code,
        "reason": "ALL_CHECKS_PASSED" if overall_ok else first_failure.name.upper(),
        "checks": [c.to_dict() for c in checks],
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python infrastructure/infra20/preflight_vps_deploy.py",
        description="Verify Tailscale Serve auth, proxy headers, Funnel=OFF, and optional ntfy health.",
    )
    parser.add_argument("--base-url", required=True, help="HTTPS Tailscale Serve URL or loopback HTTP URL.")
    parser.add_argument(
        "--loopback-url",
        default=None,
        help="Optional direct loopback URL (e.g. http://127.0.0.1:8765) for forged proxy header test.",
    )
    parser.add_argument(
        "--api-token-env",
        default="QUANT_API_TOKEN",
        help="Environment variable containing Bearer token (default: QUANT_API_TOKEN).",
    )
    parser.add_argument(
        "--expected-trade-mode",
        default="SIMULATION",
        help="Expected trade_mode in /v1/health (default: SIMULATION; empty string skips check).",
    )
    parser.add_argument(
        "--tailscale-status-file",
        type=Path,
        default=None,
        help="Offline file containing `tailscale serve status` output.",
    )
    parser.add_argument(
        "--skip-tailscale",
        action="store_true",
        help="Skip tailscale serve status check.",
    )
    parser.add_argument(
        "--expect-upstream",
        default="127.0.0.1:8765",
        help="Expected loopback upstream string inside `tailscale serve status` output.",
    )
    parser.add_argument(
        "--ntfy-health-url",
        default=None,
        help="Optional ntfy health endpoint URL (e.g. https://ntfy.example.ts.net/v1/health).",
    )
    parser.add_argument("--timeout-sec", type=float, default=10.0)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    token = os.environ.get(args.api_token_env)
    result = run_preflight(
        args.base_url,
        token,
        loopback_url=args.loopback_url,
        expected_trade_mode=args.expected_trade_mode,
        tailscale_status_file=args.tailscale_status_file,
        skip_tailscale=args.skip_tailscale,
        expect_upstream=args.expect_upstream or None,
        ntfy_health_url=args.ntfy_health_url,
        timeout_sec=args.timeout_sec,
    )
    sys.stdout.write(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return int(result["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
