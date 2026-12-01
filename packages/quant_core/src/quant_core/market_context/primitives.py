"""Exact-Decimal causal primitives for quant_core.market_context.

Mirrors RC2 Track B / Track C mathematical definitions with zero runtime
dependency on quant_research.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from itertools import pairwise

from .contracts import FRAMES_MS, ZERO, OhlcvBar, _DomainError, exact


@dataclass(frozen=True, slots=True)
class Pivot:
    """Confirmed causal fractal pivot with candle close and confirmation timestamps."""

    price: Decimal
    candle_close_ms: int
    confirmed_ms: int


def axis(bar: OhlcvBar, sign: int) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """Project OHLC into directional coordinates (larger = more favorable)."""
    if sign not in (1, -1):
        raise ValueError("INVALID_INPUT")
    if sign > 0:
        return bar.open, bar.high, bar.low, bar.close
    return -bar.open, -bar.low, -bar.high, -bar.close


@exact
def ema(values: Sequence[Decimal], period: int) -> tuple[Decimal, ...]:
    """Compute causal EMA seeded by the initial ``period`` simple moving average."""
    if type(period) is not int or period <= 0 or len(values) < period:
        raise _DomainError("FEATURE_WARMUP")
    alpha = Decimal(2) / (period + 1)
    current = sum(values[:period], ZERO) / period
    out = [current]
    for value in values[period:]:
        current = current + alpha * (value - current)
        out.append(current)
    return tuple(out)


@exact
def atr14_series(bars: Sequence[OhlcvBar], period: int = 14) -> tuple[Decimal, ...]:
    """Compute causal Wilder ATR series matching RC2 Track B/C atr14_series."""
    if type(period) is not int or period <= 0 or len(bars) < period + 1:
        raise _DomainError("FEATURE_WARMUP")
    true_ranges = [
        max(
            bar.high - bar.low,
            abs(bar.high - prev.close),
            abs(bar.low - prev.close),
        )
        for prev, bar in pairwise(bars)
    ]
    current = sum(true_ranges[:period], ZERO) / period
    out = [current]
    for tr in true_ranges[period:]:
        current = ((period - 1) * current + tr) / period
        out.append(current)
    return tuple(out)


def pivots(bars: Sequence[OhlcvBar], *, highs: bool, lag: int = 2) -> tuple[Pivot, ...]:
    """Identify strictly local fractal pivots confirmed ``lag`` bars later."""
    if type(lag) is not int or lag < 1:
        raise ValueError("INVALID_INPUT")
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
    if not sorted_vals or not (ZERO <= rank <= Decimal(1)):
        raise ValueError("INVALID_INPUT")
    idx = (len(sorted_vals) - 1) * rank
    low = int(idx)
    high = min(low + 1, len(sorted_vals) - 1)
    return sorted_vals[low] + (sorted_vals[high] - sorted_vals[low]) * (idx - low)


@exact
def bar_delta(bar: OhlcvBar) -> Decimal:
    """Signed taker base-volume delta ``2 * B - V``."""
    assert bar.taker_buy_volume is not None
    return Decimal(2) * bar.taker_buy_volume - bar.volume


def validate_taker_volume_series(bars: Sequence[OhlcvBar]) -> str | None:
    """Validate taker_buy_volume presence and [0, volume] bounds left-to-right."""
    for bar in bars:
        if bar.taker_buy_volume is None:
            return "TAKER_BUY_VOLUME_UNAVAILABLE"
        if not (ZERO <= bar.taker_buy_volume <= bar.volume):
            return "TAKER_VOLUME_INVALID"
    return None


def is_contiguous(bars: Sequence[OhlcvBar], symbol: str, start_ms: int, frame: str) -> bool:
    """Verify exact contiguous grid alignment from ``start_ms`` for ``frame``."""
    width = FRAMES_MS[frame]
    return all(
        bar.symbol == symbol
        and bar.frame == frame
        and bar.open_ms == start_ms + idx * width
        and bar.close_ms == start_ms + (idx + 1) * width
        for idx, bar in enumerate(bars)
    )


def contiguous_suffix(
    eligible: Sequence[OhlcvBar],
    expected_end_ms: int,
    width_ms: int,
    limit: int,
) -> tuple[tuple[OhlcvBar, ...], bool]:
    """Return the contiguous suffix ending at ``expected_end_ms`` (capped at ``limit``).

    Returns ``(suffix, has_known_gap)`` where ``has_known_gap`` is True if:
    - ``eligible`` is non-empty and its newest bar does not close at ``expected_end_ms``
      (tail gap), OR
    - ``len(suffix) < limit`` and ``eligible`` contains earlier bars before ``suffix[0]``
      (internal gap).
    """
    if not eligible:
        return (), False
    if eligible[-1].close_ms != expected_end_ms:
        return (), True

    collected: list[OhlcvBar] = []
    expected_close = expected_end_ms
    for idx in range(len(eligible) - 1, -1, -1):
        if len(collected) >= limit:
            break
        bar = eligible[idx]
        if bar.close_ms != expected_close:
            break
        collected.append(bar)
        expected_close -= width_ms

    collected.reverse()
    has_internal_gap = len(collected) < limit and len(eligible) > len(collected)
    return tuple(collected), has_internal_gap
