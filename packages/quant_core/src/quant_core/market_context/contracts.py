"""Pure contracts, data types, constants, and validation for MarketContextV1.

Strictly stdlib-only. Zero I/O, zero wall-clock access, zero runtime dependency
on quant_research, quant_transport, quant_agent_bridge, rolling_cache, or B2.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext
from functools import wraps
from types import MappingProxyType
from typing import Any, Literal, ParamSpec, Protocol, TypedDict, TypeVar, runtime_checkable

SCHEMA_VERSION = "QUANT_MARKET_CONTEXT_V1"
ALGORITHM_VERSION = "S6.1"
VP_VERSION = "ROLLING_VP_FIXED_POINT_V1"
ATR_EXTENSION_SCHEMA = "QUANT_CAUSAL_ATR_EXT_V1"
ATR_FRAMES: tuple[str, ...] = ("1h", "4h")
ATR_PERIOD = 14
ATR_MIN_BARS = ATR_PERIOD + 1
ATR_UNIT = "QUOTE_PRICE_USDT"

COMPRESSION_PROXY_ID = "flow_var_5m_pop48_z288_v1"
COMPRESSION_STAGE7_DISTINCTION = (
    "Adapted S6 proxy flow_var_5m_pop48_z288_v1 (5m taker imbalance, 48-bar population "
    "variance, strictly prior 288-observation population z-score clamped to [-5, 5]); "
    "distinct from Stage 7 S7-ES-02 (flow_logvar_1h_samp144_pct30d_v1) and not a "
    "source-paper replication."
)

SYMBOLS: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "HYPEUSDT", "LINKUSDT")
_SYMBOL = re.compile(r"[A-Z0-9]{2,20}USDT")
SYMBOL_BASE_ASSET: MappingProxyType[str, str] = MappingProxyType(
    {"BTCUSDT": "BTC", "ETHUSDT": "ETH", "SOLUSDT": "SOL", "HYPEUSDT": "HYPE", "LINKUSDT": "LINK"}
)
NAMESPACES: tuple[str, ...] = ("LIVE_PUBLIC", "RESEARCH_OFFLINE")
BASES: tuple[str, ...] = ("DURABLE_PUBLICATION", "ARCHIVE_FINAL_BAR", "SYNTHETIC")
OI_UNITS: tuple[str, ...] = ("BASE", "CONTRACT", "UNKNOWN")

MINUTE_MS = 60_000
HOUR_MS = 60 * MINUTE_MS
DAY_MS = 24 * HOUR_MS

FRAMES_MS: MappingProxyType[str, int] = MappingProxyType(
    {
        "5m": 5 * MINUTE_MS,
        "15m": 15 * MINUTE_MS,
        "1h": HOUR_MS,
        "4h": 4 * HOUR_MS,
        "1d": DAY_MS,
    }
)
FRAME_ORDER: tuple[str, ...] = ("5m", "15m", "1h", "4h", "1d")
RETAINED_COUNTS: MappingProxyType[str, int] = MappingProxyType(
    {"5m": 4032, "15m": 96, "1h": 168, "4h": 90, "1d": 45}
)
FEATURE_ORDER: tuple[str, ...] = (
    "regime",
    "vp7",
    "vp14",
    "pools",
    "flow",
    "activity",
    "compression",
    "oi",
    "funding",
)

OI_LAGS_MS: tuple[int, int] = (300_000, 900_000)
OI_WINDOW_MS = HOUR_MS
FUNDING_MAX_AGE_MS = 90_000_000
MAX_TIMESTAMP_MS = 9_223_372_036_854_775_807

ZERO = Decimal(0)
ONE = Decimal(1)

DIGEST_RE = re.compile(r"[0-9a-f]{64}\Z")

_P = ParamSpec("_P")
_R = TypeVar("_R")


class _DomainError(ValueError):
    """Internal domain-math error carrying an underlying reason string.

    Inherits from ``ValueError`` with message ``"INVALID_INPUT"`` so direct callers
    receive ``ValueError("INVALID_INPUT")`` while ``build_market_context`` can
    map the underlying ``reason`` to the affected feature block.
    """

    def __init__(self, reason: str) -> None:
        super().__init__("INVALID_INPUT")
        self.reason = reason


def exact(fn: Callable[_P, _R]) -> Callable[_P, _R]:
    """Run calculation under isolated prec=40, ROUND_HALF_EVEN with clean flags."""

    @wraps(fn)
    def wrapped(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        with localcontext(Context(prec=40, rounding=ROUND_HALF_EVEN)) as ctx:
            ctx.clear_flags()
            return fn(*args, **kwargs)

    return wrapped


def require_int(value: Any, *, minimum: int | None = None, maximum: int | None = None) -> int:
    """Validate exact int (rejecting bool) within optional inclusive bounds."""
    if type(value) is not int:
        raise ValueError("INVALID_INPUT")
    if minimum is not None and value < minimum:
        raise ValueError("INVALID_INPUT")
    if maximum is not None and value > maximum:
        raise ValueError("INVALID_INPUT")
    return value


def require_timestamp(value: Any) -> int:
    """Validate non-negative signed-64-bit epoch milliseconds."""
    return require_int(value, minimum=0, maximum=MAX_TIMESTAMP_MS)


def require_decimal(value: Any, *, allow_none: bool = False) -> Decimal | None:
    """Validate finite Decimal (rejecting binary floats, ints, NaN, and Infinity)."""
    if value is None:
        if allow_none:
            return None
        raise ValueError("INVALID_INPUT")
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("INVALID_INPUT")
    return value


def require_digest(value: Any) -> str:
    """Validate lowercase 64-hex SHA-256 digest."""
    if not isinstance(value, str) or not DIGEST_RE.fullmatch(value):
        raise ValueError("INVALID_INPUT")
    return value


def format_decimal(value: Decimal) -> str:
    """Serialize finite Decimal in fixed-point form preserving scale."""
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("INVALID_INPUT")
    return format(value, "f")


def canonical_json(value: Any) -> str:
    """Encode JSON-ready value to deterministic canonical UTF-8 JSON text."""
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


@runtime_checkable
class OhlcvBar(Protocol):
    """Read-only structural protocol for normalized OHLCV kline bars."""

    @property
    def symbol(self) -> str: ...

    @property
    def frame(self) -> str: ...

    @property
    def open_ms(self) -> int: ...

    @property
    def close_ms(self) -> int: ...

    @property
    def available_ms(self) -> int: ...

    @property
    def open(self) -> Decimal: ...

    @property
    def high(self) -> Decimal: ...

    @property
    def low(self) -> Decimal: ...

    @property
    def close(self) -> Decimal: ...

    @property
    def volume(self) -> Decimal: ...

    @property
    def quote_volume(self) -> Decimal | None: ...

    @property
    def trade_count(self) -> int | None: ...

    @property
    def taker_buy_volume(self) -> Decimal | None: ...

    @property
    def taker_buy_quote_volume(self) -> Decimal | None: ...


@dataclass(frozen=True, slots=True)
class OiPoint:
    """Immutable open-interest observation with explicit unit-certificate metadata."""

    symbol: str
    event_ms: int
    available_ms: int
    receipt_ms: int | None = None
    quantity: Decimal | None = None
    notional: Decimal | None = None
    unit: str = "UNKNOWN"
    base_asset: str | None = None
    base_per_contract: Decimal | None = None
    unit_evidence_sha: str | None = None
    unit_available_ms: int | None = None


@dataclass(frozen=True, slots=True)
class FundingPoint:
    """Immutable settled funding-rate observation."""

    symbol: str
    event_ms: int
    available_ms: int
    receipt_ms: int | None
    rate: Decimal


@dataclass(frozen=True, slots=True)
class VpResult:
    """Exact fixed-point rolling volume profile result mirroring RC2 RollingVpResult."""

    status: str
    poc: Decimal | None = None
    val: Decimal | None = None
    vah: Decimal | None = None
    total_volume: Decimal | None = None
    vwap: Decimal | None = None
    bin_count: int = 0
    vp_position: str | None = None
    bin_width: Decimal | None = None


FeatureStatus = Literal[
    "OK",
    "FEATURE_WARMUP",
    "DATA_GAP",
    "ZERO_VOLUME_WINDOW",
    "POC_AMBIGUOUS",
    "DATA_UNAVAILABLE",
    "INVALID_INPUT",
    "STALE",
]
OiMaskStatus = Literal[
    "OK",
    "MISSING",
    "GAP",
    "NOT_VISIBLE",
    "STALE",
    "UNIT_UNKNOWN",
    "VOLUME_VIOLATION",
    "INVALID_INPUT",
]


class CoverageV1(TypedDict):
    expected: int
    observed: int
    watermark_ms: int | None
    reason: str


CandleCompletenessMap = TypedDict(
    "CandleCompletenessMap",
    {
        "5m": CoverageV1,
        "15m": CoverageV1,
        "1h": CoverageV1,
        "4h": CoverageV1,
        "1d": CoverageV1,
    },
)


class RegimeValuesV1(TypedDict):
    regime_1d_4h: str


class VpValuesV1(TypedDict):
    window_bars_5m: int
    bin_width: str
    poc: str
    val: str
    vah: str
    vwap: str
    total_volume: str
    bin_count: int
    vp_position: Literal["AT_POC", "ABOVE_VAH", "BELOW_VAL", "UPPER_VA", "LOWER_VA"]


class PoolLevelV1(TypedDict):
    frame: Literal["1h", "4h"]
    pool_kind: Literal["EQH", "EQL", "SWING_PIVOT"]
    level_price: str
    touch_count: int
    distance_bps: str
    distance_atr: str


class PoolsValuesV1(TypedDict):
    nearest_buy_side: list[PoolLevelV1]
    nearest_sell_side: list[PoolLevelV1]


class FlowValuesV1(TypedDict):
    cvd_24h_ratio: str
    latest_1h_delta_ratio: str
    latest_1h_sfp_side: Literal["LONG", "SHORT"] | None
    latest_1h_sfp_status: str
    latest_1h_absorption_ratio: str | None
    latest_1h_cvd_divergence_D: str | None


class ActivityValuesV1(TypedDict):
    signed: str
    absolute: str


class CompressionValuesV1(TypedDict):
    variance: str
    z: str


class OiMaskV1(TypedDict):
    lag_ms: int
    status: OiMaskStatus
    start_ms: int
    end_ms: int
    receipt_ms: int | None
    available_ms: int | None
    age_ms: int | None
    base_asset: Literal["BTC", "ETH", "SOL", "HYPE", "LINK"] | None
    delta_base: str | None


class OiValuesV1(TypedDict):
    lag5: OiMaskV1
    lag15: OiMaskV1


class FundingValuesV1(TypedDict):
    rate: str
    age_ms: int


class RegimeBlockV1(TypedDict):
    status: FeatureStatus
    reason: str
    event_ms: int
    available_ms: int | None
    basis: Literal["ESTIMATED_OHLCV_PROXY"]
    values: RegimeValuesV1 | None


class VpBlockV1(TypedDict):
    status: FeatureStatus
    reason: str
    event_ms: int
    available_ms: int | None
    basis: Literal["ESTIMATED_OHLCV_PROXY"]
    values: VpValuesV1 | None


class PoolsBlockV1(TypedDict):
    status: FeatureStatus
    reason: str
    event_ms: int
    available_ms: int | None
    basis: Literal["ESTIMATED_OHLCV_PROXY"]
    values: PoolsValuesV1 | None


class FlowBlockV1(TypedDict):
    status: FeatureStatus
    reason: str
    event_ms: int
    available_ms: int | None
    basis: Literal["ESTIMATED_OHLCV_TAKER_PROXY"]
    values: FlowValuesV1 | None


class ActivityBlockV1(TypedDict):
    status: FeatureStatus
    reason: str
    event_ms: int
    available_ms: int | None
    basis: Literal["ESTIMATED_OHLCV_TAKER_PROXY"]
    values: ActivityValuesV1 | None


class CompressionBlockV1(TypedDict):
    status: FeatureStatus
    reason: str
    event_ms: int
    available_ms: int | None
    basis: Literal["ESTIMATED_OHLCV_TAKER_PROXY"]
    values: CompressionValuesV1 | None


class OiBlockV1(TypedDict):
    status: Literal["OK", "DATA_UNAVAILABLE"]
    reason: str
    event_ms: int
    available_ms: int | None
    basis: Literal["EXCHANGE_REPORTED_AGGREGATE"]
    values: OiValuesV1


class FundingBlockV1(TypedDict):
    status: FeatureStatus
    reason: str
    event_ms: int
    available_ms: int | None
    basis: Literal["EXCHANGE_REPORTED_AGGREGATE"]
    values: FundingValuesV1 | None


class FeaturesV1(TypedDict):
    regime: RegimeBlockV1
    vp7: VpBlockV1
    vp14: VpBlockV1
    pools: PoolsBlockV1
    flow: FlowBlockV1
    activity: ActivityBlockV1
    compression: CompressionBlockV1
    oi: OiBlockV1
    funding: FundingBlockV1


class MarketContextV1(TypedDict):
    schema_version: Literal["QUANT_MARKET_CONTEXT_V1"]
    algorithm_version: Literal["S6.1"]
    symbol: str
    namespace: Literal["LIVE_PUBLIC", "RESEARCH_OFFLINE"]
    basis: Literal["DURABLE_PUBLICATION", "ARCHIVE_FINAL_BAR", "SYNTHETIC"]
    as_of_ms: int
    end_ms: int
    available_at_ms: int | None
    source_sha: str
    generation: int
    context_status: Literal["OK", "PARTIAL", "UNAVAILABLE"]
    context_reason: str
    descriptive_only: Literal[True]
    candle_completeness: CandleCompletenessMap
    features: FeaturesV1


class AtrFrameValueV1(TypedDict):
    status: FeatureStatus
    reason: str
    frame: Literal["1h", "4h"]
    period: Literal[14]
    unit: Literal["QUOTE_PRICE_USDT"]
    event_ms: int
    available_ms: int | None
    basis: Literal["ESTIMATED_OHLCV_PROXY"]
    bar_count: int
    value: str | None


AtrFramesMap = TypedDict(
    "AtrFramesMap",
    {
        "1h": AtrFrameValueV1,
        "4h": AtrFrameValueV1,
    },
)


class CausalAtrExtensionV1(TypedDict):
    schema: Literal["QUANT_CAUSAL_ATR_EXT_V1"]
    symbol: str
    namespace: Literal["LIVE_PUBLIC", "RESEARCH_OFFLINE"]
    basis: Literal["DURABLE_PUBLICATION", "ARCHIVE_FINAL_BAR", "SYNTHETIC"]
    as_of_ms: int
    end_ms: int
    source_sha: str
    generation: int
    frames: AtrFramesMap


_OHLCV_REQUIRED_ATTRS: tuple[str, ...] = (
    "symbol",
    "frame",
    "open_ms",
    "close_ms",
    "available_ms",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "quote_volume",
    "trade_count",
    "taker_buy_volume",
    "taker_buy_quote_volume",
)


def validate_ohlcv_bar(
    bar: Any,
    *,
    expected_symbol: str | None = None,
    expected_frame: str | None = None,
    basis: str | None = None,
) -> OhlcvBar:
    """Validate structural integrity, types, timestamps, and OHLCV price envelope.

    Taker volume range defects (``taker_buy_volume < 0`` or ``> volume``) are
    intentionally left to taker-dependent blocks so price-only blocks survive.
    Binary floats, NaNs, mixed symbols/lanes, bad timestamps, and broken OHLC
    envelopes raise ``ValueError("INVALID_INPUT")``.
    """
    for attr in _OHLCV_REQUIRED_ATTRS:
        if not hasattr(bar, attr):
            raise ValueError("INVALID_INPUT")

    sym = bar.symbol
    frame = bar.frame
    if type(sym) is not str or _SYMBOL.fullmatch(sym) is None:
        raise ValueError("INVALID_INPUT")
    if expected_symbol is not None and sym != expected_symbol:
        raise ValueError("INVALID_INPUT")
    if not isinstance(frame, str) or frame not in FRAMES_MS:
        raise ValueError("INVALID_INPUT")
    if expected_frame is not None and frame != expected_frame:
        raise ValueError("INVALID_INPUT")

    if basis == "DURABLE_PUBLICATION":
        bar_basis = getattr(bar, "availability_basis", None)
        if bar_basis in ("ARCHIVE_FINAL_BAR", "SYNTHETIC"):
            raise ValueError("INVALID_INPUT")

    width = FRAMES_MS[frame]
    open_ms = require_timestamp(bar.open_ms)
    close_ms = require_timestamp(bar.close_ms)
    available_ms = require_timestamp(bar.available_ms)
    if open_ms % width != 0 or close_ms != open_ms + width or available_ms < close_ms:
        raise ValueError("INVALID_INPUT")

    opened = require_decimal(bar.open)
    high = require_decimal(bar.high)
    low = require_decimal(bar.low)
    close = require_decimal(bar.close)
    volume = require_decimal(bar.volume)
    assert opened is not None and high is not None and low is not None
    assert close is not None and volume is not None

    quote_volume = require_decimal(bar.quote_volume, allow_none=True)
    taker_buy_volume = require_decimal(bar.taker_buy_volume, allow_none=True)
    taker_buy_quote_volume = require_decimal(bar.taker_buy_quote_volume, allow_none=True)

    trade_count = bar.trade_count
    if trade_count is not None:
        require_int(trade_count, minimum=0)

    if not (ZERO < low <= min(opened, close) <= max(opened, close) <= high):
        raise ValueError("INVALID_INPUT")
    if volume < ZERO:
        raise ValueError("INVALID_INPUT")
    if quote_volume is not None and quote_volume < ZERO:
        raise ValueError("INVALID_INPUT")
    if taker_buy_quote_volume is not None and taker_buy_quote_volume < ZERO:
        raise ValueError("INVALID_INPUT")
    # taker_buy_volume is already verified finite Decimal or None; bounds checked locally.
    _ = taker_buy_volume
    return bar


def validate_oi_point_structure(point: Any, *, expected_symbol: str) -> OiPoint:
    """Validate structural/type/identity integrity of an OiPoint.

    Numeric quantity/notional/multiplier defects (negative, None quantity, non-finite
    Decimal) and unit defects fail locally in the OI lag mask rather than aborting
    unrelated blocks. Binary floats, wrong types, mixed symbols, and bad timestamps
    raise ``ValueError("INVALID_INPUT")``.
    """
    if not isinstance(point, OiPoint):
        raise ValueError("INVALID_INPUT")  # noqa: TRY004
    if not isinstance(point.symbol, str) or point.symbol != expected_symbol:
        raise ValueError("INVALID_INPUT")
    event_ms = require_timestamp(point.event_ms)
    available_ms = require_timestamp(point.available_ms)
    if available_ms < event_ms:
        raise ValueError("INVALID_INPUT")
    if point.receipt_ms is not None:
        require_timestamp(point.receipt_ms)
    if point.unit_available_ms is not None:
        require_timestamp(point.unit_available_ms)
    for field_val in (point.quantity, point.notional, point.base_per_contract):
        if field_val is not None and not isinstance(field_val, Decimal):
            raise ValueError("INVALID_INPUT")
    if not isinstance(point.unit, str):
        raise ValueError("INVALID_INPUT")  # noqa: TRY004
    if point.base_asset is not None and not isinstance(point.base_asset, str):
        raise ValueError("INVALID_INPUT")
    if point.unit_evidence_sha is not None and not isinstance(point.unit_evidence_sha, str):
        raise ValueError("INVALID_INPUT")
    return point


def validate_funding_point_structure(point: Any, *, expected_symbol: str) -> FundingPoint:
    """Validate structural, type, identity, and finite-Decimal integrity of FundingPoint."""
    if not isinstance(point, FundingPoint):
        raise ValueError("INVALID_INPUT")  # noqa: TRY004
    if not isinstance(point.symbol, str) or point.symbol != expected_symbol:
        raise ValueError("INVALID_INPUT")
    event_ms = require_timestamp(point.event_ms)
    available_ms = require_timestamp(point.available_ms)
    if available_ms < event_ms:
        raise ValueError("INVALID_INPUT")
    if point.receipt_ms is not None:
        require_timestamp(point.receipt_ms)
    require_decimal(point.rate)
    return point
