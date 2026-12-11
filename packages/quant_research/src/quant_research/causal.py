"""Exact indicators on closed, chronologically ordered research bars."""

from decimal import ROUND_CEILING, ROUND_FLOOR
from itertools import pairwise

from ._common import ZERO, D, ResearchError, exact


@exact
def ema(values, period):
    if len(values) < period or period < 1:
        raise ResearchError("Insufficient history for EMA")
    result = [sum(values[:period], ZERO) / period]
    alpha = D(2) / (period + 1)
    for value in values[period:]:
        result.append(result[-1] + alpha * (value - result[-1]))
    return tuple(result)


@exact
def atr_series(bars, period=14):
    if len(bars) <= period or period < 1:
        raise ResearchError("Insufficient history for Wilder ATR")
    ranges = [
        max(bar.high - bar.low, abs(bar.high - prior.close), abs(bar.low - prior.close))
        for prior, bar in pairwise(bars)
    ]
    result = [sum(ranges[:period], ZERO) / period]
    for value in ranges[period:]:
        result.append((result[-1] * (period - 1) + value) / period)
    return tuple(result)


def pivots(bars, *, highs, lag=2):
    levels = tuple(bar.high if highs else -bar.low for bar in bars)
    direction = 1 if highs else -1
    return tuple(
        (direction * levels[i], bars[i + lag].close_ms)
        for i in range(lag, len(bars) - lag)
        if levels[i] > max(*levels[i - lag : i], *levels[i + 1 : i + 1 + lag])
    )


@exact
def round_grid(price, tick, *, up):
    return (price / tick).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR) * tick
