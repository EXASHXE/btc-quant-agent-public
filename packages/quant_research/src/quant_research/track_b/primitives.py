"""Causal exact-Decimal primitives and F-02/F-05 continuity checks for Track B."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from types import MappingProxyType

from quant_research._common import DAY, FRAMES, FUNDING_GRACE, ZERO, D, ResearchError, exact
from quant_research.funding import Cadence
from quant_research.records import Funding, Kline, LookaheadError, MarketSlice

TRACK_B_WARMUP_BARS: MappingProxyType[str, int] = MappingProxyType(
    {
        "1d": 45,
        "4h": 90,
        "1h": 48,
        "15m": 0,
        "5m": 60,
        "funding": 90,
        "oi": 0,
    }
)
TRACK_B_KLINE_WARMUP_BARS: MappingProxyType[str, int] = MappingProxyType(
    {frame: count for frame, count in TRACK_B_WARMUP_BARS.items() if frame in FRAMES and count > 0}
)


@dataclass(frozen=True, slots=True)
class Pivot:
    """Confirmed causal fractal pivot with availability timestamp."""

    price: Decimal
    candle_close_ms: int
    confirmed_ms: int


def _validate_sign(sign: int) -> int:
    if sign not in (1, -1):
        raise ResearchError(f"Direction sign must be +1 or -1, got {sign!r}")
    return sign


def axis(bar: Kline, sign: int) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """Project OHLC into directional coordinates (larger = more favorable).

    All four returned values are already in directional coordinate space (D-space).
    Callers must never multiply any output of ``axis`` by ``sign`` again.
    """
    _validate_sign(sign)
    if sign > 0:
        return bar.open, bar.high, bar.low, bar.close
    return -bar.open, -bar.low, -bar.high, -bar.close


@exact
def ema(values: Sequence[Decimal], period: int) -> tuple[Decimal, ...]:
    """Compute causal EMA seeded by the initial ``period`` SMA."""
    if type(period) is not int or period <= 0 or len(values) < period:
        raise ResearchError("FEATURE_WARMUP")
    alpha = D(2) / (period + 1)
    current = sum(values[:period], ZERO) / period
    out = [current]
    for value in values[period:]:
        current = current + alpha * (value - current)
        out.append(current)
    return tuple(out)


@exact
def atr14_series(bars: Sequence[Kline], period: int = 14) -> tuple[Decimal, ...]:
    """Compute causal Wilder ATR series matching ``quant_core.strategy_v1.atr14``."""
    if type(period) is not int or period <= 0 or len(bars) < period + 1:
        raise ResearchError("FEATURE_WARMUP")
    true_ranges = [
        max(
            bar.high - bar.low,
            abs(bar.high - prev.close),
            abs(bar.low - prev.close),
        )
        for prev, bar in zip(bars, bars[1:], strict=False)
    ]
    current = sum(true_ranges[:period], ZERO) / period
    out = [current]
    for tr in true_ranges[period:]:
        current = ((period - 1) * current + tr) / period
        out.append(current)
    return tuple(out)


def pivots(bars: Sequence[Kline], *, highs: bool, lag: int = 2) -> tuple[Pivot, ...]:
    """Identify strictly local fractal pivots confirmed ``lag`` bars later."""
    if type(lag) is not int or lag < 1:
        raise ResearchError("Pivot lag must be a positive integer")
    if len(bars) < 2 * lag + 1:
        return ()
    levels = [bar.high if highs else -bar.low for bar in bars]
    out: list[Pivot] = []
    for idx in range(lag, len(bars) - lag):
        center = levels[idx]
        left = levels[idx - lag : idx]
        right = levels[idx + 1 : idx + lag + 1]
        if all(center > other for other in left) and all(center > other for other in right):
            pivot_bar = bars[idx]
            confirmer = bars[idx + lag]
            price = pivot_bar.high if highs else pivot_bar.low
            out.append(Pivot(price, pivot_bar.close_ms, confirmer.close_ms))
    return tuple(out)


@exact
def linear_percentile(sorted_vals: Sequence[Decimal], rank: Decimal) -> Decimal:
    """Compute linear-interpolated quantile over a pre-sorted sequence."""
    if not sorted_vals:
        raise ResearchError("Cannot compute percentile of an empty sequence")
    if not ZERO <= rank <= 1:
        raise ResearchError("Percentile rank must lie in [0, 1]")
    idx = (len(sorted_vals) - 1) * rank
    low = int(idx)
    high = min(low + 1, len(sorted_vals) - 1)
    return sorted_vals[low] + (sorted_vals[high] - sorted_vals[low]) * (idx - low)


@exact
def round_grid(value: Decimal, tick: Decimal, *, up: bool) -> Decimal:
    """Snap a Decimal price onto the discrete tick grid."""
    if tick <= 0:
        raise ResearchError("Tick size must be positive")
    rounding = ROUND_CEILING if up else ROUND_FLOOR
    return (value / tick).to_integral_value(rounding=rounding) * tick


def max_dir(sign: int, *values: Decimal) -> Decimal:
    """Select the tightest/most-favorable stop bound in price space."""
    _validate_sign(sign)
    if not values:
        raise ResearchError("max_dir requires at least one value")
    return max(values) if sign > 0 else min(values)


def validate_kline_series(
    market: MarketSlice, frame: str, required: int
) -> tuple[str, str] | None:
    """Verify F-02 length and contiguous ``close_ms`` up to ``decision_ms``."""
    if required <= 0:
        return None
    width = FRAMES.get(frame)
    if width is None:
        raise ResearchError(f"Unsupported kline frame: {frame}")
    rows = market.bars.get(frame, ())
    if len(rows) < required:
        return "FEATURE_WARMUP", frame
    end = (market.decision_ms // width) * width
    for index, row in enumerate(reversed(rows[-required:])):
        if row.close_ms != end - index * width:
            return "DATA_GAP", frame
    return None


def validate_funding_series(
    funding: Sequence[Funding], decision_ms: int, required: int = 90
) -> tuple[str | None, int | None]:
    """Fail-closed check for trailing funding warmup and real-cadence continuity."""
    if len(funding) < required:
        return "FUNDING_WARMUP_INSUFFICIENT", None
    window = funding[-required:]
    if window[-1].available_ms > decision_ms:
        raise LookaheadError(
            f"Funding observation at {window[-1].available_ms} exceeds cutoff {decision_ms}"
        )
    cadence = Cadence()
    for row in window:
        if cadence.observe(row.funding_time_ms, row.interval_hours) > 0:
            return "FUNDING_SERIES_GAP", None
    if cadence.interval_ms is None or cadence.previous_ms is None:
        return "FUNDING_SERIES_GAP", None
    if decision_ms >= cadence.previous_ms + cadence.interval_ms + FUNDING_GRACE:
        return "FUNDING_SERIES_GAP", None
    return None, cadence.interval_ms


@exact
def funding_24h_mean(funding: Sequence[Funding]) -> Decimal:
    """Mean funding rate over the trailing 24h settlement window."""
    if not funding:
        raise ResearchError("FUNDING_WARMUP_INSUFFICIENT")
    cutoff = funding[-1].funding_time_ms - DAY + FUNDING_GRACE
    recent = [row.rate for row in funding if row.funding_time_ms > cutoff]
    if not recent:
        recent = [funding[-1].rate]
    return sum(recent, ZERO) / len(recent)


def select_4h_prefix(market: MarketSlice) -> tuple[Kline, tuple[Kline, ...]]:
    """Select the active setup bar K_4h and causal prefix for the 1H trigger window."""
    h4 = market.bars["4h"]
    if len(h4) < 2:
        raise ResearchError("FEATURE_WARMUP: 4h")
    if market.decision_ms % FRAMES["4h"] == 0:
        return h4[-2], h4[:-1]
    return h4[-1], h4
