"""Owner-launched USD-M public data feed for the isolated Pilot paper and shadow lanes.

Thin backward-compatible façade delegating to ``quant_api.pilot_feed.*``.
"""

from __future__ import annotations

from .pilot_feed import (
    _REANCHOR_CLOCK_CODES,
    CATCHUP_MODES,
    FEED_VERSIONS,
    HOLDOUT_END_MS,
    HOLDOUT_START_MS,
    PRIMARY,
    PROXY_SCHEMES,
    PUBLIC_ROUTES,
    STEP,
    SYMBOLS,
    TRANSIENT_CLOCK_CODES,
    WARMUP,
    BinancePilotFeed,
    BurnInRunner,
    FeedGap,
    HoldoutWarmupLocked,
    StaleFilters,
    build_burnin_cli_parser,
    classify_poll_error,
    create_pilot_feed,
    main,
    now_ms,
    validate_proxy_url,
)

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

if __name__ == "__main__":
    main()
