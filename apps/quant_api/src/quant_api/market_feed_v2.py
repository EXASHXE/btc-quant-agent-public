"""ABI-V4 live public market feed (market_feed_v2) with 1440h SQLite rolling feature cache.

Constructs immutable pure-Decimal ``CrossAssetFrameV2`` snapshots carrying:
  - ``HourlyFeatureBarV2`` under ``frame.bars[symbol]["1h"]`` with Binance USD-M
    ``quote_volume``, ``taker_buy_volume``, derived ``taker_sell_volume``,
    causal 5m-to-1h ``rv_5m`` / ``up_rv_5m`` / ``dn_rv_5m``, and ``prem_mean``
    from ``/fapi/v1/premiumIndexKlines``.
  - Persistent SQLite rolling cache (strictly ``PRAGMA journal_mode=DELETE``) so restarts
    recover ``1440h`` warmup in ``< 1s`` without re-fetching 17,280 5m bars.
  - Paginated ``1440h`` cold-start backfill with Binance request weight/rate-limit pacing
    and fail-closed S3 Holdout wall guard (never touches ``>= 2026-05-01 UTC`` in DEV/replay).
  - Verified ``S2SnapshotV2`` exogenous context (``qqq``, ``stablecoin_supply``,
    ``btc_etf_net_flow_musd`` preserving Astra P1-R1 ``0 <= available_ms <= fetched_ms <= updated_ms``
    and ``120h`` staleness cutoff) under ``frame.context["exogenous_s2"]``.
  - Live ``venue_rules_sync.py`` (``exchangeInfo`` + optional ``leverageBracket``) filter binding.

Strictly zero ``quant_research`` imports and zero binary ``float`` values inside frames.
"""

from __future__ import annotations

import json
import math
import sqlite3
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Any

import httpx

from quant_core.execution_kernel import (
    EffectiveFilterSpec,
    FilterResolutionError,
    SymbolMarginBracketSpec,
    TermBasis,
    VenueRulesSnapshot,
    load_venue_rules_snapshot,
    save_venue_rules_snapshot,
)
from quant_core.plugins.sp2_portfolio_core import EPS as _FLOAT_EPS
from quant_core.plugins.sp2_portfolio_core import compute_gk_from_ohlc
from quant_core.portfolio_v2 import (
    DEFAULT_S2_MAX_STALENESS_MS,
    EXOGENOUS_S2_CONTEXT_KEY,
    REQUIRED_S2_SERIES_WAVE0,
    HourlyFeatureBarV2,
    S2SeriesPointV2,
    S2SnapshotV2,
)
from quant_core.strategy_contracts import (
    canonical_encode,
    canonical_sha256,
    require_exact_int,
    require_symbol,
)
from quant_core.strategy_v2 import (
    ZERO,
    BarV2,
    CrossAssetFrameV2,
    format_canonical_decimal,
    parse_strict_decimal,
)
from quant_transport.clock import TIMING_MODEL, Sample, SystemClock, VenueTime, check_elapsed
from quant_transport.routes import (
    FUNDING,
    HOST,
    INSTRUMENTS,
    INTERVALS,
    KLINES,
    MARK,
    PREMIUM_KLINES,
    SYMBOLS,
    TIME,
    Request,
    SourceBlocked,
    parse_symbols,
    require,
)
from quant_transport.sqlite_util import open_readonly_sqlite, open_rw_sqlite

from .exogenous_feed import (
    EXOGENOUS_SCHEMA_VERSION,
    S2ExogenousCollector,
    load_exogenous_cache,
)
from .pilot1_feed import (
    HOLDOUT_END_MS,
    HOLDOUT_START_MS,
    FeedGap,
    HoldoutWarmupLocked,
    StaleFilters,
    now_ms,
    validate_proxy_url,
)
from .venue_rules_sync import build_snapshot_from_payloads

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
    raise ValueError(f"NON_FINITE_JSON_CONSTANT:{token}")


def _loads_no_float(raw_text: str) -> Any:
    """Decode JSON strictly preserving floating-point tokens as strings (zero IEEE floats/NaN/Inf)."""
    return json.loads(raw_text, parse_float=str, parse_constant=_reject_json_constant)


def _quant_derived(value: Decimal) -> Decimal:
    q = value.quantize(DERIVED_QUANT, rounding=ROUND_HALF_EVEN)
    return ZERO if q == ZERO else q


def _kahan_sum(values: Sequence[float]) -> float:
    """IEEE-754 float64 Kahan compensated sum matching studio_ref_panel_v2 groupby().sum() bit-for-bit."""
    total = 0.0
    comp = 0.0
    for val in values:
        y = val - comp
        t = total + y
        comp = (t - total) - y
        total = t
    return total


def _float_to_abi_decimal(value: float) -> Decimal:
    """Convert finite IEEE-754 float64 to a lossless ABI-V4 fixed-point Decimal (<= 24 decimals).

    Preserves exact ``float(Decimal(format_canonical_decimal(d))) == value`` bit-for-bit for all
    values whose shortest decimal representation has <= 24 fractional digits, and rounds sub-1e-24
    tails cleanly onto ``_ABI_MAX_FRAC_QUANT`` so ``strategy_v2.DECIMAL_STR_RE`` always holds.
    """
    if not math.isfinite(value):
        raise ValueError(f"NON_FINITE_FLOAT:{value!r}")
    if value == 0.0:
        return ZERO
    dec = Decimal(repr(value))
    exp = dec.as_tuple().exponent
    if isinstance(exp, int) and exp < -24:
        dec = dec.quantize(_ABI_MAX_FRAC_QUANT, rounding=ROUND_HALF_EVEN)
    if dec == ZERO:
        return ZERO
    rendered = format_canonical_decimal(dec)
    assert rendered is not None
    return Decimal(rendered)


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
    tol = TAKER_VOLUME_REL_TOL * max(Decimal("1"), vol)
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


def _parse_binance_decimal(
    value: Any,
    field_name: str,
    *,
    positive: bool = False,
    nonnegative: bool = False,
) -> Decimal:
    """Parse Binance numeric string/int/Decimal cleanly (accepting scientific notation, rejecting floats)."""
    if isinstance(value, (bool, float)):
        # Delegate to parse_strict_decimal for canonical error codes.
        parsed = parse_strict_decimal(value, field_name, positive=positive, nonnegative=nonnegative)
        assert parsed is not None
        return parsed
    if type(value) is str:
        text = value.strip()
        if not text:
            raise ValueError(f"EMPTY_DECIMAL:{field_name}")
        try:
            dec = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError(f"INVALID_DECIMAL:{field_name}:{value!r}") from exc
        if not dec.is_finite():
            raise ValueError(f"NON_FINITE_DECIMAL:{field_name}:{value!r}")
        value = ZERO if dec == ZERO else dec
    parsed = parse_strict_decimal(value, field_name, positive=positive, nonnegative=nonnegative)
    assert parsed is not None
    return ZERO if parsed == ZERO else parsed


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
    tsv = validate_taker_volume_identity(vol, tbv, taker_sell_volume)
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


def _extract_bar_fields(bar: Mapping[str, Any] | BarV2 | HourlyFeatureBarV2) -> tuple[int, int, Decimal]:
    if isinstance(bar, Mapping):
        open_ms = bar["open_ms"]
        end_ms = bar["end_ms"]
        close = parse_strict_decimal(bar["close"], "bar.close", positive=True)
    else:
        open_ms = bar.open_ms
        end_ms = bar.end_ms
        close = parse_strict_decimal(bar.close, "bar.close", positive=True)
    assert close is not None
    return require_exact_int(open_ms, "open_ms", minimum=0), require_exact_int(end_ms, "end_ms", minimum=1), close


