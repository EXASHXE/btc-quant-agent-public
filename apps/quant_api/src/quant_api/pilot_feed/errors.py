"""Constants, error types, proxy validation, and poll error classification for Pilot burn-in feed."""

from __future__ import annotations

import sqlite3
import time
from urllib.parse import urlparse

import httpx

from quant_core.execution_kernel import ExecutionDisabledError
from quant_core.shadow_v2 import ShadowIsolationError
from quant_core.strategy_contracts import StrategyContractError
from quant_transport.routes import (
    FUNDING,
    INSTRUMENTS,
    KLINES,
    MARK,
    PREMIUM_KLINES,
    TIME,
    SourceBlocked,
)

from ..execution_worker import PersistenceQuarantineError

WARMUP = {"5m": 12, "1h": 90, "4h": 250}
PUBLIC_ROUTES = frozenset((TIME, INSTRUMENTS, KLINES, PREMIUM_KLINES, MARK, FUNDING))
FEED_VERSIONS = ("v1", "v2", "auto")
HOLDOUT_START_MS = 1777593600000  # 2026-05-01T00:00:00Z (inclusive)
HOLDOUT_END_MS = 1797724800000  # 2026-12-20T00:00:00Z (exclusive)
CATCHUP_MODES = ("strict", "bounded_chunked")
TRANSIENT_CLOCK_CODES = frozenset(
    (
        "VENUE_CLOCK_OFFSET_UNBOUNDED",
        "CLOCK_UNCERTAIN",
        "CLOCK_BRACKETS_DISAGREE",
        "WALL_CLOCK_DISCONTINUITY",
    )
)
_REANCHOR_CLOCK_CODES = frozenset(
    ("CLOCK_BRACKETS_DISAGREE", "WALL_CLOCK_DISCONTINUITY", "CLOCK_UNCERTAIN")
)
PROXY_SCHEMES = frozenset(("http", "https", "socks5", "socks5h"))


class FeedGap(ValueError):
    """A completed slot or its required history is missing or out of order."""


class StaleFilters(ValueError):
    """Current verified trading filters are unavailable."""


class HoldoutWarmupLocked(ValueError):
    """Warmup interval overlaps the sealed S3 Holdout window while locked."""


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def validate_proxy_url(proxy: str | None) -> str | None:
    if proxy is None:
        return None
    if type(proxy) is not str or not proxy or any(ch.isspace() for ch in proxy):
        raise ValueError("INVALID_PROXY_URL")
    parsed = urlparse(proxy)
    if parsed.scheme not in PROXY_SCHEMES or not parsed.hostname:
        raise ValueError("INVALID_PROXY_URL")
    return proxy


def classify_poll_error(exc: BaseException) -> tuple[bool, str, str]:
    """Classify a burn-in poll error into (is_transient, alert_code, degraded_reason)."""
    if isinstance(exc, HoldoutWarmupLocked):
        return False, "PILOT_FEED_FAILED", str(exc) or "PILOT_HOLDOUT_WARMUP_LOCKED"
    if isinstance(exc, FeedGap):
        return True, "PILOT_FEED_GAP", str(exc) or "PILOT_FEED_GAP"
    if isinstance(exc, StaleFilters):
        return True, "PILOT_FILTER_STALE", str(exc) or "PILOT_FILTER_STALE"
    if isinstance(exc, httpx.TransportError):
        return True, "PILOT_FEED_FAILED", type(exc).__name__
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        is_transient = status >= 500 or status == 429
        return is_transient, "PILOT_FEED_FAILED", f"HTTP_{status}"
    if isinstance(exc, SourceBlocked):
        is_transient = exc.code in TRANSIENT_CLOCK_CODES
        return is_transient, "PILOT_FEED_FAILED", exc.code
    if isinstance(exc, ExecutionDisabledError):
        detail = str(exc) or "EXECUTION_DISABLED"
        if "PILOT_ACCOUNT_BLOCKED" in detail:
            return True, "PILOT_FEED_FAILED", "PILOT_ACCOUNT_BLOCKED"
        return False, "PILOT_FEED_FAILED", detail
    if isinstance(
        exc,
        (
            PersistenceQuarantineError,
            ShadowIsolationError,
            StrategyContractError,
            sqlite3.Error,
            TypeError,
            KeyError,
        ),
    ):
        return False, "PILOT_FEED_FAILED", str(exc) or type(exc).__name__
    if isinstance(exc, ValueError):
        detail = str(exc) or "VALUE_ERROR"
        if detail == "INVALID_PILOT_MARK_TIME" or type(exc).__name__ == "S2UnavailableError":
            return True, "PILOT_FEED_FAILED", detail
        return False, "PILOT_FEED_FAILED", detail
    return False, "PILOT_FEED_FAILED", str(exc) or type(exc).__name__
