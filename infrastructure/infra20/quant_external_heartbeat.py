#!/usr/bin/env python3
"""Pure-stdlib external dead-man / heartbeat checker for QUANT PILOT-1 + Observer API.

Polls `GET /v1/health` and `GET /v1/ops` with `Authorization: Bearer <token>` read from
an environment variable (default `QUANT_API_TOKEN`) and returns explicit non-zero exit codes
on authentication failure, HTTP/network errors, unhealthy liveness, stale burn-in telemetry,
excessive cursor lag, or consecutive burn-in errors.

Exit codes:
  0: HEALTHY
  2: CONFIG_ERROR (invalid URL or missing/empty Bearer token)
  3: HTTP_OR_NETWORK_ERROR (non-200 status, 401/403, timeout, connection failure, invalid JSON)
  4: UNHEALTHY_LIVENESS (liveness != OK or health freshness_status != AVAILABLE)
  5: STALE_OR_MISSING_BURNIN (pilot_burnin missing or updated_ms older than max_stale_sec)
  6: CURSOR_LAG_EXCEEDED (cursor_lag_slots missing or > max_lag_slots)
  7: BURNIN_ERRORS_OR_DEGRADED (consecutive_errors > 0 or degraded_reason present)
"""

from __future__ import annotations

import argparse
import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

EXIT_OK = 0
EXIT_CONFIG_ERROR = 2
EXIT_HTTP_ERROR = 3
EXIT_UNHEALTHY_LIVENESS = 4
EXIT_STALE_BURNIN = 5
EXIT_LAG_EXCEEDED = 6
EXIT_CONSECUTIVE_ERRORS = 7

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


@dataclass(frozen=True, slots=True)
class HeartbeatResult:
    ok: bool
    exit_code: int
    reason: str
    details: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "exit_code": self.exit_code,
            "reason": self.reason,
            "details": self.details,
        }


def validate_base_url(base_url: str) -> str:
    parsed = urlsplit(base_url.strip())
    host = (parsed.hostname or "").lower()
    is_loopback_http = parsed.scheme == "http" and host in LOOPBACK_HOSTS
    if (
        (parsed.scheme != "https" and not is_loopback_http)
        or not host
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("BASE_URL_MUST_BE_HTTPS_OR_LOOPBACK_HTTP")
    return base_url.strip().rstrip("/")


def _http_get_json(url: str, token: str, timeout_sec: float) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(
        url,
        method="GET",
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
            "Cache-Control": "no-store",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            status = int(resp.status)
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), {"error": f"HTTP_{exc.code}"}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"NETWORK_ERROR:{exc}") from exc

    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("INVALID_JSON_RESPONSE") from exc
    if not isinstance(body, dict):
        raise TypeError("INVALID_JSON_OBJECT")
    return status, body