def compute_hourly_rv_semivariance(
    bars_5m: Sequence[Mapping[str, Any] | BarV2 | HourlyFeatureBarV2],
    *,
    hour_open_ms: int,
    hour_end_ms: int,
    prev_5m_close: Decimal | None = None,
    require_complete: bool = True,
) -> tuple[Decimal, Decimal, Decimal]:
    """Compute causal 5m->1h (rv_5m, up_rv_5m, dn_rv_5m) matching studio_ref_panel_v2 bit-for-bit.

    Uses IEEE-754 float64 ``math.log`` differences and Kahan compensated summation identically
    to ``build_ref_panel_v2.py`` / ``sp2_portfolio_core.aggregate_5m_bars_for_hour``, then
    serializes lossless fixed-point ABI-V4 ``Decimal`` values (zero binary floats exposed):
      ``r_i = math.log(max(close_i, 1e-12)) - math.log(max(close_{i-1}, 1e-12))``
      ``rv_5m = sum(r_i^2)``, ``up_rv_5m = sum(r_i^2 for r_i > 0)``, ``dn_rv_5m = sum(r_i^2 for r_i < 0)``
    """
    require_exact_int(hour_open_ms, "hour_open_ms", minimum=0)
    require_exact_int(hour_end_ms, "hour_end_ms", minimum=1)
    if hour_end_ms - hour_open_ms != ONE_HOUR_MS:
        raise ValueError("INVALID_HOUR_WINDOW")

    parsed_prev = parse_strict_decimal(prev_5m_close, "prev_5m_close", allow_none=True, positive=True)
    explicit_prev = parsed_prev is not None
    in_hour: dict[int, tuple[int, Decimal]] = {}
    pre_open_ms = hour_open_ms - FIVE_MIN_MS

    for bar in bars_5m:
        o_ms, e_ms, close = _extract_bar_fields(bar)
        if e_ms - o_ms != FIVE_MIN_MS:
            raise ValueError("INVALID_5M_BAR_WIDTH")
        if o_ms == pre_open_ms and e_ms == hour_open_ms:
            if not explicit_prev:
                parsed_prev = close
        elif hour_open_ms <= o_ms and e_ms <= hour_end_ms:
            in_hour[o_ms] = (e_ms, close)

    expected_opens = [hour_open_ms + k * FIVE_MIN_MS for k in range(12)]
    if require_complete:
        if len(in_hour) != 12 or any(o not in in_hour for o in expected_opens):
            raise FeedGap(f"INCOMPLETE_5M_WINDOW:{hour_open_ms}:{hour_end_ms}")
        ordered = [(o, in_hour[o][0], in_hour[o][1]) for o in expected_opens]
    else:
        ordered = [(o, in_hour[o][0], in_hour[o][1]) for o in sorted(in_hour)]
        if not ordered:
            raise FeedGap(f"EMPTY_5M_WINDOW:{hour_open_ms}:{hour_end_ms}")

    rv_terms: list[float] = []
    up_terms: list[float] = []
    dn_terms: list[float] = []
    prev_end: int | None = hour_open_ms if parsed_prev is not None else None
    prev_close_f: float | None = float(parsed_prev) if parsed_prev is not None else None
    for o_ms, e_ms, close in ordered:
        close_f = float(close)
        if prev_close_f is not None and prev_end == o_ms:
            ret = math.log(max(close_f, _FLOAT_EPS)) - math.log(max(prev_close_f, _FLOAT_EPS))
            sq = ret * ret
            rv_terms.append(sq)
            up_terms.append(sq if ret > 0.0 else 0.0)
            dn_terms.append(sq if ret < 0.0 else 0.0)
        else:
            rv_terms.append(0.0)
            up_terms.append(0.0)
            dn_terms.append(0.0)
        prev_end = e_ms
        prev_close_f = close_f

    return (
        _float_to_abi_decimal(_kahan_sum(rv_terms)),
        _float_to_abi_decimal(_kahan_sum(up_terms)),
        _float_to_abi_decimal(_kahan_sum(dn_terms)),
    )


def _extract_bar_ohlc_fields(
    bar: Mapping[str, Any] | BarV2 | HourlyFeatureBarV2,
) -> tuple[int, int, Decimal, Decimal, Decimal, Decimal]:
    if isinstance(bar, Mapping):
        open_ms = bar["open_ms"]
        end_ms = bar["end_ms"]
        raw_o, raw_h, raw_l, raw_c = bar["open"], bar["high"], bar["low"], bar["close"]
    else:
        open_ms = bar.open_ms
        end_ms = bar.end_ms
        raw_o, raw_h, raw_l, raw_c = bar.open, bar.high, bar.low, bar.close
    o = _parse_binance_decimal(raw_o, "bar.open", positive=True)
    h = _parse_binance_decimal(raw_h, "bar.high", positive=True)
    low_p = _parse_binance_decimal(raw_l, "bar.low", positive=True)
    c = _parse_binance_decimal(raw_c, "bar.close", positive=True)
    return (
        require_exact_int(open_ms, "open_ms", minimum=0),
        require_exact_int(end_ms, "end_ms", minimum=1),
        o,
        h,
        low_p,
        c,
    )


def compute_hourly_gk_variance(
    bars_5m: Sequence[Mapping[str, Any] | BarV2 | HourlyFeatureBarV2],
    *,
    hour_open_ms: int,
    hour_end_ms: int,
    require_complete: bool = True,
) -> Decimal:
    """Compute causal 5m->1h Garman-Klass variance (gk_5m) matching studio_ref_panel_v2 bit-for-bit.

    Uses IEEE-754 float64 ``compute_gk_from_ohlc`` and Kahan compensated summation identically
    to ``build_ref_panel_v2.py``, then serializes a lossless fixed-point ABI-V4 ``Decimal``:
      ``hl_i = math.log(max(high_i, 1e-12) / max(low_i, 1e-12))``
      ``co_i = math.log(max(close_i, 1e-12) / max(open_i, 1e-12))``
      ``gk_i = max(0.5 * hl_i^2 - (2 * math.log(2) - 1) * co_i^2, 0.0)``
      ``gk_5m = sum(gk_i for i in 1..12)``

    Deduplicates 5m bars by ``open_ms`` (keeping latest, matching ``build_ref_panel_v2.py``)
    and strictly excludes any prior-hour anchor or forming/future 5m bar.
    """
    require_exact_int(hour_open_ms, "hour_open_ms", minimum=0)
    require_exact_int(hour_end_ms, "hour_end_ms", minimum=1)
    if hour_end_ms - hour_open_ms != ONE_HOUR_MS:
        raise ValueError("INVALID_HOUR_WINDOW")

    in_hour: dict[int, tuple[Decimal, Decimal, Decimal, Decimal]] = {}
    for bar in bars_5m:
        o_ms, e_ms, o, h, low_p, c = _extract_bar_ohlc_fields(bar)
        if e_ms - o_ms != FIVE_MIN_MS:
            raise ValueError("INVALID_5M_BAR_WIDTH")
        if hour_open_ms <= o_ms and e_ms <= hour_end_ms:
            in_hour[o_ms] = (o, h, low_p, c)

    expected_opens = [hour_open_ms + k * FIVE_MIN_MS for k in range(12)]
    if require_complete:
        if len(in_hour) != 12 or any(o not in in_hour for o in expected_opens):
            raise FeedGap(f"INCOMPLETE_5M_WINDOW:{hour_open_ms}:{hour_end_ms}")
        ordered = [in_hour[o] for o in expected_opens]
    else:
        ordered = [in_hour[o] for o in sorted(in_hour)]
        if not ordered:
            raise FeedGap(f"EMPTY_5M_WINDOW:{hour_open_ms}:{hour_end_ms}")

    gk_terms = [
        compute_gk_from_ohlc(float(o), float(h), float(low_p), float(c))
        for o, h, low_p, c in ordered
    ]
    return _float_to_abi_decimal(_kahan_sum(gk_terms))


def compute_hourly_prem_mean(
    prem_points: Sequence[tuple[int, int, Decimal]],
    *,
    hour_open_ms: int,
    hour_end_ms: int,
    interval: str = "5m",
    require_complete: bool = True,
) -> Decimal | None:
    """Compute causal hourly ``prem_mean`` from completed 5m or 1h premiumIndexKlines."""
    require_exact_int(hour_open_ms, "hour_open_ms", minimum=0)
    require_exact_int(hour_end_ms, "hour_end_ms", minimum=1)
    if hour_end_ms - hour_open_ms != ONE_HOUR_MS:
        raise ValueError("INVALID_HOUR_WINDOW")
    if interval not in ("5m", "1h"):
        raise ValueError(f"UNSUPPORTED_PREMIUM_INTERVAL:{interval}")

    width = INTERVALS[interval]
    expected_count = ONE_HOUR_MS // width
    in_hour: dict[int, Decimal] = {}
    for o_ms, e_ms, close in prem_points:
        if e_ms - o_ms != width:
            raise ValueError("INVALID_PREMIUM_WIDTH")
        if hour_open_ms <= o_ms and e_ms <= hour_end_ms:
            val = parse_strict_decimal(close, "premium.close")
            assert val is not None
            in_hour[o_ms] = val

    if require_complete:
        expected_opens = [hour_open_ms + k * width for k in range(expected_count)]
        if len(in_hour) != expected_count or any(o not in in_hour for o in expected_opens):
            raise FeedGap(f"INCOMPLETE_PREMIUM_WINDOW:{interval}:{hour_open_ms}:{hour_end_ms}")
    elif not in_hour:
        return None

    with localcontext() as ctx:
        ctx.prec = 40
        mean_val = sum(in_hour.values(), ZERO) / Decimal(len(in_hour))
    return _quant_derived(mean_val)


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


