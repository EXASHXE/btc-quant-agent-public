"""ABI-V4 market_feed_v2 constants, strict JSON/Decimal parsers, and Binance kline row decoders."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from quant_core._strict_json import reject_json_constant
from quant_core.strategy_contracts import require_exact_int
from quant_core.strategy_v2 import ZERO, parse_strict_decimal
from quant_transport.routes import (
    FUNDING,
    INSTRUMENTS,
    INTERVALS,
    KLINES,
    MARK,
    PREMIUM_KLINES,
    TIME,
)

FIVE_MIN_MS = INTERVALS["5m"]
ONE_HOUR_MS = INTERVALS["1h"]
FOUR_HOUR_MS = INTERVALS["4h"]

DEFAULT_WARMUP_HOURS = 1440
DEFAULT_WARMUP_5M = 12
DEFAULT_WARMUP_4H = 250
MAX_KLINES_PAGE_LIMIT = 1500
DEFAULT_MAX_WEIGHT_PER_MINUTE = 1200
DEFAULT_RETENTION_BUFFER_HOURS = 168

FEATURE_CACHE_DB = "market_features_v2.sqlite"
FEATURE_CACHE_APP_ID = 0x51465432  # 'QFT2'
FEATURE_CACHE_USER_VERSION = 1

# 20 fractional digits stays strictly within strategy_v2.DECIMAL_STR_RE (<= 24 decimals)
# while exceeding IEEE-754 float64 precision (~1e-16).
DERIVED_QUANT = Decimal("0.00000000000000000001")
# Maximum ABI-V4 fractional precision accepted by strategy_v2.DECIMAL_STR_RE (<= 24 decimals).
_ABI_MAX_FRAC_QUANT = Decimal("0.000000000000000000000001")
# Documented venue rounding tolerance for taker volume identity validation.
TAKER_VOLUME_REL_TOL = Decimal("1e-8")

V2_PUBLIC_ROUTES = frozenset((TIME, INSTRUMENTS, KLINES, PREMIUM_KLINES, MARK, FUNDING))
_REANCHOR_CLOCK_CODES = frozenset(
    ("CLOCK_BRACKETS_DISAGREE", "WALL_CLOCK_DISCONTINUITY", "CLOCK_UNCERTAIN")
)

_CACHE_DDL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS hourly_feature_bars_v2 (
        symbol TEXT NOT NULL,
        open_ms INTEGER NOT NULL,
        end_ms INTEGER NOT NULL,
        open TEXT NOT NULL,
        high TEXT NOT NULL,
        low TEXT NOT NULL,
        close TEXT NOT NULL,
        volume TEXT NOT NULL,
        quote_volume TEXT NOT NULL,
        taker_buy_volume TEXT NOT NULL,
        taker_sell_volume TEXT NOT NULL,
        rv_5m TEXT,
        up_rv_5m TEXT,
        dn_rv_5m TEXT,
        gk_5m TEXT,
        prem_mean TEXT,
        tradable INTEGER NOT NULL DEFAULT 1,
        source_json TEXT NOT NULL,
        PRIMARY KEY (symbol, open_ms)
    ) WITHOUT ROWID
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_hourly_feature_bars_v2_sym_end
    ON hourly_feature_bars_v2(symbol, end_ms)
    """,
)


class S2UnavailableError(ValueError):
    """Required S2 exogenous series is missing, unverified, or stale beyond cutoff."""


@dataclass(frozen=True, slots=True)
class SyncStatsV2:
    """Per-cycle telemetry for cold-start backfill and SQLite cache reload verification."""

    requests_made: int
    weight_used: int
    cache_hits: int
    backfilled_hours: int
    elapsed_ms: int


def _reject_json_constant(token: str) -> Any:
    return reject_json_constant(token)


def _loads_no_float(raw_text: str) -> Any:
    """Decode JSON strictly preserving floating-point tokens as strings (zero IEEE floats/NaN/Inf)."""
    return json.loads(raw_text, parse_float=str, parse_constant=_reject_json_constant)


_ONE = Decimal("1")


