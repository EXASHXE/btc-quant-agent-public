"""Deterministic research admission from finalized 1D/4H bars and Plan A book evidence."""

from dataclasses import dataclass
from decimal import Decimal, DecimalException
from enum import StrEnum

from quant_core.market_context.contracts import exact
from quant_core.market_context.primitives import atr14_series, ema
from quant_core.normalize import FRESH_MS
from quant_core.strategy_contracts import (
    FRAME_WIDTH_MS,
    StrategyContractError,
    StrategyEvaluationInput,
)

from .factor_registry import _FactorBar, _finalized_window
from .regime_router import SQUEEZE_OI_SHADOW_V1, SWEEP_RECLAIM_SHADOW_V1, TREND_PULLBACK_SHADOW_V1

SWING_SHORT_TREND_V1 = "SWING_SHORT_TREND_V1"
SWING_MEDIUM_TREND_V1 = "SWING_MEDIUM_TREND_V1"
CONFIRMATION_BARS = 2
REGIME_WARMUP_BARS = 64
_CLASSIFICATION_HISTORY = 6
MAX_SPREAD_BPS = Decimal(15)
MIN_DEPTH_SIDE_NOTIONAL = Decimal(100)
MAX_BOOK_IMBALANCE = Decimal(10)


class Direction(StrEnum):
    UP = "UP"
    DOWN = "DOWN"
    NEUTRAL = "NEUTRAL"
    UNKNOWN = "UNKNOWN"


class Structure(StrEnum):
    TREND = "TREND"
    RANGE = "RANGE"
    TRANSITION = "TRANSITION"
    UNKNOWN = "UNKNOWN"


class Volatility(StrEnum):
    LOW = "LOW"
    NORMAL = "NORMAL"
    HIGH = "HIGH"
    UNKNOWN = "UNKNOWN"


class Liquidity(StrEnum):
    NORMAL = "NORMAL"
    STRESS = "STRESS"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class RegimeStateV2:
    direction: Direction
    structure: Structure
    volatility: Volatility
    liquidity: Liquidity


@dataclass(frozen=True, slots=True)
class RegimeRouteV2:
    cycle_ms: int
    state: RegimeStateV2
    eligible_strategy_ids: tuple[str, ...]
    reason: str


@dataclass(frozen=True, slots=True)
class AdmissionRule:
    strategy_ids: tuple[str, ...]
    directions: frozenset[Direction]
    structures: frozenset[Structure]
    volatilities: frozenset[Volatility]


_DIRECTIONAL = frozenset({Direction.UP, Direction.DOWN})
_KNOWN_DIRECTIONS = _DIRECTIONAL | {Direction.NEUTRAL}
_LOW_OR_NORMAL = frozenset({Volatility.LOW, Volatility.NORMAL})

# Depth/spread and unknown-state vetoes apply before matching any mechanism.
ADMISSION_RULES = (
    AdmissionRule(
        (TREND_PULLBACK_SHADOW_V1, SWING_SHORT_TREND_V1, SWING_MEDIUM_TREND_V1),
        _DIRECTIONAL, frozenset({Structure.TREND}), _LOW_OR_NORMAL,
    ),
    AdmissionRule(
        (SWEEP_RECLAIM_SHADOW_V1,), _KNOWN_DIRECTIONS, frozenset({Structure.RANGE}), _LOW_OR_NORMAL,
    ),
    AdmissionRule(
        (SQUEEZE_OI_SHADOW_V1,), _KNOWN_DIRECTIONS,
        frozenset({Structure.TREND, Structure.RANGE}), frozenset({Volatility.LOW}),
    ),
)


@dataclass(frozen=True, slots=True)
class _FrameState:
    direction: Direction
    structure: Structure
    volatility: Volatility