class HourlyFeatureCacheV2:
    """Persistent SQLite rolling cache for completed HourlyFeatureBarV2 rows (DELETE journal)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with open_rw_sqlite(
            self.db_path,
            mode="rwc",
            app_id=FEATURE_CACHE_APP_ID,
            user_version=FEATURE_CACHE_USER_VERSION,
            require_delete_journal=True,
            synchronous="FULL",
            begin="IMMEDIATE",
            init_ddl=_CACHE_DDL,
        ) as db:
            # Explicit verification that DELETE journal mode is active and persisted.
            mode = str(db.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            if mode != "delete":
                raise sqlite3.DatabaseError(f"EXPECTED_DELETE_JOURNAL_MODE:{mode}")
            # Idempotent legacy schema migration: add gk_5m TEXT column if missing.
            cols = {
                str(r[1])
                for r in db.execute("PRAGMA table_info(hourly_feature_bars_v2)").fetchall()
            }
            if "gk_5m" not in cols:
                db.execute("ALTER TABLE hourly_feature_bars_v2 ADD COLUMN gk_5m TEXT")

    @staticmethod
    def _has_complete_features(bar: HourlyFeatureBarV2) -> bool:
        return (
            bar.rv_5m is not None
            and bar.up_rv_5m is not None
            and bar.dn_rv_5m is not None
            and bar.prem_mean is not None
            and bar.source.get("gk_5m") is not None
        )

    def journal_mode(self) -> str:
        with open_readonly_sqlite(
            self.db_path,
            app_id=FEATURE_CACHE_APP_ID,
            user_version=FEATURE_CACHE_USER_VERSION,
            require_delete_journal=True,
        ) as db:
            return str(db.execute("PRAGMA journal_mode").fetchone()[0]).lower()

    def upsert_bars(self, symbol: str, bars: Sequence[HourlyFeatureBarV2]) -> int:
        sym = require_symbol(symbol)
        if not bars:
            return 0
        rows_to_write: list[tuple[Any, ...]] = []
        for bar in bars:
            if not isinstance(bar, HourlyFeatureBarV2):
                raise TypeError(f"Expected HourlyFeatureBarV2, got {type(bar).__name__}")
            if bar.end_ms - bar.open_ms != ONE_HOUR_MS or bar.open_ms % ONE_HOUR_MS != 0:
                raise ValueError("INVALID_HOURLY_FEATURE_BAR_ALIGNMENT")
            validate_taker_volume_identity(
                bar.volume, bar.taker_buy_volume, bar.taker_sell_volume
            )
            source_dict = dict(bar.source)
            raw_gk = source_dict.get("gk_5m")
            gk_str: str | None = None
            if raw_gk is not None:
                gk_dec = parse_strict_decimal(raw_gk, "bar.source.gk_5m", nonnegative=True)
                assert gk_dec is not None
                gk_str = format_canonical_decimal(gk_dec)
                assert gk_str is not None
                source_dict["gk_5m"] = gk_str
            rows_to_write.append(
                (
                    sym,
                    bar.open_ms,
                    bar.end_ms,
                    format_canonical_decimal(bar.open),
                    format_canonical_decimal(bar.high),
                    format_canonical_decimal(bar.low),
                    format_canonical_decimal(bar.close),
                    format_canonical_decimal(bar.volume),
                    format_canonical_decimal(bar.quote_volume),
                    format_canonical_decimal(bar.taker_buy_volume),
                    format_canonical_decimal(bar.taker_sell_volume),
                    format_canonical_decimal(bar.rv_5m),
                    format_canonical_decimal(bar.up_rv_5m),
                    format_canonical_decimal(bar.dn_rv_5m),
                    gk_str,
                    format_canonical_decimal(bar.prem_mean),
                    1 if bar.tradable else 0,
                    canonical_encode(source_dict),
                )
            )
        with open_rw_sqlite(
            self.db_path,
            mode="rw",
            app_id=FEATURE_CACHE_APP_ID,
            user_version=FEATURE_CACHE_USER_VERSION,
            require_delete_journal=True,
            synchronous="FULL",
            begin="IMMEDIATE",
        ) as db:
            db.executemany(
                """
                INSERT OR REPLACE INTO hourly_feature_bars_v2 (
                    symbol, open_ms, end_ms, open, high, low, close, volume,
                    quote_volume, taker_buy_volume, taker_sell_volume,
                    rv_5m, up_rv_5m, dn_rv_5m, gk_5m, prem_mean, tradable, source_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows_to_write,
            )
        return len(rows_to_write)

    @staticmethod
    def _row_to_bar(row: tuple[Any, ...]) -> HourlyFeatureBarV2:
        (
            open_ms,
            end_ms,
            o,
            h,
            low_p,
            c,
            vol,
            qvol,
            tbv,
            tsv,
            rv,
            up_rv,
            dn_rv,
            gk_col,
            prem,
            tradable,
            source_json,
        ) = row
        source_map = _loads_no_float(source_json)
        if not isinstance(source_map, dict):
            source_map = {}
        raw_gk = gk_col if gk_col is not None else source_map.get("gk_5m")
        if raw_gk is not None:
            gk_dec = parse_strict_decimal(raw_gk, "gk_5m", nonnegative=True)
            assert gk_dec is not None
            source_map["gk_5m"] = format_canonical_decimal(gk_dec)
        return HourlyFeatureBarV2(
            open_ms=open_ms,
            end_ms=end_ms,
            open=Decimal(o),
            high=Decimal(h),
            low=Decimal(low_p),
            close=Decimal(c),
            volume=Decimal(vol),
            quote_volume=Decimal(qvol),
            taker_buy_volume=Decimal(tbv),
            taker_sell_volume=Decimal(tsv),
            rv_5m=Decimal(rv) if rv is not None else None,
            up_rv_5m=Decimal(up_rv) if up_rv is not None else None,
            dn_rv_5m=Decimal(dn_rv) if dn_rv is not None else None,
            prem_mean=Decimal(prem) if prem is not None else None,
            tradable=bool(tradable),
            source=source_map,
        )

    def load_range(
        self,
        symbol: str,
        start_open_ms: int,
        cutoff_ms: int,
    ) -> dict[int, HourlyFeatureBarV2]:
        sym = require_symbol(symbol)
        require_exact_int(start_open_ms, "start_open_ms", minimum=0)
        require_exact_int(cutoff_ms, "cutoff_ms", minimum=1)
        with open_readonly_sqlite(
            self.db_path,
            app_id=FEATURE_CACHE_APP_ID,
            user_version=FEATURE_CACHE_USER_VERSION,
            require_delete_journal=True,
        ) as db:
            rows = db.execute(
                """
                SELECT open_ms, end_ms, open, high, low, close, volume,
                       quote_volume, taker_buy_volume, taker_sell_volume,
                       rv_5m, up_rv_5m, dn_rv_5m, gk_5m, prem_mean, tradable, source_json
                FROM hourly_feature_bars_v2
                WHERE symbol=? AND open_ms>=? AND end_ms<=?
                ORDER BY open_ms ASC
                """,
                (sym, start_open_ms, cutoff_ms),
            ).fetchall()
        return {row[0]: self._row_to_bar(row) for row in rows}

    def load_contiguous_window(
        self,
        symbol: str,
        cutoff_ms: int,
        hours: int,
        *,
        require_features: bool = True,
    ) -> tuple[HourlyFeatureBarV2, ...] | None:
        """Fast-path load of ``hours`` contiguous completed 1h bars ending at ``cutoff_ms``."""
        require_exact_int(cutoff_ms, "cutoff_ms", minimum=ONE_HOUR_MS)
        require_exact_int(hours, "hours", minimum=1)
        if cutoff_ms % ONE_HOUR_MS != 0:
            raise ValueError("CUTOFF_NOT_HOURLY_ALIGNED")
        start_open_ms = cutoff_ms - hours * ONE_HOUR_MS
        cached = self.load_range(symbol, start_open_ms, cutoff_ms)
        if len(cached) != hours:
            return None
        bars: list[HourlyFeatureBarV2] = []
        for i in range(hours):
            expected_open = start_open_ms + i * ONE_HOUR_MS
            bar = cached.get(expected_open)
            if bar is None or bar.end_ms != expected_open + ONE_HOUR_MS:
                return None
            if require_features and not self._has_complete_features(bar):
                return None
            bars.append(bar)
        return tuple(bars)

    def missing_hour_ranges(
        self,
        symbol: str,
        start_open_ms: int,
        cutoff_ms: int,
        *,
        require_features: bool = True,
    ) -> list[tuple[int, int]]:
        """Return minimal contiguous inclusive (first_open_ms, last_open_ms) missing spans."""
        require_exact_int(start_open_ms, "start_open_ms", minimum=0)
        require_exact_int(cutoff_ms, "cutoff_ms", minimum=ONE_HOUR_MS)
        if start_open_ms >= cutoff_ms or start_open_ms % ONE_HOUR_MS != 0 or cutoff_ms % ONE_HOUR_MS != 0:
            raise ValueError("INVALID_HOURLY_RANGE")

        cached = self.load_range(symbol, start_open_ms, cutoff_ms)
        missing_opens: list[int] = []
        for open_ms in range(start_open_ms, cutoff_ms, ONE_HOUR_MS):
            bar = cached.get(open_ms)
            complete = (
                bar is not None
                and bar.end_ms == open_ms + ONE_HOUR_MS
                and (not require_features or self._has_complete_features(bar))
            )
            if not complete:
                missing_opens.append(open_ms)

        if not missing_opens:
            return []
        ranges: list[tuple[int, int]] = []
        span_start = missing_opens[0]
        span_prev = missing_opens[0]
        for ts in missing_opens[1:]:
            if ts == span_prev + ONE_HOUR_MS:
                span_prev = ts
            else:
                ranges.append((span_start, span_prev))
                span_start = span_prev = ts
        ranges.append((span_start, span_prev))
        return ranges

    def prune_before(self, symbol: str, min_open_ms: int) -> int:
        sym = require_symbol(symbol)
        require_exact_int(min_open_ms, "min_open_ms", minimum=0)
        with open_rw_sqlite(
            self.db_path,
            mode="rw",
            app_id=FEATURE_CACHE_APP_ID,
            user_version=FEATURE_CACHE_USER_VERSION,
            require_delete_journal=True,
            synchronous="FULL",
            begin="IMMEDIATE",
        ) as db:
            cur = db.execute(
                "DELETE FROM hourly_feature_bars_v2 WHERE symbol=? AND open_ms<?",
                (sym, min_open_ms),
            )
            return int(cur.rowcount)

    def count_rows(self, symbol: str | None = None) -> int:
        with open_readonly_sqlite(
            self.db_path,
            app_id=FEATURE_CACHE_APP_ID,
            user_version=FEATURE_CACHE_USER_VERSION,
            require_delete_journal=True,
        ) as db:
            if symbol is None:
                return int(db.execute("SELECT COUNT(*) FROM hourly_feature_bars_v2").fetchone()[0])
            return int(
                db.execute(
                    "SELECT COUNT(*) FROM hourly_feature_bars_v2 WHERE symbol=?",
                    (require_symbol(symbol),),
                ).fetchone()[0]
            )