def _parse_binance_decimal(
    value: Any,
    field_name: str,
    *,
    positive: bool = False,
    nonnegative: bool = False,
) -> Decimal:
    """Parse Binance numeric string/int/Decimal cleanly (accepting scientific notation, rejecting floats)."""
    vtype = type(value)
    if vtype is Decimal:
        if value.is_finite() and (not positive or value > ZERO) and (not nonnegative or value >= ZERO):
            return ZERO if value == ZERO else value
        parsed = parse_strict_decimal(value, field_name, positive=positive, nonnegative=nonnegative)
        assert parsed is not None
        return ZERO if parsed == ZERO else parsed
    if vtype is str:
        text = value.strip()
        if not text:
            raise ValueError(f"EMPTY_DECIMAL:{field_name}")
        try:
            dec = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError(f"INVALID_DECIMAL:{field_name}:{value!r}") from exc
        if not dec.is_finite():
            raise ValueError(f"NON_FINITE_DECIMAL:{field_name}:{value!r}")
        if (not positive or dec > ZERO) and (not nonnegative or dec >= ZERO):
            return ZERO if dec == ZERO else dec
        parsed = parse_strict_decimal(dec, field_name, positive=positive, nonnegative=nonnegative)
        assert parsed is not None
        return ZERO if parsed == ZERO else parsed
    parsed = parse_strict_decimal(value, field_name, positive=positive, nonnegative=nonnegative)
    assert parsed is not None
    return ZERO if parsed == ZERO else parsed


def _validate_taker_volume_decimals(
    vol: Decimal,
    tbv: Decimal,
    taker_sell_volume: Any = None,
) -> Decimal:
    tol = TAKER_VOLUME_REL_TOL * (max(_ONE, vol))
    if tbv > vol + tol:
        raise ValueError(
            f"INVALID_TAKER_VOLUME_IDENTITY:taker_buy_volume={tbv}>volume={vol}+tol={tol}"
        )
    if taker_sell_volume is None:
        return ZERO if tbv >= vol else (vol - tbv)
    tsv = _parse_binance_decimal(taker_sell_volume, "kline.taker_sell_volume", nonnegative=True)
    if tsv > vol + tol:
        raise ValueError(
            f"INVALID_TAKER_VOLUME_IDENTITY:taker_sell_volume={tsv}>volume={vol}+tol={tol}"
        )
    if abs((tbv + tsv) - vol) > tol:
        raise ValueError(
            f"INVALID_TAKER_VOLUME_IDENTITY:taker_buy_volume={tbv}+taker_sell_volume={tsv}!=volume={vol}"
        )
    return tsv


def validate_taker_volume_identity(
    volume: Any,
    taker_buy_volume: Any,
    taker_sell_volume: Any = None,
) -> Decimal:
    """Validate taker volume identity within documented venue rounding tolerance.

    Rejects impossible identities (``taker_buy_volume > volume + tol``,
    ``taker_sell_volume > volume + tol``, or explicit ``abs((buy + sell) - volume) > tol``)
    with ``ValueError("INVALID_TAKER_VOLUME_IDENTITY:...")``. Clamps derived
    ``taker_sell_volume`` to ``Decimal("0")`` only when ``taker_buy_volume`` exceeds
    ``volume`` within ``tol = Decimal("1e-8") * max(Decimal("1"), volume)``.
    """
    vol = _parse_binance_decimal(volume, "kline.volume", nonnegative=True)
    tbv = _parse_binance_decimal(taker_buy_volume, "kline.taker_buy_volume", nonnegative=True)
    return _validate_taker_volume_decimals(vol, tbv, taker_sell_volume)


