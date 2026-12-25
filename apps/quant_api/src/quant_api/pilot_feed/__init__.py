"""Pilot burn-in public feed and runner package (errors, BinancePilotFeed, BurnInRunner, CLI)."""

from __future__ import annotations

from quant_core.pilot1 import PRIMARY, STEP, SYMBOLS

from .binance_feed import BinancePilotFeed, create_pilot_feed
from .cli import build_burnin_cli_parser, main
from .errors import (
    _REANCHOR_CLOCK_CODES,
    CATCHUP_MODES,
    FEED_VERSIONS,
    HOLDOUT_END_MS,
    HOLDOUT_START_MS,
    PROXY_SCHEMES,
    PUBLIC_ROUTES,
    TRANSIENT_CLOCK_CODES,
    WARMUP,
    FeedGap,
    HoldoutWarmupLocked,
    StaleFilters,
    classify_poll_error,
    now_ms,
    validate_proxy_url,
)
from .runner import BurnInRunner

__all__ = [
    "CATCHUP_MODES",
    "FEED_VERSIONS",
    "HOLDOUT_END_MS",
    "HOLDOUT_START_MS",
    "PRIMARY",
    "PROXY_SCHEMES",
    "PUBLIC_ROUTES",
    "STEP",
    "SYMBOLS",
    "TRANSIENT_CLOCK_CODES",
    "WARMUP",
    "_REANCHOR_CLOCK_CODES",
    "BinancePilotFeed",
    "BurnInRunner",
    "FeedGap",
    "HoldoutWarmupLocked",
    "StaleFilters",
    "build_burnin_cli_parser",
    "classify_poll_error",
    "create_pilot_feed",
    "main",
    "now_ms",
    "validate_proxy_url",
]