def build_s2_snapshot_from_cache(
    cache_doc: Mapping[str, Any] | None,
    *,
    as_of_ms: int,
    required_series: Sequence[str] = REQUIRED_S2_SERIES_WAVE0,
    extra_series: Sequence[str] = (),
    max_staleness_ms: int = DEFAULT_S2_MAX_STALENESS_MS,
) -> tuple[S2SnapshotV2, dict[str, Any]]:
    """Build a P1-R1 verified ``S2SnapshotV2`` from an ``EXOGENOUS_S2_LIVE_V1`` cache document.

    Enforces:
      - ``0 <= available_ms <= fetched_ms <= updated_ms`` (legacy points missing ``fetched_ms``
        or violating provenance order are rejected fail-closed).
      - Strict causality on BOTH publication and acquisition: ``available_ms <= as_of_ms``
        AND ``fetched_ms <= as_of_ms`` (cached points available before cutoff but acquired
        after cutoff are excluded until ``as_of_ms >= fetched_ms``).
      - Deterministic freshness evaluation under ``max_staleness_ms`` (default ``120h``).
      - Zero Python ``float`` values anywhere in snapshot or status payload.
    """
    require_exact_int(as_of_ms, "as_of_ms", minimum=1)
    require_exact_int(max_staleness_ms, "max_staleness_ms", minimum=1)
    req_tuple = tuple(required_series)
    target_keys = tuple(dict.fromkeys((*req_tuple, *extra_series)))

    dropped_unverified: dict[str, int] = {k: 0 for k in target_keys}
    dropped_future: dict[str, int] = {k: 0 for k in target_keys}
    dropped_future_acquisition: dict[str, int] = {k: 0 for k in target_keys}
    source_errors: dict[str, str] = {}
    series_points: dict[str, tuple[S2SeriesPointV2, ...]] = {k: () for k in target_keys}

    valid_doc = (
        isinstance(cache_doc, Mapping)
        and cache_doc.get("schema_version") == EXOGENOUS_SCHEMA_VERSION
        and type(cache_doc.get("updated_ms")) is int
        and cache_doc["updated_ms"] >= 0
        and isinstance(cache_doc.get("series"), Mapping)
    )

    if valid_doc:
        assert cache_doc is not None
        updated_ms: int = cache_doc["updated_ms"]
        raw_series = cache_doc["series"]
        raw_status = cache_doc.get("source_status")
        status_map = raw_status if isinstance(raw_status, Mapping) else {}

        for key in target_keys:
            st = status_map.get(key)
            source_label = ""
            if isinstance(st, Mapping):
                raw_src = st.get("source")
                if type(raw_src) is str:
                    source_label = raw_src[:128]
                if st.get("ok") is False and st.get("error"):
                    source_errors[key] = str(st["error"])[:256]

            raw_pts = raw_series.get(key, ())
            if not isinstance(raw_pts, Sequence) or isinstance(raw_pts, (str, bytes)):
                continue

            by_avail: dict[int, S2SeriesPointV2] = {}
            for pt in raw_pts:
                if not isinstance(pt, Mapping):
                    dropped_unverified[key] += 1
                    continue
                avail = pt.get("available_ms")
                fetched = pt.get("fetched_ms")
                raw_val = pt.get("value")
                # Astra P1-R1 fail-closed provenance order check (rejects legacy missing fetched_ms).
                if (
                    type(avail) is not int
                    or type(fetched) is not int
                    or not (0 <= avail <= fetched <= updated_ms)
                ):
                    dropped_unverified[key] += 1
                    continue
                if avail > as_of_ms:
                    dropped_future[key] += 1
                    continue
                if fetched > as_of_ms:
                    dropped_future[key] += 1
                    dropped_future_acquisition[key] += 1
                    continue
                try:
                    val = parse_strict_decimal(raw_val, f"s2.{key}.value")
                except Exception:  # noqa: BLE001
                    dropped_unverified[key] += 1
                    continue
                assert val is not None
                by_avail[avail] = S2SeriesPointV2(
                    available_ms=avail,
                    fetched_ms=fetched,
                    updated_ms=updated_ms,
                    value=val,
                    source=source_label,
                )
            series_points[key] = tuple(by_avail[t] for t in sorted(by_avail))

    snapshot = S2SnapshotV2(
        as_of_ms=as_of_ms,
        series=series_points,
        max_staleness_ms=max_staleness_ms,
    )

    fresh_series: list[str] = []
    stale_series: list[str] = []
    unavailable_series: list[str] = []
    per_series_status: dict[str, str] = {}

    for key in req_tuple:
        latest = snapshot.latest_fresh(key, as_of_ms)
        if latest is not None:
            per_series_status[key] = "AVAILABLE"
            fresh_series.append(key)
        elif snapshot.series.get(key):
            per_series_status[key] = "STALE"
            stale_series.append(key)
        else:
            per_series_status[key] = "UNAVAILABLE"
            unavailable_series.append(key)

    status_summary: dict[str, Any] = {
        "as_of_ms": as_of_ms,
        "max_staleness_ms": max_staleness_ms,
        "cache_valid": bool(valid_doc),
        "all_required_fresh": len(fresh_series) == len(req_tuple),
        "fresh_series": fresh_series,
        "stale_series": stale_series,
        "unavailable_series": unavailable_series,
        "series_status": per_series_status,
        "dropped_unverified_counts": dropped_unverified,
        "dropped_future_counts": dropped_future,
        "dropped_future_acquisition_counts": dropped_future_acquisition,
        "source_errors": source_errors,
    }
    return snapshot, status_summary


