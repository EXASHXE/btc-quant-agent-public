"""Explicit, single-writer USD-M transport compatibility facade.

Decomposed into pure-stdlib ``quant_transport.binance_usdm.{signing,orders,pagination,client}``;
this module preserves complete backward-compatible re-exports for all public and tested symbols.
"""

from __future__ import annotations

from .binance_usdm import (
    _ALGO_TRANSIENT_CODES,  # noqa: F401
    _ALGO_TRANSIENT_STATES,  # noqa: F401
    _CLIENT_ID,  # noqa: F401
    _ERRORS,  # noqa: F401
    _INVALID,  # noqa: F401
    _MAX_BODY_BYTES,  # noqa: F401
    _MAX_TIMEOUT_MS,  # noqa: F401
    _MAX_TRADE_HISTORY_WINDOWS,  # noqa: F401
    _MONEY,  # noqa: F401
    _POLICY,  # noqa: F401
    _READ,  # noqa: F401
    _STALE,  # noqa: F401
    _STATES,  # noqa: F401
    _ZERO,  # noqa: F401
    ALLOWED_LIVE_HOSTS,
    TESTNET_HOST,
    BinanceUsdmLiveAdapter,
    HttpsLiveOpener,
    LiveOpener,
    LiveRequest,
    LiveRiskCaps,
    VenueOrder,
    VenueSnapshot,
    _ack,  # noqa: F401
    _client,  # noqa: F401
    _default_https_ssl_context,  # noqa: F401
    _NoRedirectHandler,  # noqa: F401
    _order,  # noqa: F401
    _rows,  # noqa: F401
    _validate_credentials,  # noqa: F401
    _wire,  # noqa: F401
    number,
    sign_usdm_query,
    venue_id,
)

__all__ = [
    "ALLOWED_LIVE_HOSTS",
    "TESTNET_HOST",
    "BinanceUsdmLiveAdapter",
    "HttpsLiveOpener",
    "LiveOpener",
    "LiveRequest",
    "LiveRiskCaps",
    "VenueOrder",
    "VenueSnapshot",
    "number",
    "sign_usdm_query",
    "venue_id",
]