def check_heartbeat(
    base_url: str,
    token: str | None,
    *,
    max_stale_sec: int = 900,
    max_lag_slots: int = 12,
    timeout_sec: float = 10.0,
    now_ms: int | None = None,
) -> HeartbeatResult:
    """Poll /v1/health and /v1/ops and evaluate all dead-man health gates."""
    try:
        clean_base = validate_base_url(base_url)
    except ValueError as exc:
        return HeartbeatResult(False, EXIT_CONFIG_ERROR, str(exc), {})

    if not isinstance(token, str) or not token.strip() or any(c.isspace() for c in token):
        return HeartbeatResult(False, EXIT_CONFIG_ERROR, "MISSING_OR_INVALID_API_TOKEN", {})

    if max_stale_sec <= 0 or max_lag_slots < 0 or timeout_sec <= 0:
        return HeartbeatResult(False, EXIT_CONFIG_ERROR, "INVALID_THRESHOLDS", {})

    current_ms = (time.time_ns() // 1_000_000) if now_ms is None else int(now_ms)

    try:
        health_status, health = _http_get_json(f"{clean_base}/v1/health", token, timeout_sec)
    except (RuntimeError, TypeError) as exc:
        return HeartbeatResult(False, EXIT_HTTP_ERROR, str(exc), {"endpoint": "/v1/health"})
    if health_status != 200:
        return HeartbeatResult(
            False,
            EXIT_HTTP_ERROR,
            f"HEALTH_HTTP_{health_status}",
            {"endpoint": "/v1/health", "http_status": health_status},
        )

    if health.get("liveness") != "OK" or health.get("freshness_status") != "AVAILABLE":
        return HeartbeatResult(
            False,
            EXIT_UNHEALTHY_LIVENESS,
            "UNHEALTHY_LIVENESS",
            {
                "liveness": health.get("liveness"),
                "freshness_status": health.get("freshness_status"),
                "trade_mode": health.get("trade_mode"),
            },
        )

    try:
        ops_status, ops = _http_get_json(f"{clean_base}/v1/ops", token, timeout_sec)
    except (RuntimeError, TypeError) as exc:
        return HeartbeatResult(False, EXIT_HTTP_ERROR, str(exc), {"endpoint": "/v1/ops"})
    if ops_status != 200:
        return HeartbeatResult(
            False,
            EXIT_HTTP_ERROR,
            f"OPS_HTTP_{ops_status}",
            {"endpoint": "/v1/ops", "http_status": ops_status},
        )

    burnin = ops.get("pilot_burnin")
    if not isinstance(burnin, dict):
        return HeartbeatResult(
            False,
            EXIT_STALE_BURNIN,
            "PILOT_BURNIN_MISSING",
            {"trade_mode": health.get("trade_mode"), "auth_mode": health.get("auth_mode")},
        )

    updated_ms = burnin.get("updated_ms")
    if type(updated_ms) is not int:
        return HeartbeatResult(
            False,
            EXIT_STALE_BURNIN,
            "PILOT_BURNIN_UPDATED_MS_INVALID",
            {"pilot_burnin": burnin},
        )
    age_ms = current_ms - updated_ms
    if age_ms > max_stale_sec * 1000 or age_ms < -60_000:
        return HeartbeatResult(
            False,
            EXIT_STALE_BURNIN,
            "PILOT_BURNIN_STALE",
            {
                "updated_ms": updated_ms,
                "now_ms": current_ms,
                "age_ms": age_ms,
                "max_stale_ms": max_stale_sec * 1000,
            },
        )

    lag_slots = burnin.get("cursor_lag_slots")
    if type(lag_slots) is not int or lag_slots < 0 or lag_slots > max_lag_slots:
        return HeartbeatResult(
            False,
            EXIT_LAG_EXCEEDED,
            "CURSOR_LAG_EXCEEDED",
            {"cursor_lag_slots": lag_slots, "max_lag_slots": max_lag_slots},
        )

    consecutive_errors = burnin.get("consecutive_errors")
    degraded_reason = burnin.get("degraded_reason")
    if type(consecutive_errors) is not int or consecutive_errors > 0 or degraded_reason is not None:
        return HeartbeatResult(
            False,
            EXIT_CONSECUTIVE_ERRORS,
            "PILOT_BURNIN_ERRORS_OR_DEGRADED",
            {
                "consecutive_errors": consecutive_errors,
                "degraded_reason": degraded_reason,
                "status": burnin.get("status"),
            },
        )

    return HeartbeatResult(
        True,
        EXIT_OK,
        "OK",
        {
            "trade_mode": health.get("trade_mode"),
            "auth_mode": health.get("auth_mode"),
            "liveness": health.get("liveness"),
            "age_ms": age_ms,
            "cursor_lag_slots": lag_slots,
            "consecutive_errors": consecutive_errors,
            "last_slot_ms": burnin.get("last_slot_ms"),
            "last_slot_mode": burnin.get("last_slot_mode"),
            "live_slot_count": burnin.get("live_slot_count"),
            "backfill_slot_count": burnin.get("backfill_slot_count"),
            "pending_notifications": burnin.get("pending_notifications"),
        },
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="External dead-man / heartbeat checker for QUANT API + PILOT-1 burn-in"
    )
    parser.add_argument(
        "--base-url",
        required=True,
        help="Target QUANT API URL (HTTPS or loopback HTTP, e.g. https://vps.tailnet.ts.net)",
    )
    parser.add_argument(
        "--token-env",
        default="QUANT_API_TOKEN",
        help="Environment variable holding the Bearer API token (default: QUANT_API_TOKEN)",
    )
    parser.add_argument(
        "--max-stale-sec",
        type=int,
        default=900,
        help="Maximum allowed age of pilot_burnin.updated_ms in seconds (default: 900)",
    )
    parser.add_argument(
        "--max-lag-slots",
        type=int,
        default=12,
        help="Maximum allowed cursor_lag_slots (default: 12)",
    )
    parser.add_argument(
        "--timeout-sec",
        type=float,
        default=10.0,
        help="HTTP request timeout in seconds (default: 10.0)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output",
    )
    return parser


def main(argv: list[str] | None = None, *, environ: dict[str, str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    env_map = os.environ if environ is None else environ
    token = env_map.get(args.token_env)
    result = check_heartbeat(
        args.base_url,
        token,
        max_stale_sec=args.max_stale_sec,
        max_lag_slots=args.max_lag_slots,
        timeout_sec=args.timeout_sec,
    )
    if args.json:
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    else:
        status_label = "HEALTHY" if result.ok else "UNHEALTHY"
        print(f"{status_label} exit={result.exit_code} reason={result.reason}")
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