class VenueRulesFilterBinder:
    """Live venue_rules_sync.py binding for exchangeInfo + optional leverageBracket resolution."""

    def __init__(
        self,
        *,
        symbols: Sequence[str] = SYMBOLS,
        ttl_ms: int = 900_000,
        snapshot_path: Path | None = None,
        leverage_brackets_payload: Any = None,
        leverage_brackets_path: Path | None = None,
        leverage_brackets_provider: Callable[[], Any] | None = None,
    ) -> None:
        self.symbols = parse_symbols(list(symbols))
        self.ttl_ms = require_exact_int(ttl_ms, "ttl_ms", minimum=1)
        self.snapshot_path = Path(snapshot_path) if snapshot_path is not None else None
        self._leverage_brackets_payload = leverage_brackets_payload
        self._leverage_brackets_path = (
            Path(leverage_brackets_path) if leverage_brackets_path is not None else None
        )
        self._leverage_brackets_provider = leverage_brackets_provider
        self._observed_ms: int | None = None
        self._snapshot: VenueRulesSnapshot | None = None
        self._snapshot_sha256: str | None = None

    @property
    def current_snapshot(self) -> VenueRulesSnapshot | None:
        return self._snapshot

    @property
    def current_snapshot_sha256(self) -> str | None:
        return self._snapshot_sha256

    def _resolve_leverage_brackets(self) -> Any:
        if self._leverage_brackets_provider is not None:
            return self._leverage_brackets_provider()
        if self._leverage_brackets_payload is not None:
            return self._leverage_brackets_payload
        if self._leverage_brackets_path is not None and self._leverage_brackets_path.is_file():
            return _loads_no_float(self._leverage_brackets_path.read_text(encoding="utf-8"))
        return None

    def refresh_from_exchange_info(
        self,
        exchange_info: Mapping[str, Any],
        *,
        observed_ms: int,
        leverage_brackets: Any = None,
        source_origin: str = "binance_usdm_public_exchange_info",
        term_basis: TermBasis = TermBasis.VERIFIED_EXCHANGE_SPEC,
    ) -> VenueRulesSnapshot:
        require_exact_int(observed_ms, "observed_ms", minimum=1)
        if not isinstance(exchange_info, Mapping) or not isinstance(exchange_info.get("symbols"), list):
            raise FilterResolutionError("INVALID_EXCHANGE_INFO_SCHEMA")

        # Require every active symbol to be present exactly once and in TRADING status.
        rows = exchange_info["symbols"]
        for sym in self.symbols:
            matches = [r for r in rows if isinstance(r, Mapping) and r.get("symbol") == sym]
            if len(matches) != 1 or matches[0].get("status") != "TRADING":
                raise FilterResolutionError(f"SYMBOL_NOT_TRADING:{sym}")

        brackets = self._resolve_leverage_brackets() if leverage_brackets is None else leverage_brackets
        snapshot = build_snapshot_from_payloads(
            exchange_info,
            leverage_brackets=brackets,
            symbols=self.symbols,
            snapshot_ms=observed_ms,
            source_origin=source_origin,
            term_basis=term_basis,
        )
        for sym in self.symbols:
            if sym not in snapshot.filters:
                raise FilterResolutionError(f"MISSING_SYMBOL_FILTER:{sym}")

        if self.snapshot_path is not None:
            sha = save_venue_rules_snapshot(snapshot, self.snapshot_path)
        else:
            sha = canonical_sha256(snapshot.as_dict())
        self._observed_ms = observed_ms
        self._snapshot = snapshot
        self._snapshot_sha256 = sha
        return snapshot

    def load_sealed_snapshot(
        self,
        path: Path,
        *,
        observed_ms: int | None = None,
    ) -> VenueRulesSnapshot:
        snapshot = load_venue_rules_snapshot(Path(path))
        for sym in self.symbols:
            if sym not in snapshot.filters:
                raise FilterResolutionError(f"MISSING_SYMBOL_FILTER:{sym}")
        self._observed_ms = snapshot.snapshot_ms if observed_ms is None else require_exact_int(
            observed_ms, "observed_ms", minimum=1
        )
        self._snapshot = snapshot
        self._snapshot_sha256 = canonical_sha256(snapshot.as_dict())
        return snapshot

    def _is_fresh(self, ts_ms: int) -> bool:
        return (
            self._observed_ms is not None
            and self._snapshot is not None
            and 0 <= ts_ms - self._observed_ms < self.ttl_ms
        )

    def resolve_filter(self, symbol: str, ts_ms: int) -> EffectiveFilterSpec | None:
        if not self._is_fresh(ts_ms):
            return None
        assert self._snapshot is not None
        return self._snapshot.filters.get(symbol)

    def resolve_margin_brackets(self, symbol: str, ts_ms: int) -> SymbolMarginBracketSpec | None:
        if not self._is_fresh(ts_ms):
            return None
        assert self._snapshot is not None
        return self._snapshot.margin_brackets.get(symbol)

    def filter_specs_map(self, ts_ms: int) -> dict[str, dict[str, Decimal]]:
        if not self._is_fresh(ts_ms):
            return {}
        assert self._snapshot is not None
        out: dict[str, dict[str, Decimal]] = {}
        for sym in self.symbols:
            spec = self._snapshot.filters.get(sym)
            if spec is not None:
                out[sym] = {
                    "tick_size": spec.tick_size,
                    "lot_step": spec.lot_step,
                    "min_qty": spec.min_qty,
                    "max_qty": spec.max_qty,
                    "min_notional": spec.min_notional,
                }
        return out

    def context_metadata(self, ts_ms: int) -> dict[str, Any] | None:
        if not self._is_fresh(ts_ms):
            return None
        assert self._snapshot is not None
        return {
            "schema_version": self._snapshot.schema_version,
            "snapshot_ms": self._snapshot.snapshot_ms,
            "snapshot_sha256": self._snapshot_sha256,
            "source_origin": self._snapshot.source_origin,
            "term_basis": self._snapshot.term_basis.value,
            "filter_symbols": sorted(self._snapshot.filters),
            "margin_bracket_symbols": sorted(self._snapshot.margin_brackets),
        }


