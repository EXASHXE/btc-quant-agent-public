"""Track C causal liquidity pools, SFP geometry, and exact rolling profiles."""

from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from operator import attrgetter
from types import MappingProxyType

from quant_research._common import FRAMES, D, ResearchError, exact
from quant_research.track_b.primitives import (
    atr14_series,
    axis,
    linear_percentile,
    pivots,
    round_grid,
)

TRACK_C_WARMUP_BARS = MappingProxyType(
    {"1d": 45, "4h": 90, "1h": 168, "15m": 0, "5m": 2016, "funding": 90, "oi": 0}
)
PROVENANCE = MappingProxyType(
    {
        "volume_profile": "Estimated volume-at-price proxy from 5m OHLCV interval allocation",
        "liquidity_pools": "Potential liquidity levels from confirmed swing pivots",
        "taker_flow": "Bar-aggregated signed taker flow from kline taker_buy_volume",
        "sweep_recovery": "Sweep-recovery-flow proxy from the extreme 5m sub-bar through trigger close",
    }
)
VP_VERSION = "ROLLING_VP_FIXED_POINT_V1"
# Archive decimals have at most 40 fractional digits. Extra allocation precision
# bounds the per-bin rounding error to half a 1e-48 quantum.
PRICE_SCALE = 10**40
VOLUME_SCALE = 10**48


@dataclass(frozen=True, slots=True)
class LiquidityPool:
    frame: str
    side: str
    pool_kind: str
    level_price: D
    touch_count: int
    first_pivot_ms: int
    latest_pivot_ms: int
    latest_confirmed_ms: int


@dataclass(frozen=True, slots=True)
class RollingVpResult:
    status: str
    poc: D | None = None
    val: D | None = None
    vah: D | None = None
    total_volume: D | None = None
    vwap: D | None = None
    bin_count: int = 0
    vp_position: str | None = None
    bin_width: D | None = None


@exact
def vp_bin_width(atr, tick):
    if atr <= 0 or tick <= 0:
        raise ResearchError("INVALID_ATR_OR_TICK")
    raw = D("0.15") * atr
    base = D(10) ** raw.adjusted()
    return max(
        tick,
        next(step * base for step in (D(1), D(2), D("2.5"), D(5), D(10)) if raw <= step * base),
    )


@lru_cache(maxsize=4096)
def _scaled(value, scale):
    # Scalar conversion is pure. The window cache separately binds all input content.
    num, den = value.as_integer_ratio()
    if den == 1:
        return num * scale
    integer, rem = divmod(num * scale, den)
    if rem:
        raise ResearchError("VP_INPUT_PRECISION_UNSUPPORTED")
    return integer


def _half_even(numerator, denominator):
    quotient, remainder = divmod(numerator, denominator)
    return quotient + (
        remainder * 2 > denominator or remainder * 2 == denominator and quotient % 2 == 1
    )


def _allocate(hist, low, high, volume, width):
    first, rem = divmod(low, width)
    if low == high:
        if rem:
            hist[first] += volume
        else:
            hist[first - 1] += volume // 2
            hist[first] += volume // 2
        return
    last = (high - 1) // width
    if last == first:
        hist[first] += volume
        return
    for idx in range(first, last + 1):
        overlap = min(high, (idx + 1) * width) - max(low, idx * width)
        hist[idx] += _half_even(volume * overlap, high - low)


@dataclass(frozen=True, slots=True)
class _Chunk:
    bins: Counter
    volume: int
    moment: int
    digest: bytes


