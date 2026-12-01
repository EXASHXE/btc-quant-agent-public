"""Causal market structure: 1D/4H regime, liquidity pools, and raw SFP geometry.

Exact pure-Python implementation matching RC2 Track B / Track C semantics.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from operator import attrgetter
from typing import Any

from .contracts import FRAMES_MS, OhlcvBar, _DomainError, exact
from .primitives import (
    Pivot,
    atr14_series,
    axis,
    ema,
    is_contiguous,
    linear_percentile,
    pivots,
)

_CLOSE = attrgetter("close_ms")


@dataclass(frozen=True, slots=True)
class LiquidityPool:
    """Unbreached structural liquidity level derived from confirmed lag-2 pivots."""

    frame: str
    side: str
    pool_kind: str
    level_price: Decimal
    touch_count: int
    first_pivot_ms: int
    latest_pivot_ms: int
    latest_confirmed_ms: int


@exact
def classify_1d_regime(bars: Sequence[OhlcvBar]) -> str:
    """Classify 1D regime matching RC2 SlowSwing1dRegime on bounded 45-bar suffix."""
    closes = [bar.close for bar in bars]
    fast = ema(closes, 10)
    slow = ema(closes, 20)
    tr_1d = atr14_series(bars)[-1]
    disp_5d = closes[-1] - closes[-6]
    slope_3d = slow[-1] - slow[-4]

    upper = pivots(bars, highs=True, lag=2)
    lower = pivots(bars, highs=False, lag=2)
    higher_1d = (
        len(upper) >= 2
        and len(lower) >= 2
        and upper[-1].price > upper[-2].price
        and lower[-1].price > lower[-2].price
    )
    lower_1d = (
        len(upper) >= 2
        and len(lower) >= 2
        and upper[-1].price < upper[-2].price
        and lower[-1].price < lower[-2].price
    )

    direction = 0
    for sign in (1, -1):
        opposing = lower_1d if sign > 0 else higher_1d
        if (
            not opposing
            and sign * (fast[-1] - slow[-1]) > Decimal("0.10") * tr_1d
            and sign * slope_3d > 0
            and sign * disp_5d > Decimal("0.50") * tr_1d
            and sign * (closes[-1] - slow[-1]) > 0
        ):
            direction = sign

    if direction > 0:
        return "UP"
    if direction < 0:
        return "DOWN"
    if abs(disp_5d) <= max(Decimal("0.50") * tr_1d, Decimal("0.00000001")):
        return "RANGE"
    return "TRANSITION"


@exact
def directional_4h(
    sign: int,
    spread: Decimal,
    slope: Decimal,
    displacement: Decimal,
    close_gap: Decimal,
    atr: Decimal,
    upper: Sequence[Pivot],
    lower: Sequence[Pivot],
) -> bool:
    """Locked five Track B/C directional criteria applied to 4h inputs."""
    opposing = sign * (upper[-1].price - upper[-2].price) < 0 and (
        sign * (lower[-1].price - lower[-2].price) < 0
    )
    return (
        not opposing
        and sign * spread > Decimal("0.10") * atr
        and sign * slope > 0
        and sign * displacement > Decimal("0.50") * atr
        and sign * close_gap > 0
    )


@exact
def classify_4h_regime(bars: Sequence[OhlcvBar]) -> str:
    """Classify 4H regime matching RC2 classify_4h on bounded 90-bar suffix."""
    atr = atr14_series(bars)[-1]
    if atr <= 0:
        return "INVALID_ATR:4h"
    upper = pivots(bars, highs=True, lag=2)
    lower = pivots(bars, highs=False, lag=2)
    if min(len(upper), len(lower)) < 2:
        return "PIVOT_INSUFFICIENT:4h"
    closes = tuple(bar.close for bar in bars)
    fast, slow = ema(closes, 10), ema(closes, 20)
    displacement = closes[-1] - closes[-7]
    for sign, direction in ((1, "UP"), (-1, "DOWN")):
        if directional_4h(
            sign,
            fast[-1] - slow[-1],
            slow[-1] - slow[-4],
            displacement,
            closes[-1] - slow[-1],
            atr,
            upper,
            lower,
        ):
            return direction
    if abs(displacement) <= max(Decimal("0.50") * atr, Decimal("0.00000001")):
        return "RANGE"
    return "TRANSITION"


@exact
def evaluate_regime(
    d1_bars: Sequence[OhlcvBar],
    h4_bars: Sequence[OhlcvBar],
) -> tuple[str, str, str | None]:
    """Evaluate combined 1D|4H regime; returns ``(status, reason, regime_string)``."""
    d1 = classify_1d_regime(d1_bars)
    h4 = classify_4h_regime(h4_bars)
    if h4 == "INVALID_ATR:4h":
        return "INVALID_INPUT", h4, None
    if h4 == "PIVOT_INSUFFICIENT:4h":
        return "DATA_UNAVAILABLE", h4, None
    return "OK", "", f"1D_{d1}|4H_{h4}"


def _coverage(
    bars: Sequence[OhlcvBar],
    symbol: str,
    start_ms: int,
    end_ms: int,
    frame: str,
) -> tuple[OhlcvBar, ...]:
    if start_ms == end_ms:
        return ()
    tail = tuple(bars[bisect_right(bars, start_ms, key=_CLOSE) :])
    if len(tail) * FRAMES_MS[frame] != end_ms - start_ms or not is_contiguous(
        tail, symbol, start_ms, frame
    ):
        raise _DomainError(f"DATA_GAP:{frame}")
    return tail


def _cluster(
    points: Sequence[Pivot],
    tolerance: Decimal,
    sign: int,
) -> list[tuple[Decimal, list[Pivot]]]:
    groups: list[tuple[Decimal, list[Pivot]]] = []
    for pivot in points:
        eligible = (
            (abs(pivot.price - group[0]), group[1][0].candle_close_ms, idx)
            for idx, group in enumerate(groups)
            if abs(pivot.price - group[0]) <= tolerance
        )
        best = min(eligible, default=None)
        if best is None:
            groups.append((pivot.price, [pivot]))
            continue
        idx = best[2]
        level, members = groups[idx]
        members.append(pivot)
        updated_level = min(level, pivot.price) if sign > 0 else max(level, pivot.price)
        groups[idx] = (updated_level, members)
    return groups


@exact
def compute_liquidity_pools(
    symbol: str,
    h4_bars: Sequence[OhlcvBar],
    h1_bars: Sequence[OhlcvBar],
    cutoff_ms: int,
) -> tuple[LiquidityPool, ...]:
    """Derive unbreached 4h and 1h liquidity pools closed by ``cutoff_ms``.

    Uses event-close filtering (``close_ms <= cutoff_ms``) on already
    ``as_of_ms``-admitted bars so retrospective live backfill and archive
    slices both preserve exact event-clock causality.
    """
    visible_by_frame = {
        "4h": tuple(bar for bar in h4_bars if bar.close_ms <= cutoff_ms),
        "1h": tuple(bar for bar in h1_bars if bar.close_ms <= cutoff_ms),
    }
    for frame, rows in visible_by_frame.items():
        if not rows:
            raise _DomainError(f"FEATURE_WARMUP:{frame}")
        end_ms = (cutoff_ms // FRAMES_MS[frame]) * FRAMES_MS[frame]
        _coverage(rows, symbol, rows[0].open_ms, end_ms, frame)

    h4_tail = _coverage(
        visible_by_frame["1h"],
        symbol,
        visible_by_frame["4h"][-1].close_ms,
        visible_by_frame["1h"][-1].close_ms,
        "1h",
    )

    result: list[LiquidityPool] = []
    for frame in ("4h", "1h"):
        source = visible_by_frame[frame]
        try:
            atr_val = atr14_series(source)[-1]
        except _DomainError as exc:
            raise _DomainError(f"{exc.reason}:{frame}") from exc
        tolerance = Decimal("0.20") * atr_val
        if tolerance <= 0:
            raise _DomainError(f"INVALID_ATR:{frame}")
        covered = source + (h4_tail if frame == "4h" else ())
        for sign, side, kind in ((1, "SELL_SIDE", "EQL"), (-1, "BUY_SIDE", "EQH")):
            extremes = [bar.low for bar in covered] if sign > 0 else [-bar.high for bar in covered]
            suffix: list[Decimal] = []
            for level in reversed(extremes):
                suffix.append(min(level, suffix[-1]) if suffix else level)
            structural: list[Decimal] = []
            for level in reversed(extremes[: len(source)]):
                structural.append(min(level, structural[-1]) if structural else level)
            points: list[Pivot] = []
            for point in pivots(source, highs=sign < 0, lag=2):
                after = len(source) - bisect_right(source, point.candle_close_ms, key=_CLOSE)
                if not after or structural[after - 1] >= sign * point.price - tolerance:
                    points.append(point)
            for level, members in _cluster(points, tolerance, sign):
                latest = members[-1]
                tail = len(covered) - bisect_right(covered, latest.candle_close_ms, key=_CLOSE)
                if tail and suffix[tail - 1] < sign * level:
                    continue
                result.append(
                    LiquidityPool(
                        frame=frame,
                        side=side,
                        pool_kind=kind if len(members) > 1 else "SWING_PIVOT",
                        level_price=level,
                        touch_count=len(members),
                        first_pivot_ms=members[0].candle_close_ms,
                        latest_pivot_ms=latest.candle_close_ms,
                        latest_confirmed_ms=latest.confirmed_ms,
                    )
                )
    return tuple(result)


def nearest_pools(
    pools: Sequence[LiquidityPool],
    side: str,
    close: Decimal,
) -> list[LiquidityPool]:
    """Order unbreached pools on ``side`` by RC2 nearest distance and tie-breakers."""
    sign = 1 if side == "BUY_SIDE" else -1
    return sorted(
        (pool for pool in pools if pool.side == side and sign * (pool.level_price - close) >= 0),
        key=lambda pool: (
            abs(pool.level_price - close),
            pool.frame != "4h",
            -pool.touch_count,
            pool.first_pivot_ms,
        ),
    )


@exact
def evaluate_pool_map(
    symbol: str,
    h4_bars: Sequence[OhlcvBar],
    h1_bars: Sequence[OhlcvBar],
) -> dict[str, Any]:
    """Evaluate pre-trigger pool map (equivalent to RC2 LiquidityPoolMapFactor for 1h)."""
    trigger = h1_bars[-1]
    atr_trig = atr14_series(h1_bars)[-1]
    if atr_trig <= 0:
        return {"status": "INVALID_ATR:1h"}
    try:
        pre_pools = compute_liquidity_pools(symbol, h4_bars, h1_bars, trigger.open_ms)
    except _DomainError as exc:
        return {"status": exc.reason}
    return {
        "status": "OK",
        "trigger_frame": "1h",
        "atr_trig": atr_trig,
        "sell_side_pools": tuple(pool for pool in pre_pools if pool.side == "SELL_SIDE"),
        "buy_side_pools": tuple(pool for pool in pre_pools if pool.side == "BUY_SIDE"),
    }


@exact
def select_sweep(
    pools: Sequence[LiquidityPool],
    bars: Sequence[OhlcvBar],
    sign: int,
    atr: Decimal,
    tick: Decimal,
    min_wick_ratio: Decimal,
    *,
    close_position: bool = True,
) -> LiquidityPool | None:
    """Select the highest-priority swept liquidity pool on the trigger bar."""
    bar = bars[-1]
    opened, high, low, close = axis(bar, sign)
    span = high - low
    if span <= 0 or atr <= 0 or len(bars) < 21:
        return None
    if (
        min(opened, close) - low < min_wick_ratio * span
        or (close_position and close - low < Decimal("0.55") * span)
    ):
        return None
    typical = linear_percentile(sorted(row.volume for row in bars[-21:-1]), Decimal("0.50"))
    if typical <= 0 or bar.volume < Decimal("1.20") * typical:
        return None
    threshold = max(tick, Decimal("0.05") * atr)
    max_depth = Decimal("1.50") * atr
    side = "SELL_SIDE" if sign > 0 else "BUY_SIDE"
    return min(
        (
            pool
            for pool in pools
            if pool.side == side
            and pool.latest_confirmed_ms <= bar.open_ms
            and threshold <= sign * pool.level_price - low <= max_depth
            and close > sign * pool.level_price + tick
        ),
        key=lambda pool: (
            pool.frame != "4h",
            pool.touch_count < 2,
            -(sign * pool.level_price - low),
            pool.first_pivot_ms,
        ),
        default=None,
    )


@exact
def raw_sfp(
    pool_map: dict[str, Any],
    bars: Sequence[OhlcvBar],
    tick: Decimal,
    min_wick_ratio: Decimal,
) -> tuple[tuple[int, LiquidityPool] | None, str | None]:
    """Evaluate raw SFP candidate and diagnostic rejection reason matching RC2 raw_sfp."""
    if pool_map["status"] != "OK":
        return None, pool_map["status"]
    atr = pool_map["atr_trig"]
    pools = pool_map["sell_side_pools"] + pool_map["buy_side_pools"]
    sweeps = [
        (sign, selected)
        for sign in (1, -1)
        if (
            selected := select_sweep(
                pools, bars, sign, atr, tick, min_wick_ratio, close_position=False
            )
        )
    ]
    if len(sweeps) == 2:
        return None, "AMBIGUOUS_OUTSIDE_DOUBLE_SWEEP"
    if not sweeps:
        return None, "NO_RAW_SFP"
    sign, pool = sweeps[0]
    _, high, low, close = axis(bars[-1], sign)
    if close - low < Decimal("0.55") * (high - low):
        return None, "SFP_CLOSE_POSITION_REJECTED"
    return (sign, pool), None
