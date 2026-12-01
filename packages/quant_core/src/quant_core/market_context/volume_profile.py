"""Exact integer fixed-point rolling volume profile and incremental accumulator.

Uses price scale 10^40 and volume scale 10^48 with half-even proportional bin
allocation, symmetric zero-span bin-edge splitting, greedy 70% value area, and
exact POC tie-breaking matching RC2 Track C.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from hashlib import sha256

from .contracts import (
    FRAMES_MS,
    NAMESPACES,
    VP_VERSION,
    OhlcvBar,
    VpResult,
    _DomainError,
    exact,
    format_decimal,
    require_decimal,
    require_int,
    require_timestamp,
    validate_ohlcv_bar,
)

PRICE_SCALE = 10**40
VOLUME_SCALE = 10**48
_VOL_FACTOR = VOLUME_SCALE // PRICE_SCALE


@exact
def vp_bin_width(atr: Decimal, tick: Decimal) -> Decimal:
    """Compute discrete VP bin width from 4H ATR and instrument tick."""
    atr_d = require_decimal(atr)
    tick_d = require_decimal(tick)
    assert atr_d is not None and tick_d is not None
    if atr_d <= 0 or tick_d <= 0:
        raise _DomainError("INVALID_ATR_OR_TICK")
    raw = Decimal("0.15") * atr_d
    base = Decimal(10) ** raw.adjusted()
    return max(
        tick_d,
        next(
            step * base
            for step in (Decimal(1), Decimal(2), Decimal("2.5"), Decimal(5), Decimal(10))
            if raw <= step * base
        ),
    )


@lru_cache(maxsize=4096)
def _scaled(value: Decimal, scale: int) -> int:
    num, den = value.as_integer_ratio()
    if den == 1:
        return num * scale
    integer, rem = divmod(num * scale, den)
    if rem:
        raise _DomainError("VP_INPUT_PRECISION_UNSUPPORTED")
    return integer


def _half_even(numerator: int, denominator: int) -> int:
    quotient, remainder = divmod(numerator, denominator)
    return quotient + (
        remainder * 2 > denominator or (remainder * 2 == denominator and quotient % 2 == 1)
    )


def _allocate(hist: Counter[int], low: int, high: int, volume: int, width: int) -> None:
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


def _bar_fingerprint(bar: OhlcvBar) -> bytes:
    """Canonical byte fingerprint covering every OhlcvBar field including available_ms."""
    parts = (
        bar.symbol,
        bar.frame,
        str(bar.open_ms),
        str(bar.close_ms),
        str(bar.available_ms),
        format_decimal(bar.open),
        format_decimal(bar.high),
        format_decimal(bar.low),
        format_decimal(bar.close),
        format_decimal(bar.volume),
        "" if bar.quote_volume is None else format_decimal(bar.quote_volume),
        "" if bar.trade_count is None else str(bar.trade_count),
        "" if bar.taker_buy_volume is None else format_decimal(bar.taker_buy_volume),
        "" if bar.taker_buy_quote_volume is None else format_decimal(bar.taker_buy_quote_volume),
    )
    return "\x1f".join(parts).encode("utf-8")


@dataclass(frozen=True, slots=True)
class _Chunk:
    bins: Counter[int]
    volume: int
    moment: int
    digest: bytes


def _build_chunk(
    bars: Sequence[OhlcvBar],
    fingerprints: Sequence[bytes],
    width: int,
) -> _Chunk:
    bins: Counter[int] = Counter()
    total = 0
    moment = 0
    content = sha256()
    for bar, fp in zip(bars, fingerprints, strict=True):
        content.update(fp)
        content.update(b"\x1e")
        volume = _scaled(bar.volume, PRICE_SCALE) * _VOL_FACTOR
        if volume:
            low = _scaled(bar.low, PRICE_SCALE)
            high = _scaled(bar.high, PRICE_SCALE)
            close = _scaled(bar.close, PRICE_SCALE)
            _allocate(bins, low, high, volume, width)
            total += volume
            moment += volume * (low + high + close)
    return _Chunk(bins, total, moment, content.digest())


def _add_chunk(bins: Counter[int], chunk: _Chunk, sign: int) -> None:
    for idx, volume in chunk.bins.items():
        updated = bins[idx] + sign * volume
        if updated:
            bins[idx] = updated
        elif idx in bins:
            del bins[idx]


@exact
def _profile(
    bins: Counter[int],
    total: int,
    moment: int,
    last_close: Decimal,
    delta: Decimal,
    width: int,
) -> VpResult:
    if total == 0:
        return VpResult("ZERO_VOLUME_WINDOW")
    maximum = max(bins.values())
    last = _scaled(last_close, PRICE_SCALE)

    def distances(idx: int) -> tuple[int, int]:
        center2 = (2 * idx + 1) * width
        return abs(center2 * 3 * total - 2 * moment), abs(center2 - 2 * last)

    peaks = sorted((distances(idx), idx) for idx, volume in bins.items() if volume == maximum)
    vwap = Decimal(moment) / (3 * total * PRICE_SCALE)
    volume = Decimal(total) / VOLUME_SCALE
    if len(peaks) > 1 and peaks[0][0] == peaks[1][0]:
        return VpResult(
            "POC_AMBIGUOUS",
            total_volume=volume,
            vwap=vwap,
            bin_count=len(bins),
            bin_width=delta,
        )

    poc_idx = lo = hi = peaks[0][1]
    included = bins[poc_idx]
    minimum_idx, maximum_idx = min(bins), max(bins)
    while included * 10 < total * 7 and (lo > minimum_idx or hi < maximum_idx):
        down = bins.get(lo - 1, 0) if lo > minimum_idx else -1
        up = bins.get(hi + 1, 0) if hi < maximum_idx else -1
        if down >= up:
            lo -= 1
            included += down
        if up >= down:
            hi += 1
            included += up

    poc = (poc_idx + Decimal("0.5")) * delta
    val, vah = lo * delta, (hi + 1) * delta
    if last_close > vah:
        pos = "ABOVE_VAH"
    elif last_close < val:
        pos = "BELOW_VAL"
    elif abs(last_close - poc) <= delta / 2:
        pos = "AT_POC"
    else:
        pos = "UPPER_VA" if last_close > poc else "LOWER_VA"
    return VpResult("OK", poc, val, vah, volume, vwap, len(bins), pos, delta)


def _validate_vp_bars(bars: Sequence[OhlcvBar]) -> tuple[tuple[OhlcvBar, ...], bool]:
    """Validate 5m bars for VP; raise ValueError('INVALID_INPUT') on structural/order errors.

    Returns ``(validated_bars, is_contiguous_grid)``.
    """
    if isinstance(bars, (str, bytes)):
        raise ValueError("INVALID_INPUT")  # noqa: TRY004
    rows = tuple(bars)
    if not rows:
        return (), True

    first_bar = validate_ohlcv_bar(rows[0], expected_frame="5m")
    symbol = first_bar.symbol
    prev_open = first_bar.open_ms
    step = FRAMES_MS["5m"]
    contiguous = True
    for bar in rows[1:]:
        validate_ohlcv_bar(bar, expected_symbol=symbol, expected_frame="5m")
        if bar.open_ms <= prev_open:
            raise ValueError("INVALID_INPUT")
        if bar.open_ms != prev_open + step:
            contiguous = False
        prev_open = bar.open_ms
    return rows, contiguous


@exact
def compute_rolling_vp(
    bars: Sequence[OhlcvBar],
    delta: Decimal,
    tick: Decimal,
) -> VpResult:
    """Stateless exact fixed-point rolling volume profile matching RC2 Track C."""
    delta_d = require_decimal(delta)
    tick_d = require_decimal(tick)
    assert delta_d is not None and tick_d is not None
    if delta_d <= 0 or tick_d <= 0:
        raise _DomainError("INVALID_VP_BIN_WIDTH")

    rows, contiguous = _validate_vp_bars(bars)
    if not rows:
        return VpResult("FEATURE_WARMUP:5m")
    if not contiguous:
        return VpResult("DATA_GAP:5m")

    effective_delta = max(delta_d, tick_d)
    width = _scaled(effective_delta, PRICE_SCALE)
    if width <= 0:
        raise _DomainError("INVALID_VP_BIN_WIDTH")

    fps = tuple(_bar_fingerprint(bar) for bar in rows)
    chunk = _build_chunk(rows, fps, width)
    bins = +chunk.bins
    return _profile(bins, chunk.volume, chunk.moment, rows[-1].close, effective_delta, width)


@dataclass(slots=True)
class _WindowState:
    key: tuple[str, str, int, Decimal, Decimal, str, int, str]
    first_open_ms: int
    as_of_ms: int
    fingerprints: tuple[bytes, ...]
    chunks: tuple[_Chunk, ...]
    chunk_digests: bytes
    bins: Counter[int]
    volume: int
    moment: int
    result: VpResult


class RollingVpAccumulator:
    """Pure-memory incremental VP accumulator keyed by full window identity.

    Key: ``(namespace, symbol, window_size, tick, bin_width, version, generation, content_digest)``.
    Forces full stateless reset and rebuild on any generation change, overlap
    mutation, tick/bin_width change, backwards knowledge clock, namespace change,
    rewind, out-of-order, or gap.
    """

    def __init__(self, chunk_bars: int = 12) -> None:
        require_int(chunk_bars, minimum=1)
        self.chunk_bars = chunk_bars
        self._windows: dict[tuple[str, str, int], _WindowState] = {}
        self._last_namespace: str | None = None
        self._last_chunk: tuple[int, tuple[bytes, ...], _Chunk] | None = None
        self._rebuild_count: int = 0

    def reset(self) -> None:
        """Clear all accumulated in-memory window state."""
        self._windows.clear()
        self._last_namespace = None
        self._last_chunk = None

    def _piece(
        self,
        bars: Sequence[OhlcvBar],
        fps: tuple[bytes, ...],
        width: int,
    ) -> _Chunk:
        recent = self._last_chunk
        if recent is not None and recent[0] == width and recent[1] == fps:
            return recent[2]
        piece = _build_chunk(bars, fps, width)
        self._last_chunk = (width, fps, piece)
        return piece

    @exact
    def compute(
        self,
        bars: Sequence[OhlcvBar],
        delta: Decimal,
        tick: Decimal,
        *,
        namespace: str,
        generation: int,
        as_of_ms: int,
    ) -> VpResult:
        """Compute rolling VP with verified incremental reuse or full stateless rebuild."""
        if not isinstance(namespace, str) or namespace not in NAMESPACES:
            raise ValueError("INVALID_INPUT")
        require_int(generation, minimum=0)
        require_timestamp(as_of_ms)
        delta_d = require_decimal(delta)
        tick_d = require_decimal(tick)
        assert delta_d is not None and tick_d is not None
        if delta_d <= 0 or tick_d <= 0:
            raise _DomainError("INVALID_VP_BIN_WIDTH")

        if self._last_namespace is not None and self._last_namespace != namespace:
            self.reset()
        self._last_namespace = namespace

        rows, contiguous = _validate_vp_bars(bars)
        if not rows:
            return VpResult("FEATURE_WARMUP:5m")

        symbol = rows[0].symbol
        stream_key = (namespace, symbol, len(rows))

        if not contiguous:
            # Conflict/gap clears cached state for this stream; never serve stale levels.
            self._windows.pop(stream_key, None)
            self._last_chunk = None
            return VpResult("DATA_GAP:5m")

        effective_delta = max(delta_d, tick_d)
        width = _scaled(effective_delta, PRICE_SCALE)
        if width <= 0:
            raise _DomainError("INVALID_VP_BIN_WIDTH")

        if len(rows) % self.chunk_bars != 0:
            self._windows.pop(stream_key, None)
            self._rebuild_count += 1
            fps = tuple(_bar_fingerprint(bar) for bar in rows)
            chunk = _build_chunk(rows, fps, width)
            return _profile(+chunk.bins, chunk.volume, chunk.moment, rows[-1].close, effective_delta, width)

        fps = tuple(_bar_fingerprint(bar) for bar in rows)
        previous = self._windows.get(stream_key)
        step = FRAMES_MS["5m"]
        shifted = 0

        if previous is not None:
            same_params = (
                previous.key[0] == namespace
                and previous.key[1] == symbol
                and previous.key[2] == len(rows)
                and previous.key[3] == tick_d
                and previous.key[4] == effective_delta
                and previous.key[5] == VP_VERSION
                and previous.key[6] == generation
            )
            clock_non_decreasing = as_of_ms >= previous.as_of_ms
            if same_params and clock_non_decreasing:
                if previous.fingerprints == fps:
                    previous.as_of_ms = as_of_ms
                    return previous.result
                advance = rows[0].open_ms - previous.first_open_ms
                if advance > 0 and advance % (step * self.chunk_bars) == 0:
                    count = advance // step
                    if count < len(rows) and previous.fingerprints[count:] == fps[:-count]:
                        shifted = count

            if shifted == 0:
                # Generation change, overlap mutation, tick/delta change, rewind,
                # backwards clock, or non-chunk-aligned step -> full reset & stateless rebuild.
                self._windows.pop(stream_key, None)
                self._last_chunk = None

        head = len(rows) - shifted if shifted else 0
        new_chunks = tuple(
            self._piece(
                rows[idx : idx + self.chunk_bars],
                fps[idx : idx + self.chunk_bars],
                width,
            )
            for idx in range(head, len(rows), self.chunk_bars)
        )

        if shifted:
            assert previous is not None
            expired = shifted // self.chunk_bars
            bins = previous.bins.copy()
            volume = previous.volume
            moment = previous.moment
            for chunk in previous.chunks[:expired]:
                _add_chunk(bins, chunk, -1)
                volume -= chunk.volume
                moment -= chunk.moment
            chunks = previous.chunks[expired:] + new_chunks
            digests = previous.chunk_digests[expired * sha256().digest_size :]
        else:
            self._rebuild_count += 1
            bins = Counter()
            volume = 0
            moment = 0
            chunks = new_chunks
            digests = b""

        for chunk in new_chunks:
            _add_chunk(bins, chunk, 1)
            volume += chunk.volume
            moment += chunk.moment

        digests += b"".join(chunk.digest for chunk in new_chunks)
        content_digest = sha256(digests).hexdigest()
        full_key = (
            namespace,
            symbol,
            len(rows),
            tick_d,
            effective_delta,
            VP_VERSION,
            generation,
            content_digest,
        )
        result = _profile(bins, volume, moment, rows[-1].close, effective_delta, width)
        self._windows[stream_key] = _WindowState(
            key=full_key,
            first_open_ms=rows[0].open_ms,
            as_of_ms=as_of_ms,
            fingerprints=fps,
            chunks=chunks,
            chunk_digests=digests,
            bins=bins,
            volume=volume,
            moment=moment,
            result=result,
        )
        return result