def _chunk(bars, width):
    bins = Counter()
    total = moment = 0
    content = sha256()
    for bar in bars:
        content.update(
            f"{bar.open_ms}:{bar.open}:{bar.high}:{bar.low}:{bar.close}:{bar.volume}:"
            f"{bar.quote_volume}:{bar.trade_count}:{bar.taker_buy_volume}:{bar.taker_buy_quote_volume};".encode()
        )
        volume = _scaled(bar.volume, PRICE_SCALE) * (VOLUME_SCALE // PRICE_SCALE)
        if volume:
            low, high, close = (
                _scaled(value, PRICE_SCALE) for value in (bar.low, bar.high, bar.close)
            )
            _allocate(bins, low, high, volume, width)
            total += volume
            moment += volume * (low + high + close)
    return _Chunk(bins, total, moment, content.digest())


def _add(bins, chunk, sign):
    for idx, volume in chunk.bins.items():
        updated = bins[idx] + sign * volume
        if updated:
            bins[idx] = updated
        elif idx in bins:
            del bins[idx]


@exact
def _profile(bins, total, moment, last_close, delta, width):
    if total == 0:
        return RollingVpResult("ZERO_VOLUME_WINDOW")
    maximum = max(bins.values())
    last = _scaled(last_close, PRICE_SCALE)

    def distances(idx):
        center2 = (2 * idx + 1) * width
        return abs(center2 * 3 * total - 2 * moment), abs(center2 - 2 * last)

    peaks = sorted((distances(idx), idx) for idx, volume in bins.items() if volume == maximum)
    vwap = D(moment) / (3 * total * PRICE_SCALE)
    volume = D(total) / VOLUME_SCALE
    if len(peaks) > 1 and peaks[0][0] == peaks[1][0]:
        return RollingVpResult(
            "POC_AMBIGUOUS", total_volume=volume, vwap=vwap, bin_count=len(bins), bin_width=delta
        )

    poc_idx = lo = hi = peaks[0][1]
    included = bins[poc_idx]
    minimum, maximum = min(bins), max(bins)
    while included * 10 < total * 7 and (lo > minimum or hi < maximum):
        down = bins.get(lo - 1, 0) if lo > minimum else -1
        up = bins.get(hi + 1, 0) if hi < maximum else -1
        if down >= up:
            lo -= 1
            included += down
        if up >= down:
            hi += 1
            included += up
    poc = (poc_idx + D("0.5")) * delta
    val, vah = lo * delta, (hi + 1) * delta
    if last_close > vah:
        pos = "ABOVE_VAH"
    elif last_close < val:
        pos = "BELOW_VAL"
    elif abs(last_close - poc) <= delta / 2:
        pos = "AT_POC"
    else:
        pos = "UPPER_VA" if last_close > poc else "LOWER_VA"
    return RollingVpResult("OK", poc, val, vah, volume, vwap, len(bins), pos, delta)


def _contiguous(bars, symbol, start, frame):
    width = FRAMES[frame]
    return all(
        bar.symbol == symbol and bar.frame == frame and bar.open_ms == start + i * width
        for i, bar in enumerate(bars)
    )


def compute_rolling_vp_stateless(m5_bars, delta, tick):
    bars = tuple(m5_bars)
    if not bars:
        return RollingVpResult("FEATURE_WARMUP:5m")
    if not _contiguous(bars, bars[0].symbol, bars[0].open_ms, "5m"):
        return RollingVpResult("DATA_GAP:5m")
    width = _scaled(max(delta, tick), PRICE_SCALE)
    if width <= 0:
        raise ResearchError("INVALID_VP_BIN_WIDTH")
    chunk = _chunk(bars, width)
    bins = +chunk.bins
    return _profile(bins, chunk.volume, chunk.moment, bars[-1].close, max(delta, tick), width)


@dataclass(slots=True)
class _Window:
    key: tuple
    bars: tuple
    chunks: tuple[_Chunk, ...]
    chunk_digests: bytes
    bins: Counter
    volume: int
    moment: int
    result: RollingVpResult


class RollingVpCache:
    """Subtract only exact integer allocations. A changed overlap forces a rebuild."""

    def __init__(self, chunk_bars=12):
        if type(chunk_bars) is not int or chunk_bars < 1:
            raise ResearchError("Invalid VP chunk width")
        self.chunk_bars = chunk_bars
        self._windows = {}
        self._last_chunk = None

    def reset(self):
        self._windows.clear()
        self._last_chunk = None

    def _piece(self, bars, width):
        # Overlapping window sizes share their latest immutable content chunk.
        recent = self._last_chunk
        if recent is not None and recent[0] == width and recent[1] == bars:
            return recent[2]
        piece = _chunk(bars, width)
        self._last_chunk = (width, bars, piece)
        return piece

    def compute(self, m5_bars, delta, tick):
        bars = tuple(m5_bars)
        if not bars or len(bars) % self.chunk_bars:
            return compute_rolling_vp_stateless(bars, delta, tick)

        delta = max(delta, tick)
        symbol = bars[0].symbol
        stream = (symbol, len(bars))
        previous = self._windows.get(stream)
        width = _scaled(delta, PRICE_SCALE)
        if width <= 0:
            raise ResearchError("INVALID_VP_BIN_WIDTH")
        step = FRAMES["5m"]
        shifted = 0
        if previous is not None and previous.key[1:] == (*stream, delta, VP_VERSION):
            if previous.bars == bars:
                return previous.result
            advance = bars[0].open_ms - previous.bars[0].open_ms
            if advance > 0 and advance % (step * self.chunk_bars) == 0:
                count = advance // step
                if count < len(bars) and previous.bars[count:] == bars[:-count]:
                    shifted = count

        head = len(bars) - shifted if shifted else 0
        if not _contiguous(bars[head:], symbol, bars[0].open_ms + head * step, "5m"):
            return RollingVpResult("DATA_GAP:5m")
        new_chunks = tuple(
            self._piece(bars[i : i + self.chunk_bars], width)
            for i in range(head, len(bars), self.chunk_bars)
        )
        if shifted:
            expired = shifted // self.chunk_bars
            bins = previous.bins.copy()
            volume, moment = previous.volume, previous.moment
            for chunk in previous.chunks[:expired]:
                _add(bins, chunk, -1)
                volume -= chunk.volume
                moment -= chunk.moment
            chunks = previous.chunks[expired:] + new_chunks
            digests = previous.chunk_digests[expired * sha256().digest_size :]
        else:
            bins, volume, moment, chunks = Counter(), 0, 0, new_chunks
            digests = b""

        for chunk in new_chunks:
            _add(bins, chunk, 1)
            volume += chunk.volume
            moment += chunk.moment
        digests += b"".join(chunk.digest for chunk in new_chunks)
        identity = sha256(digests).hexdigest()
        key = (identity, *stream, delta, VP_VERSION)
        result = _profile(bins, volume, moment, bars[-1].close, delta, width)
        self._windows[stream] = _Window(key, bars, chunks, digests, bins, volume, moment, result)
        return result


_AVAILABLE = attrgetter("available_ms")
_CLOSE = attrgetter("close_ms")


def _visible_at(bars, cutoff):
    return bars[: bisect_right(bars, cutoff, key=_AVAILABLE)]


def _coverage(bars, symbol, start, end, frame):
    if start == end:
        return ()
    tail = bars[bisect_right(bars, start, key=_CLOSE) :]
    if len(tail) * FRAMES[frame] != end - start or not _contiguous(tail, symbol, start, frame):
        raise ResearchError(f"DATA_GAP:{frame}")
    return tail


def _cluster(points, tolerance, sign):
    # A newly confirmed pivot can reform a pool. Recheck the resulting outer
    # level only after the latest pivot, and attach to the nearest running edge.
    groups = []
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
        groups[idx] = (min(level, pivot.price) if sign > 0 else max(level, pivot.price), members)
    return groups


@exact
def liquidity_pools(market, trigger_frame, cutoff):
    higher_frames = ("4h", "1h")
    frames = higher_frames if trigger_frame == "1h" else (*higher_frames, "15m")
    visible = {frame: _visible_at(market.bars.get(frame, ()), cutoff) for frame in frames}
    for frame, bars in visible.items():
        if not bars:
            raise ResearchError(f"FEATURE_WARMUP:{frame}")
        end = cutoff // FRAMES[frame] * FRAMES[frame]
        _coverage(bars, market.symbol, bars[0].open_ms, end, frame)
    h4_tail = _coverage(
        visible["1h"], market.symbol, visible["4h"][-1].close_ms, visible["1h"][-1].close_ms, "1h"
    )
    m15_tail = _coverage(
        visible.get("15m", ()), market.symbol, visible["1h"][-1].close_ms, cutoff, "15m"
    )
    result = []
    for frame in higher_frames:
        source = visible[frame]
        tolerance = D("0.20") * atr14_series(source)[-1]
        if tolerance <= 0:
            raise ResearchError(f"INVALID_ATR:{frame}")
        covered = source + (h4_tail if frame == "4h" else ()) + m15_tail
        for sign, side, kind in ((1, "SELL_SIDE", "EQL"), (-1, "BUY_SIDE", "EQH")):
            suffix = []
            extremes = [bar.low for bar in covered] if sign > 0 else [-bar.high for bar in covered]
            for level in reversed(extremes):
                suffix.append(min(level, suffix[-1]) if suffix else level)
            structural = []
            for level in reversed(extremes[: len(source)]):
                structural.append(min(level, structural[-1]) if structural else level)
            points = []
            for point in pivots(source, highs=sign < 0):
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
                        frame,
                        side,
                        kind if len(members) > 1 else "SWING_PIVOT",
                        level,
                        len(members),
                        members[0].candle_close_ms,
                        latest.candle_close_ms,
                        latest.confirmed_ms,
                    )
                )
    return tuple(result)