def _classify(bars: tuple[_FactorBar, ...]) -> _FrameState:
    closes = tuple(bar.close for bar in bars)
    atr = atr14_series(bars)
    baseline = atr[14:-8]
    typical = sum(baseline) / len(baseline)
    if typical <= 0 or atr[-2] <= 0:
        return _FrameState(Direction.UNKNOWN, Structure.UNKNOWN, Volatility.UNKNOWN)

    last = bars[-1]
    if max(last.high, closes[-2]) - min(last.low, closes[-2]) > 3 * atr[-2]:
        return _FrameState(Direction.UNKNOWN, Structure.TRANSITION, Volatility.HIGH)

    ratio = sum(atr[-4:]) / (4 * typical)
    volatility = Volatility.LOW if ratio < Decimal("0.70") else Volatility.NORMAL
    if ratio > Decimal("1.50"):
        volatility = Volatility.HIGH

    fast, slow = ema(closes, 10), ema(closes, 20)
    gap = fast[-1] - slow[-1]
    displacement = closes[-1] - closes[-7]
    direction = Direction.NEUTRAL
    if abs(gap) > Decimal("0.10") * atr[-2] and abs(displacement) > Decimal("0.50") * atr[-2]:
        if gap > 0 and displacement > 0:
            direction = Direction.UP
        elif gap < 0 and displacement < 0:
            direction = Direction.DOWN
    path = sum(abs(b - a) for a, b in zip(closes[-7:-1], closes[-6:]))
    trending = direction in _DIRECTIONAL and abs(displacement) >= Decimal("0.55") * path
    return _FrameState(direction, Structure.TREND if trending else Structure.RANGE, volatility)


def _regime_history(inputs: StrategyEvaluationInput, frame: str) -> tuple[_FrameState, ...]:
    bars = _finalized_window(inputs, frame, REGIME_WARMUP_BARS)
    width = REGIME_WARMUP_BARS - _CLASSIFICATION_HISTORY + 1
    return tuple(_classify(bars[i:i + width]) for i in range(_CLASSIFICATION_HISTORY))


def _confirmed_volatility(history: tuple[_FrameState, ...]) -> Volatility:
    # A one-close fluctuation retains the last confirmed volatility. A
    # dislocation or unknown sample invalidates that confirmation immediately.
    for end in range(len(history), 0, -1):
        last = history[end - 1]
        if last.structure in (Structure.TRANSITION, Structure.UNKNOWN):
            break
        run = history[max(0, end - CONFIRMATION_BARS):end]
        if len(run) == CONFIRMATION_BARS and all(
            row.volatility == last.volatility and row.structure not in (Structure.TRANSITION, Structure.UNKNOWN)
            for row in run
        ):
            return last.volatility
    return Volatility.UNKNOWN


def _known_price_structure(history: tuple[_FrameState, ...]) -> bool:
    last = history[-1]
    return all(
        (row.direction, row.structure) == (last.direction, last.structure)
        for row in history[-CONFIRMATION_BARS:]
    )


def _positive(value: object) -> Decimal:
    if not isinstance(value, (str, Decimal, int)) or isinstance(value, bool):
        raise ValueError("Invalid book value")
    result = Decimal(value)
    if not result.is_finite() or result <= 0:
        raise ValueError("Invalid book value")
    return result