def parse_binance_kline_row(
    row: Sequence[Any],
    *,
    width_ms: int,
    cutoff_ms: int,
    taker_sell_volume: Any = None,
) -> dict[str, Any] | None:
    """Parse one Binance USD-M /fapi/v1/klines row into pure-Decimal fields.

    Strictly excludes forming/unclosed candles (``end_ms > cutoff_ms``) by returning ``None``.
    Rejects impossible taker volume identities (``INVALID_TAKER_VOLUME_IDENTITY``) before
    any cache write or downstream evaluation.
    """
    if not isinstance(row, (list, tuple)) or len(row) < 10:
        raise ValueError("INVALID_KLINE_ROW_SCHEMA")
    opened, closed = row[0], row[6]
    if (
        type(opened) is not int
        or type(closed) is not int
        or opened < 0
        or opened % width_ms != 0
        or closed != opened + width_ms - 1
    ):
        raise ValueError("INVALID_KLINE_WINDOW")
    end_ms = closed + 1
    if end_ms > cutoff_ms:
        return None

    o = _parse_binance_decimal(row[1], "kline.open", positive=True)
    h = _parse_binance_decimal(row[2], "kline.high", positive=True)
    low_p = _parse_binance_decimal(row[3], "kline.low", positive=True)
    c = _parse_binance_decimal(row[4], "kline.close", positive=True)
    if not (low_p <= min(o, c) <= max(o, c) <= h):
        raise ValueError("INVALID_KLINE_OHLC_ENVELOPE")
    vol = _parse_binance_decimal(row[5], "kline.volume", nonnegative=True)
    qvol = _parse_binance_decimal(row[7], "kline.quote_volume", nonnegative=True)
    tbv = _parse_binance_decimal(row[9], "kline.taker_buy_volume", nonnegative=True)
    tsv = _validate_taker_volume_decimals(vol, tbv, taker_sell_volume)
    return {
        "open_ms": opened,
        "end_ms": end_ms,
        "open": o,
        "high": h,
        "low": low_p,
        "close": c,
        "volume": vol,
        "quote_volume": qvol,
        "taker_buy_volume": tbv,
        "taker_sell_volume": tsv,
    }


def parse_binance_premium_kline_row(
    row: Sequence[Any],
    *,
    width_ms: int,
    cutoff_ms: int,
) -> tuple[int, int, Decimal] | None:
    """Parse one Binance USD-M /fapi/v1/premiumIndexKlines row into (open_ms, end_ms, close).

    Strictly excludes forming/unclosed candles (``end_ms > cutoff_ms``) by returning ``None``.
    """
    if not isinstance(row, (list, tuple)) or len(row) < 7:
        raise ValueError("INVALID_PREMIUM_KLINE_ROW_SCHEMA")
    opened, closed = row[0], row[6]
    if (
        type(opened) is not int
        or type(closed) is not int
        or opened < 0
        or opened % width_ms != 0
        or closed != opened + width_ms - 1
    ):
        raise ValueError("INVALID_PREMIUM_KLINE_WINDOW")
    end_ms = closed + 1
    if end_ms > cutoff_ms:
        return None
    close = _parse_binance_decimal(row[4], "premium.close")
    return opened, end_ms, close


def paginate_kline_windows(
    start_open_ms: int,
    last_open_ms: int,
    *,
    width_ms: int,
    page_limit: int = MAX_KLINES_PAGE_LIMIT,
) -> list[tuple[int, int, int]]:
    """Split an aligned inclusive [start_open_ms, last_open_ms] span into <= page_limit pages.

    Returns ``[(page_start_ms, page_end_ms, limit), ...]`` directly compatible with
    ``quant_transport.routes.Request`` validation.
    """
    require_exact_int(start_open_ms, "start_open_ms", minimum=1)
    require_exact_int(last_open_ms, "last_open_ms", minimum=1)
    require_exact_int(width_ms, "width_ms", minimum=1)
    require_exact_int(page_limit, "page_limit", minimum=1, maximum=MAX_KLINES_PAGE_LIMIT)
    if start_open_ms > last_open_ms or start_open_ms % width_ms != 0 or last_open_ms % width_ms != 0:
        raise ValueError("INVALID_PAGINATION_WINDOW")

    pages: list[tuple[int, int, int]] = []
    cur = start_open_ms
    while cur <= last_open_ms:
        remaining = (last_open_ms - cur) // width_ms + 1
        limit = min(page_limit, remaining)
        page_end = cur + (limit - 1) * width_ms
        pages.append((cur, page_end, limit))
        cur = page_end + width_ms
    return pages