class MarketFeedV2:
    """ABI-V4 live public market feed with SQLite 1440h rolling cache, S2, and venue rules."""

    def __init__(
        self,
        *,
        state_root: Path,
        symbols: Sequence[str] = SYMBOLS,
        warmup_hours: int = DEFAULT_WARMUP_HOURS,
        warmup_5m: int = DEFAULT_WARMUP_5M,
        include_4h: bool = False,
        warmup_4h: int = DEFAULT_WARMUP_4H,
        premium_interval: str = "5m",
        required_s2_series: Sequence[str] = REQUIRED_S2_SERIES_WAVE0,
        s2_max_staleness_ms: int = DEFAULT_S2_MAX_STALENESS_MS,
        strict_s2: bool = False,
        transport: httpx.BaseTransport | None = None,
        exogenous_transport: httpx.BaseTransport | None = None,
        exogenous_collector: S2ExogenousCollector | None = None,
        exogenous_cache_path: Path | None = None,
        exogenous_refresh_ms: int = ONE_HOUR_MS,
        leverage_brackets_path: Path | None = None,
        leverage_brackets_payload: Any = None,
        leverage_brackets_provider: Callable[[], Any] | None = None,
        venue_rules_snapshot_path: Path | None = None,
        proxy: str | None = None,
        refresh_ms: int = 900_000,
        clock: Callable[[], int] = now_ms,
        sampler: Callable[[], Sample] | None = None,
        timing_model=TIMING_MODEL,
        sleep: Callable[[float], None] = time.sleep,
        allow_holdout_warmup: bool = False,
        replay_dev_mode: bool = False,
        holdout_window_ms: tuple[int, int | None] = (HOLDOUT_START_MS, HOLDOUT_END_MS),
        page_limit: int = MAX_KLINES_PAGE_LIMIT,
        max_weight_per_minute: int = DEFAULT_MAX_WEIGHT_PER_MINUTE,
        inter_page_delay_sec: float = 0.0,
        cache_retention_buffer_hours: int = DEFAULT_RETENTION_BUFFER_HOURS,
    ) -> None:
        self.state_root = Path(state_root)
        self.state_root.mkdir(parents=True, exist_ok=True)
        self.symbols = parse_symbols(list(symbols))
        self.warmup_hours = require_exact_int(warmup_hours, "warmup_hours", minimum=1, maximum=10_000)
        self.warmup_5m = require_exact_int(warmup_5m, "warmup_5m", minimum=1, maximum=1500)
        self.include_4h = bool(include_4h)
        self.warmup_4h = require_exact_int(warmup_4h, "warmup_4h", minimum=1, maximum=1500)
        if premium_interval not in ("5m", "1h"):
            raise ValueError(f"UNSUPPORTED_PREMIUM_INTERVAL:{premium_interval}")
        self.premium_interval = premium_interval
        self.required_s2_series = tuple(required_s2_series)
        self.s2_max_staleness_ms = require_exact_int(
            s2_max_staleness_ms, "s2_max_staleness_ms", minimum=1
        )
        self.strict_s2 = bool(strict_s2)

        if sampler is not None:
            self._sampler = sampler
            self.clock = (lambda: sampler().wall_ms) if (clock is None or clock is now_ms) else clock
        elif clock is None or clock is now_ms:
            self._system_clock = SystemClock()
            self._sampler = self._system_clock.sample
            self.clock = now_ms
        else:
            self.clock = clock

            def _synthetic_sample() -> Sample:
                t = int(clock())
                return Sample(t, t)

            self._sampler = _synthetic_sample

        self.timing_model = timing_model
        self.sleep = sleep
        self.refresh_ms = require_exact_int(refresh_ms, "refresh_ms", minimum=1)
        self.refresh_at = 0
        self.proxy = validate_proxy_url(proxy)
        self.allow_holdout_warmup = bool(allow_holdout_warmup)
        self.replay_dev_mode = bool(replay_dev_mode)
        self.holdout_window_ms = holdout_window_ms
        self.page_limit = require_exact_int(
            page_limit, "page_limit", minimum=1, maximum=MAX_KLINES_PAGE_LIMIT
        )
        self.max_weight_per_minute = require_exact_int(
            max_weight_per_minute, "max_weight_per_minute", minimum=10
        )
        self.inter_page_delay_sec = float(inter_page_delay_sec)
        self.cache_retention_buffer_hours = require_exact_int(
            cache_retention_buffer_hours, "cache_retention_buffer_hours", minimum=0
        )

        self._venue_time: VenueTime | None = None
        self._last_mono_ms: int | None = None
        self._weight_ledger: deque[tuple[int, int]] = deque()
        self._cycle_requests = 0
        self._cycle_weight = 0
        self.last_sync_stats: SyncStatsV2 | None = None

        self.cache = HourlyFeatureCacheV2(self.state_root / FEATURE_CACHE_DB)
        self.venue_rules = VenueRulesFilterBinder(
            symbols=self.symbols,
            ttl_ms=self.refresh_ms,
            snapshot_path=venue_rules_snapshot_path,
            leverage_brackets_path=leverage_brackets_path,
            leverage_brackets_payload=leverage_brackets_payload,
            leverage_brackets_provider=leverage_brackets_provider,
        )

        if exogenous_collector is not None:
            self.exogenous_collector: S2ExogenousCollector | None = exogenous_collector
        elif exogenous_transport is not None:
            self.exogenous_collector = S2ExogenousCollector(
                self.state_root, transport=exogenous_transport
            )
        else:
            self.exogenous_collector = None

        self.exogenous_cache_path = (
            Path(exogenous_cache_path)
            if exogenous_cache_path is not None
            else (
                self.exogenous_collector.cache_path
                if self.exogenous_collector is not None
                else self.state_root / "exogenous" / "s2_cache.json"
            )
        )
        self.exogenous_refresh_ms = require_exact_int(
            exogenous_refresh_ms, "exogenous_refresh_ms", minimum=1
        )
        self._exogenous_refresh_at = 0

        client_kwargs: dict[str, Any] = {
            "base_url": f"https://{HOST}",
            "trust_env": False,
            "follow_redirects": False,
            "timeout": 10.0,
        }
        if transport is not None:
            client_kwargs["transport"] = transport
        elif self.proxy is not None:
            client_kwargs["proxy"] = self.proxy
        self.client = httpx.Client(**client_kwargs)

    def _sample(self) -> Sample:
        sample = self._sampler()
        require(
            isinstance(sample, Sample)
            and type(sample.wall_ms) is int
            and type(sample.mono_ms) is int,
            "INVALID_CLOCK_SAMPLE",
        )
        if self._last_mono_ms is not None:
            require(sample.mono_ms >= self._last_mono_ms, "MONOTONIC_CLOCK_REGRESSED")
        self._last_mono_ms = sample.mono_ms
        return sample

    def sync_venue_time(self) -> VenueTime:
        sent = self._sample()
        data = self._get(TIME)
        received = self._sample()
        if not isinstance(data, dict):
            raise TypeError("INVALID_VENUE_TIME_SCHEMA")
        fresh = VenueTime.bracket(sent, received, data.get("serverTime"), self.timing_model)
        if self._venue_time is not None:
            try:
                self._venue_time = self._venue_time.reconcile(fresh, self.timing_model)
            except SourceBlocked as exc:
                if exc.code in _REANCHOR_CLOCK_CODES:
                    self._venue_time = None
                raise
        else:
            self._venue_time = fresh
        return self._venue_time

    def venue_now(self, *, force_sync: bool = False) -> VenueTime:
        if force_sync or self._venue_time is None:
            return self.sync_venue_time()
        point = self._sample()
        try:
            check_elapsed(self._venue_time.anchor, point, self.timing_model)
            projected = self._venue_time.projected(point, self.timing_model)
            projected.check_width(self.timing_model)
            return projected
        except SourceBlocked as exc:
            if exc.code in _REANCHOR_CLOCK_CODES:
                self._venue_time = None
            raise

    def venue_clock_telemetry(
        self, vt: VenueTime | None = None
    ) -> tuple[int | None, int | None]:
        target = self._venue_time if vt is None else vt
        if target is None:
            return None, None
        midpoint_ms = (target.lower_ms + target.upper_ms) // 2
        return midpoint_ms - target.anchor.wall_ms, target.upper_ms - target.lower_ms

    def check_holdout_warmup_boundary(
        self,
        slot_ms: int,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
    ) -> None:
        """Fail closed before any network call if slot/warmup touches sealed S3 Holdout."""
        h_start, h_end = self.holdout_window_ms
        cutoff_1h = (slot_ms // ONE_HOUR_MS) * ONE_HOUR_MS
        windows: list[tuple[str, int, int]] = [
            ("1h", cutoff_1h - self.warmup_hours * ONE_HOUR_MS, cutoff_1h),
            ("5m_rv", cutoff_1h - self.warmup_hours * ONE_HOUR_MS - FIVE_MIN_MS, cutoff_1h),
            ("5m", slot_ms - self.warmup_5m * FIVE_MIN_MS, slot_ms),
        ]
        if self.include_4h:
            cutoff_4h = (slot_ms // FOUR_HOUR_MS) * FOUR_HOUR_MS
            windows.append(("4h", cutoff_4h - self.warmup_4h * FOUR_HOUR_MS, cutoff_4h))
        if start_ms is not None and end_ms is not None:
            windows.append(("explicit", start_ms, end_ms))

        if self.replay_dev_mode:
            # In DEV/replay mode, NEVER touch >= 2026-05-01 UTC under any flag.
            if slot_ms >= h_start:
                raise HoldoutWarmupLocked(f"DEV_REPLAY_HOLDOUT_LOCKED:slot:{slot_ms}")
            for label, w_start, w_end in windows:
                if w_end > h_start or w_start >= h_start:
                    raise HoldoutWarmupLocked(
                        f"DEV_REPLAY_HOLDOUT_LOCKED:{label}:{w_start}:{w_end}"
                    )
            return

        if self.allow_holdout_warmup:
            return

        for label, w_start, w_end in windows:
            if h_end is None:
                if w_end > h_start or slot_ms >= h_start:
                    raise HoldoutWarmupLocked(
                        f"PILOT_HOLDOUT_WARMUP_LOCKED:{label}:{w_start}:{w_end}"
                    )
            else:
                if (w_start < h_end and w_end > h_start) or (h_start <= slot_ms < h_end):
                    raise HoldoutWarmupLocked(
                        f"PILOT_HOLDOUT_WARMUP_LOCKED:{label}:{w_start}:{w_end}"
                    )

    def _charge_weight(self, weight: int) -> None:
        if weight > self.max_weight_per_minute:
            raise SourceBlocked("REQUEST_WEIGHT_EXCEEDS_BUDGET", str(weight))
        now = self.clock()
        window_floor = now - 60_000
        while self._weight_ledger and self._weight_ledger[0][0] <= window_floor:
            self._weight_ledger.popleft()
        used = sum(w for _, w in self._weight_ledger)
        if used + weight > self.max_weight_per_minute and self._weight_ledger:
            wait_ms = max(1, (self._weight_ledger[0][0] + 60_000) - now)
            self.sleep(wait_ms / 1000.0)
            now = self.clock()
            window_floor = now - 60_000
            while self._weight_ledger and self._weight_ledger[0][0] <= window_floor:
                self._weight_ledger.popleft()
        self._weight_ledger.append((now, weight))
        self._cycle_requests += 1
        self._cycle_weight += weight

    def _get(self, route: str, **params: Any) -> Any:
        if route not in V2_PUBLIC_ROUTES:
            raise ValueError("FORBIDDEN_MARKET_FEED_ROUTE")
        weight, _wire = Request(route, params).validate(funding_debit=1, symbols=self.symbols)
        self._charge_weight(weight)
        for attempt in range(3):
            try:
                reply = self.client.get(route, params=params)
                reply.raise_for_status()
                return _loads_no_float(reply.text)
            except (httpx.TransportError, httpx.HTTPStatusError, ValueError) as exc:
                if isinstance(exc, SourceBlocked):
                    raise
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                    if status < 500 and status != 429:
                        raise
                if attempt == 2:
                    raise
                self.sleep(2**attempt)

    def ensure_filters(self) -> VenueRulesSnapshot:
        """Refresh and bind verified exchangeInfo (+ optional leverageBracket) rules."""
        now = self.clock()
        if now >= self.refresh_at or self.venue_rules.current_snapshot is None:
            try:
                data = self._get(INSTRUMENTS)
                observed = self.clock()
                snapshot = self.venue_rules.refresh_from_exchange_info(
                    data, observed_ms=observed
                )
                self.refresh_at = observed + self.refresh_ms
                return snapshot
            except (httpx.HTTPError, FilterResolutionError, ValueError, TypeError) as exc:
                raise StaleFilters("PILOT_EXCHANGE_INFO_UNAVAILABLE") from exc
        if any(self.resolve_filter(sym, 0) is None for sym in self.symbols):
            raise StaleFilters("PILOT_EXCHANGE_INFO_UNVERIFIED")
        assert self.venue_rules.current_snapshot is not None
        return self.venue_rules.current_snapshot

    def resolve_filter(self, symbol: str, _slot_ms: int = 0) -> EffectiveFilterSpec | None:
        return self.venue_rules.resolve_filter(symbol, self.clock())

    def resolve_margin_brackets(
        self, symbol: str, _slot_ms: int = 0
    ) -> SymbolMarginBracketSpec | None:
        return self.venue_rules.resolve_margin_brackets(symbol, self.clock())

    def _fetch_paginated_klines(
        self,
        route: str,
        *,
        symbol: str,
        interval: str,
        start_open_ms: int,
        last_open_ms: int,
    ) -> list[Any]:
        width = INTERVALS[interval]
        pages = paginate_kline_windows(
            start_open_ms, last_open_ms, width_ms=width, page_limit=self.page_limit
        )
        rows: list[Any] = []
        for idx, (p_start, p_end, limit) in enumerate(pages):
            if idx > 0 and self.inter_page_delay_sec > 0:
                self.sleep(self.inter_page_delay_sec)
            batch = self._get(
                route,
                symbol=symbol,
                interval=interval,
                startTime=p_start,
                endTime=p_end,
                limit=limit,
            )
            if not isinstance(batch, list):
                raise TypeError(f"INVALID_KLINES_RESPONSE:{route}")
            rows.extend(batch)
        return rows

    def _backfill_hourly_range(
        self,
        symbol: str,
        *,
        range_start_open_ms: int,
        range_last_open_ms: int,
        cutoff_1h: int,
    ) -> list[HourlyFeatureBarV2]:
        range_end_ms = range_last_open_ms + ONE_HOUR_MS

        # 1. Fetch completed 1h perp klines (full Binance 12-col rows).
        raw_1h = self._fetch_paginated_klines(
            KLINES,
            symbol=symbol,
            interval="1h",
            start_open_ms=range_start_open_ms,
            last_open_ms=range_last_open_ms,
        )
        parsed_1h: dict[int, dict[str, Any]] = {}
        for row in raw_1h:
            parsed = parse_binance_kline_row(row, width_ms=ONE_HOUR_MS, cutoff_ms=cutoff_1h)
            if parsed is not None:
                parsed_1h[parsed["open_ms"]] = parsed

        # 2. Fetch completed 5m perp klines including the immediately preceding 5m anchor bar.
        raw_5m = self._fetch_paginated_klines(
            KLINES,
            symbol=symbol,
            interval="5m",
            start_open_ms=range_start_open_ms - FIVE_MIN_MS,
            last_open_ms=range_end_ms - FIVE_MIN_MS,
        )
        by_hour_5m: dict[int, list[dict[str, Any]]] = {}
        close_by_open_5m: dict[int, Decimal] = {}
        for row in raw_5m:
            parsed = parse_binance_kline_row(row, width_ms=FIVE_MIN_MS, cutoff_ms=cutoff_1h)
            if parsed is None:
                continue
            o_ms = parsed["open_ms"]
            close_by_open_5m[o_ms] = parsed["close"]
            if range_start_open_ms <= o_ms < range_end_ms:
                hour_bucket = (o_ms // ONE_HOUR_MS) * ONE_HOUR_MS
                by_hour_5m.setdefault(hour_bucket, []).append(parsed)

        # 3. Fetch completed premiumIndexKlines (5m mean for exact studio_ref_panel_v2 parity, or 1h).
        prem_width = INTERVALS[self.premium_interval]
        prem_last_open = (
            range_end_ms - prem_width if self.premium_interval == "5m" else range_last_open_ms
        )
        raw_prem = self._fetch_paginated_klines(
            PREMIUM_KLINES,
            symbol=symbol,
            interval=self.premium_interval,
            start_open_ms=range_start_open_ms,
            last_open_ms=prem_last_open,
        )
        by_hour_prem: dict[int, list[tuple[int, int, Decimal]]] = {}
        for row in raw_prem:
            parsed_p = parse_binance_premium_kline_row(
                row, width_ms=prem_width, cutoff_ms=cutoff_1h
            )
            if parsed_p is None:
                continue
            o_ms = parsed_p[0]
            if range_start_open_ms <= o_ms < range_end_ms:
                hour_bucket = (o_ms // ONE_HOUR_MS) * ONE_HOUR_MS
                by_hour_prem.setdefault(hour_bucket, []).append(parsed_p)

        # 4. Assemble contiguous pure-Decimal HourlyFeatureBarV2 rows.
        assembled: list[HourlyFeatureBarV2] = []
        for h_open in range(range_start_open_ms, range_end_ms, ONE_HOUR_MS):
            h_end = h_open + ONE_HOUR_MS
            base = parsed_1h.get(h_open)
            if base is None:
                raise FeedGap(f"MISSING_1H_BAR:{symbol}:{h_open}")
            hour_5m = by_hour_5m.get(h_open, ())
            prev_5m_close = close_by_open_5m.get(h_open - FIVE_MIN_MS)
            rv_5m, up_rv_5m, dn_rv_5m = compute_hourly_rv_semivariance(
                hour_5m,
                hour_open_ms=h_open,
                hour_end_ms=h_end,
                prev_5m_close=prev_5m_close,
                require_complete=True,
            )
            gk_5m = compute_hourly_gk_variance(
                hour_5m,
                hour_open_ms=h_open,
                hour_end_ms=h_end,
                require_complete=True,
            )
            gk_5m_str = format_canonical_decimal(gk_5m)
            assert gk_5m_str is not None
            prem_mean = compute_hourly_prem_mean(
                by_hour_prem.get(h_open, ()),
                hour_open_ms=h_open,
                hour_end_ms=h_end,
                interval=self.premium_interval,
                require_complete=True,
            )
            assembled.append(
                HourlyFeatureBarV2(
                    open_ms=h_open,
                    end_ms=h_end,
                    open=base["open"],
                    high=base["high"],
                    low=base["low"],
                    close=base["close"],
                    volume=base["volume"],
                    quote_volume=base["quote_volume"],
                    taker_buy_volume=base["taker_buy_volume"],
                    taker_sell_volume=base["taker_sell_volume"],
                    rv_5m=rv_5m,
                    up_rv_5m=up_rv_5m,
                    dn_rv_5m=dn_rv_5m,
                    prem_mean=prem_mean,
                    tradable=True,
                    source={
                        "finality": "COMPLETE",
                        "venue": HOST,
                        "premium_interval": self.premium_interval,
                        "gk_5m": gk_5m_str,
                    },
                )
            )
        return assembled

    def warmup_hourly_features(self, slot_ms: int) -> dict[str, tuple[HourlyFeatureBarV2, ...]]:
        """Load or paginated-backfill ``warmup_hours`` completed 1h feature bars for all symbols."""
        cutoff_1h = (slot_ms // ONE_HOUR_MS) * ONE_HOUR_MS
        start_1h = cutoff_1h - self.warmup_hours * ONE_HOUR_MS
        self.check_holdout_warmup_boundary(slot_ms, start_ms=start_1h - FIVE_MIN_MS, end_ms=cutoff_1h)

        t_start = time.monotonic()
        self._cycle_requests = 0
        self._cycle_weight = 0
        cache_hits = 0
        backfilled_hours = 0
        result: dict[str, tuple[HourlyFeatureBarV2, ...]] = {}

        for sym in self.symbols:
            fast = self.cache.load_contiguous_window(
                sym, cutoff_1h, self.warmup_hours, require_features=True
            )
            if fast is not None:
                cache_hits += 1
                result[sym] = fast
                continue

            missing = self.cache.missing_hour_ranges(
                sym, start_1h, cutoff_1h, require_features=True
            )
            for span_start, span_last in missing:
                bars = self._backfill_hourly_range(
                    sym,
                    range_start_open_ms=span_start,
                    range_last_open_ms=span_last,
                    cutoff_1h=cutoff_1h,
                )
                self.cache.upsert_bars(sym, bars)
                backfilled_hours += len(bars)

            prune_floor = max(0, start_1h - self.cache_retention_buffer_hours * ONE_HOUR_MS)
            if prune_floor > 0:
                self.cache.prune_before(sym, prune_floor)

            reloaded = self.cache.load_contiguous_window(
                sym, cutoff_1h, self.warmup_hours, require_features=True
            )
            if reloaded is None:
                raise FeedGap(f"POST_BACKFILL_CACHE_INCOMPLETE:{sym}:{cutoff_1h}")
            result[sym] = reloaded

        elapsed_ms = int((time.monotonic() - t_start) * 1000)
        self.last_sync_stats = SyncStatsV2(
            requests_made=self._cycle_requests,
            weight_used=self._cycle_weight,
            cache_hits=cache_hits,
            backfilled_hours=backfilled_hours,
            elapsed_ms=elapsed_ms,
        )
        return result

    def completed_bars(self, symbol: str, interval: str, slot_ms: int) -> tuple[BarV2, ...]:
        """Fetch completed raw OHLCV BarV2 sequence for auxiliary frames (5m / 4h)."""
        width = INTERVALS[interval]
        limit = self.warmup_5m if interval == "5m" else self.warmup_4h
        cutoff = (slot_ms // width) * width
        start = cutoff - limit * width
        self.check_holdout_warmup_boundary(slot_ms, start_ms=start, end_ms=cutoff)
        raw_rows = self._fetch_paginated_klines(
            KLINES,
            symbol=symbol,
            interval=interval,
            start_open_ms=start,
            last_open_ms=cutoff - width,
        )
        bars: list[BarV2] = []
        for row in raw_rows:
            parsed = parse_binance_kline_row(row, width_ms=width, cutoff_ms=cutoff)
            if parsed is None:
                continue
            if parsed["open_ms"] != start + len(bars) * width:
                raise FeedGap(f"KLINE_GAP:{symbol}:{interval}")
            bars.append(
                BarV2(
                    parsed["open_ms"],
                    parsed["end_ms"],
                    parsed["open"],
                    parsed["high"],
                    parsed["low"],
                    parsed["close"],
                    parsed["volume"],
                    source={"finality": "COMPLETE", "venue": HOST},
                )
            )
        if len(bars) != limit:
            raise FeedGap(f"KLINE_GAP:{symbol}:{interval}")
        return tuple(bars)

    def _settlements(self, symbol: str, slot_ms: int):
        rows = self._get(
            FUNDING,
            symbol=symbol,
            startTime=slot_ms - FIVE_MIN_MS + 1,
            endTime=slot_ms,
            limit=2,
        )
        if not isinstance(rows, list) or len(rows) > 1:
            raise ValueError("INVALID_SETTLED_FUNDING")
        for row in rows:
            settled = row["fundingTime"]
            if (
                type(settled) is not int
                or not slot_ms - FIVE_MIN_MS < settled <= slot_ms
                or row["symbol"] != symbol
            ):
                raise ValueError("INVALID_SETTLED_FUNDING")
            yield (
                settled,
                symbol,
                _parse_binance_decimal(row["fundingRate"], "funding_rate"),
                _parse_binance_decimal(row["markPrice"], "funding_mark", positive=True),
            )

    def load_s2_snapshot(
        self,
        as_of_ms: int,
        *,
        refresh_if_due: bool = True,
    ) -> tuple[S2SnapshotV2, dict[str, Any]]:
        """Load (and optionally refresh) P1-R1 verified S2SnapshotV2 at ``as_of_ms``."""
        cache_doc: Mapping[str, Any] | None = None
        if refresh_if_due and self.exogenous_collector is not None:
            now = self.clock()
            if now >= self._exogenous_refresh_at:
                try:
                    # Live poll right after bar close ([as_of_ms, as_of_ms + FIVE_MIN_MS))
                    # binds collection watermark to as_of_ms so points already closed by
                    # as_of_ms satisfy available_ms <= fetched_ms <= as_of_ms without
                    # admitting (as_of_ms, now] releases. Any later replay wall clock stamps
                    # true acquisition time `now`, so late acquisitions fail closed at as_of_ms.
                    collect_ms = as_of_ms if as_of_ms <= now < as_of_ms + FIVE_MIN_MS else now
                    cache_doc = self.exogenous_collector.collect_once(now_ms=collect_ms)
                    self._exogenous_refresh_at = now + self.exogenous_refresh_ms
                except Exception:  # noqa: BLE001 - fail closed via empty/cached snapshot below
                    cache_doc = None
        if cache_doc is None and self.exogenous_cache_path.is_file():
            try:
                cache_doc = load_exogenous_cache(self.exogenous_cache_path)
            except (OSError, ValueError, TypeError):
                cache_doc = None

        snapshot, status = build_s2_snapshot_from_cache(
            cache_doc,
            as_of_ms=as_of_ms,
            required_series=self.required_s2_series,
            max_staleness_ms=self.s2_max_staleness_ms,
        )
        if self.strict_s2 and not status["all_required_fresh"]:
            missing = status["unavailable_series"] + status["stale_series"]
            raise S2UnavailableError(f"S2_REQUIRED_SERIES_UNAVAILABLE:{','.join(missing)}")
        return snapshot, status

    def build_slot(
        self,
        slot_ms: int,
        *,
        latest: bool = True,
        venue_time: VenueTime | None = None,
        evidence_lane: str = "PUBLIC_FEED",
        include_5m: bool = True,
        fetch_funding: bool = True,
        refresh_exogenous: bool = True,
    ) -> tuple[CrossAssetFrameV2, dict[str, Decimal], tuple[Any, ...]]:
        """Build a causal, pure-Decimal ABI-V4 CrossAssetFrameV2 for ``slot_ms``."""
        vt = self.venue_now() if venue_time is None else venue_time
        if type(slot_ms) is not int or slot_ms % FIVE_MIN_MS != 0 or slot_ms > vt.lower_ms:
            raise ValueError("INVALID_PILOT_SLOT")
        # Fail closed on Holdout boundary BEFORE any network request.
        self.check_holdout_warmup_boundary(slot_ms)

        hourly_by_sym = self.warmup_hourly_features(slot_ms)
        bars: dict[str, dict[str, tuple[Any, ...]]] = {}
        availability_mask: dict[str, dict[str, bool]] = {}
        marks: dict[str, Decimal] = {}

        for sym in self.symbols:
            sym_frames: dict[str, tuple[Any, ...]] = {"1h": hourly_by_sym[sym]}
            sym_mask: dict[str, bool] = {"1h": True}
            if include_5m:
                bars_5m = self.completed_bars(sym, "5m", slot_ms)
                sym_frames["5m"] = bars_5m
                sym_mask["5m"] = True
                marks[sym] = bars_5m[-1].close
            else:
                marks[sym] = hourly_by_sym[sym][-1].close
            if self.include_4h:
                sym_frames["4h"] = self.completed_bars(sym, "4h", slot_ms)
                sym_mask["4h"] = True
            bars[sym] = sym_frames
            availability_mask[sym] = sym_mask

        funding = (
            tuple(sorted(row for sym in self.symbols for row in self._settlements(sym, slot_ms)))
            if fetch_funding
            else ()
        )

        if latest and vt.upper_ms < slot_ms + FIVE_MIN_MS:
            for sym in self.symbols:
                row = self._get(MARK, symbol=sym)
                mark_vt = self.venue_now()
                stamp = row["time"]
                if (
                    row["symbol"] != sym
                    or type(stamp) is not int
                    or not slot_ms - FIVE_MIN_MS < stamp < slot_ms + FIVE_MIN_MS
                    or stamp > mark_vt.upper_ms
                ):
                    raise ValueError("INVALID_PILOT_MARK_TIME")
                marks[sym] = _parse_binance_decimal(row["markPrice"], "mark", positive=True)

        s2_snapshot, s2_status = self.load_s2_snapshot(
            slot_ms, refresh_if_due=refresh_exogenous
        )
        s2_payload = s2_snapshot.to_context_payload()

        context: dict[str, Any] = {
            EXOGENOUS_S2_CONTEXT_KEY: s2_payload,
            "exogenous_s2_status": s2_status,
        }
        rules_meta = self.venue_rules.context_metadata(self.clock())
        if rules_meta is not None:
            context["venue_rules"] = rules_meta

        publication_payload = {
            "bars": {
                sym: {
                    frame_name: [
                        (
                            {**bar.to_canonical_dict(), "gk_5m": bar.source["gk_5m"]}
                            if isinstance(bar, HourlyFeatureBarV2) and "gk_5m" in bar.source
                            else bar.to_canonical_dict()
                        )
                        for bar in seq
                    ]
                    for frame_name, seq in sorted(frame_map.items())
                }
                for sym, frame_map in sorted(bars.items())
            },
            EXOGENOUS_S2_CONTEXT_KEY: s2_payload,
        }
        publication = canonical_sha256(publication_payload)
        frame = CrossAssetFrameV2(
            generation_id=publication,
            cycle_ms=slot_ms,
            bar_cutoff_ms=slot_ms,
            symbols=self.symbols,
            evidence_lane=evidence_lane,
            source_origin=HOST,
            source_publication_sha256=publication,
            bars=bars,
            availability_mask=availability_mask,
            context=context,
        )
        return frame, marks, funding