def _liquidity(inputs: StrategyEvaluationInput) -> Liquidity:
    try:
        quote, depth = (inputs.context[name] for name in ("quote", "depth"))
        for name, row in (("quote", quote), ("depth", depth)):
            event, received = row["source_event_ms"], row["received_venue_upper_ms"]
            if not (type(event) is type(received) is int and
                    0 < event <= received <= inputs.cycle_ms and inputs.cycle_ms - event <= FRESH_MS[name]):
                return Liquidity.UNKNOWN
        if abs(quote["source_event_ms"] - depth["source_event_ms"]) > FRESH_MS["quote"]:
            return Liquidity.UNKNOWN

        q, book = quote["values"], depth["values"]
        depth_output = book["event_ms"]
        if not (type(depth_output) is int
                and depth["source_event_ms"] <= depth_output <= depth["received_venue_upper_ms"]):
            return Liquidity.UNKNOWN
        bid, ask, bid_qty, ask_qty = (_positive(q[key]) for key in ("bidPrice", "askPrice", "bidQty", "askQty"))
        bids, asks = (
            tuple((_positive(price), _positive(qty)) for price, qty in book[side])
            for side in ("bids", "asks")
        )
        if not bids or not asks or bid > ask or bids[0][0] >= asks[0][0]:
            return Liquidity.UNKNOWN
        if (any(left[0] <= right[0] for left, right in zip(bids, bids[1:]))
                or any(left[0] >= right[0] for left, right in zip(asks, asks[1:]))):
            return Liquidity.UNKNOWN
        if abs(bids[0][0] - bid) > bid / 1000 or abs(asks[0][0] - ask) > ask / 1000:
            return Liquidity.UNKNOWN
        spread_bps = (ask - bid) * 20_000 / (ask + bid)
        book_spread_bps = (asks[0][0] - bids[0][0]) * 20_000 / (asks[0][0] + bids[0][0])
        bid_depth, ask_depth = (sum(price * qty for price, qty in side) for side in (bids, asks))
        if (max(spread_bps, book_spread_bps) > MAX_SPREAD_BPS
                or min(bid_depth, ask_depth) < MIN_DEPTH_SIDE_NOTIONAL
                or max(bid_depth, ask_depth) > MAX_BOOK_IMBALANCE * min(bid_depth, ask_depth)
                or max(bid * bid_qty, ask * ask_qty) > MAX_BOOK_IMBALANCE * min(bid * bid_qty, ask * ask_qty)):
            return Liquidity.STRESS
    except (KeyError, TypeError, ValueError, DecimalException):
        return Liquidity.UNKNOWN
    return Liquidity.NORMAL


class RegimeRouterV2:
    """Use two distinct closes per price axis and veto liquidity stress on sight."""

    @exact
    def route(self, inputs: StrategyEvaluationInput) -> RegimeRouteV2:
        liquidity = _liquidity(inputs)
        try:
            if inputs.cycle_ms - inputs.bar_cutoff_ms >= FRAME_WIDTH_MS["15m"]:
                raise StrategyContractError("FACTOR_STALE_CUTOFF")
            daily, local = (_regime_history(inputs, frame) for frame in ("1d", "4h"))
        except StrategyContractError as exc:
            state = RegimeStateV2(Direction.UNKNOWN, Structure.UNKNOWN, Volatility.UNKNOWN, liquidity)
            return RegimeRouteV2(inputs.cycle_ms, state, (), exc.code)

        d1, h4 = daily[-1], local[-1]
        direction = h4.direction if d1.direction == Direction.NEUTRAL else d1.direction
        volatility = _confirmed_volatility(local)
        if Structure.TRANSITION in (d1.structure, h4.structure):
            state = RegimeStateV2(Direction.UNKNOWN, Structure.TRANSITION, Volatility.HIGH, liquidity)
        elif Direction.UNKNOWN in (d1.direction, h4.direction):
            state = RegimeStateV2(Direction.UNKNOWN, Structure.UNKNOWN, volatility, liquidity)
        elif ({d1.direction, h4.direction} == _DIRECTIONAL
              or not (_known_price_structure(daily) and _known_price_structure(local))):
            state = RegimeStateV2(Direction.UNKNOWN, Structure.TRANSITION, volatility, liquidity)
        else:
            structure = Structure.TREND if d1.structure == h4.structure == Structure.TREND else Structure.RANGE
            state = RegimeStateV2(direction, structure, volatility, liquidity)

        if liquidity != Liquidity.NORMAL:
            return RegimeRouteV2(inputs.cycle_ms, state, (), f"LIQUIDITY_{liquidity}")
        if state.structure == Structure.TRANSITION:
            return RegimeRouteV2(inputs.cycle_ms, state, (), "TRANSITION")
        if (state.direction == Direction.UNKNOWN or state.structure == Structure.UNKNOWN
                or state.volatility == Volatility.UNKNOWN):
            return RegimeRouteV2(inputs.cycle_ms, state, (), "UNKNOWN_REGIME")
        ids = tuple(
            strategy_id
            for rule in ADMISSION_RULES
            if state.direction in rule.directions and state.structure in rule.structures
            and state.volatility in rule.volatilities
            for strategy_id in rule.strategy_ids
        )
        return RegimeRouteV2(inputs.cycle_ms, state, ids, "ADMITTED" if ids else "NO_MATCHING_MECHANISM")