@exact
def select_sweep(pools, bars, sign, atr, tick, min_wick_ratio, *, close_position=True):
    bar = bars[-1]
    opened, high, low, close = axis(bar, sign)
    span = high - low
    if span <= 0 or atr <= 0 or len(bars) < 21:
        return None
    if (
        min(opened, close) - low < min_wick_ratio * span
        or close_position
        and close - low < D("0.55") * span
    ):
        return None
    typical = linear_percentile(sorted(row.volume for row in bars[-21:-1]), D("0.50"))
    if typical <= 0 or bar.volume < D("1.20") * typical:
        return None
    threshold = max(tick, D("0.05") * atr)
    max_depth = D("1.50") * atr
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
def sweep_geometry(bar, sign, atr, tick, stop_atr_mult):
    _, _, low, close = axis(bar, sign)
    stop = round_grid(sign * (low - stop_atr_mult * atr), tick, up=sign < 0)
    width = close - sign * stop
    if not D("0.60") * atr <= width <= D("2.75") * atr:
        raise ResearchError("STOP_WIDTH_OUT_OF_BOUNDS")
    b1, b2 = (sign * (close + offset * atr) for offset in (D("-0.35"), D("0.35")))
    entry_low = round_grid(min(b1, b2), tick, up=True)
    entry_high = round_grid(max(b1, b2), tick, up=False)
    near_stop = entry_low if sign > 0 else entry_high
    if (
        not 0 < entry_low <= bar.close <= entry_high
        or not 0 < stop
        or sign * (near_stop - stop) <= 0
    ):
        raise ResearchError("INVALID_STOP_OR_ENTRY_GEOMETRY")
    return stop, entry_low, entry_high


def validate_taker_volume_series(bars):
    for bar in bars:
        if bar.taker_buy_volume is None:
            return "TAKER_BUY_VOLUME_UNAVAILABLE"
        if not 0 <= bar.taker_buy_volume <= bar.volume:
            return "TAKER_VOLUME_INVALID"
    return None


def bar_delta(bar):
    return 2 * bar.taker_buy_volume - bar.volume
