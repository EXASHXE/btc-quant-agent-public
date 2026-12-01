"""Static, causal Wave II-C factors over normalized S9 market inputs."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from types import MappingProxyType

from .market_context.contracts import OiPoint, exact
from .market_context.orderflow_proxy import evaluate_oi_mask
from .market_context.primitives import atr14_series, ema, is_contiguous
from .market_context.structure import evaluate_pool_map, raw_sfp
from .strategy_contracts import (
    FRAME_WIDTH_MS,
    StrategyContractError,
    StrategyEvaluationInput,
    require_contract,
)

D1_REGIME = "D1_REGIME"
H4_REGIME = "H4_REGIME"
SWEEP_RECLAIM = "SWEEP_RECLAIM"
SQUEEZE_OI = "SQUEEZE_OI"
UNKNOWN_REGIME = "DISLOCATION_OR_UNKNOWN"
REGIME_HISTORY = 6
REGIME_WINDOW = 39
M5 = FRAME_WIDTH_MS["5m"]
H1 = FRAME_WIDTH_MS["1h"]


@dataclass(frozen=True, slots=True)
class _FactorBar:
    symbol: str
    frame: str
    open_ms: int
    close_ms: int
    available_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


@dataclass(frozen=True, slots=True)
class FactorTriggerV1:
    close_ms: int
    direction: str
    reference_price: Decimal
    level: Decimal
    invalidation: Decimal
    oi_delta_base: Decimal | None = None


_FactorValue = tuple[str, ...] | FactorTriggerV1 | None
_Windows = Mapping[str, tuple[_FactorBar, ...]]


@dataclass(frozen=True, slots=True)
class FactorSpecV1:
    factor_id: str
    lookback_bars: tuple[tuple[str, int], ...]
    evaluator: Callable[[StrategyEvaluationInput, _Windows], _FactorValue]
    alignment: str = field(default="FINALIZED_CONTIGUOUS_UTC_AS_OF_CYCLE", init=False)
    required_oi_points: int = 0

    @property
    def required_finalized_frames(self) -> tuple[str, ...]:
        return tuple(frame for frame, _ in self.lookback_bars)


def _finalized_window(inputs: StrategyEvaluationInput, frame: str, count: int) -> tuple[_FactorBar, ...]:
    rows = inputs.bars.get(frame, ())
    width = FRAME_WIDTH_MS[frame]
    end = inputs.bar_cutoff_ms // width * width
    require_contract(len(rows) >= count, "FACTOR_WARMUP_INSUFFICIENT", frame)
    window: list[_FactorBar] = []
    for index, row in enumerate(rows):
        source = getattr(row, "source", {})
        source = source if isinstance(source, Mapping) else {}
        close = getattr(row, "close_ms", getattr(row, "end_ms", None))
        available = getattr(row, "available_ms", source.get("source_available_venue_ms"))
        require_contract(
            getattr(row, "finalized", source.get("finalized", True)) is True
            and getattr(row, "is_final", True) is True
            and source.get("finality", "COMPLETE") == "COMPLETE"
            and type(close) is int
            and type(available) is int
            and 0 < close <= end
            and close <= available <= inputs.cycle_ms,
            "FACTOR_BAR_NOT_FINAL_OR_VISIBLE",
            frame,
        )
        if index < len(rows) - count:
            continue
        values = tuple(getattr(row, name, None) for name in ("open", "high", "low", "close", "volume"))
        require_contract(
            all(isinstance(value, Decimal) and value.is_finite() for value in values),
            "FACTOR_INVALID_OHLCV",
            frame,
        )
        opened, high, low, price, volume = values
        require_contract(
            Decimal(0) < low <= min(opened, price) <= max(opened, price) <= high and volume >= 0,
            "FACTOR_INVALID_OHLCV",
            frame,
        )
        opened_ms = getattr(row, "open_ms", None)
        require_contract(type(opened_ms) is int and opened_ms >= 0, "FACTOR_INVALID_BAR_TIME", frame)
        window.append(_FactorBar(
            getattr(row, "symbol", inputs.symbol), getattr(row, "frame", frame),
            opened_ms, close, available, opened, high, low, price, volume,
        ))
    require_contract(is_contiguous(window, inputs.symbol, end - count * width, frame),
                     "FACTOR_STALE_OR_GAPPED", frame)
    return tuple(window)


def _compression(bars: tuple[_FactorBar, ...]) -> bool:
    atr = atr14_series(bars)
    return atr[-1] > 0 and sum(atr[-4:]) < Decimal("0.65") * sum(atr[-16:-12])


def _regimes(inputs: StrategyEvaluationInput, windows: _Windows) -> tuple[str, ...]:
    (frame, bars), = windows.items()
    labels: list[str] = []
    for offset in range(REGIME_HISTORY):
        window = bars[offset:offset + REGIME_WINDOW]
        closes = tuple(bar.close for bar in window)
        atr = atr14_series(window)[-2]
        last = window[-1]
        if atr <= 0 or max(last.high, closes[-2]) - min(last.low, closes[-2]) > 3 * atr:
            labels.append(UNKNOWN_REGIME)
            continue
        if frame == "4h" and _compression(window):
            labels.append("COMPRESSION")
            continue
        fast, slow = ema(closes, 10), ema(closes, 20)
        displacement = closes[-1] - closes[-(6 if frame == "1d" else 7)]
        label = "RANGE"
        for sign, trend in ((1, "TREND_UP"), (-1, "TREND_DOWN")):
            if (sign * (fast[-1] - slow[-1]) > Decimal("0.10") * atr
                    and sign * (slow[-1] - slow[-4]) > 0
                    and sign * displacement > Decimal("0.50") * atr):
                label = trend
        labels.append(label)
    return tuple(labels)


def _sweep(inputs: StrategyEvaluationInput, windows: _Windows) -> FactorTriggerV1 | None:
    hourly = windows["1h"]
    trigger = hourly[-1]
    if inputs.cycle_ms - trigger.close_ms >= M5:
        return None
    pools = evaluate_pool_map(inputs.symbol, windows["4h"], hourly)
    selected, _ = raw_sfp(pools, hourly, Decimal(0), Decimal("0.35"))
    if selected is None:
        return None
    sign, pool = selected
    return FactorTriggerV1(
        trigger.close_ms, "LONG" if sign > 0 else "SHORT", trigger.close,
        pool.level_price, trigger.low if sign > 0 else trigger.high,
    )


def _squeeze(inputs: StrategyEvaluationInput, windows: _Windows) -> FactorTriggerV1 | None:
    local = windows["4h"]
    trigger = local[-1]
    if inputs.cycle_ms - trigger.close_ms >= M5 or not _compression(local[:-1]):
        return None
    setup = local[-5:-1]
    high, low = max(bar.high for bar in setup), min(bar.low for bar in setup)
    if trigger.close > high and trigger.close > trigger.open:
        direction, level, invalidation = "LONG", high, low
    elif trigger.close < low and trigger.close < trigger.open:
        direction, level, invalidation = "SHORT", low, high
    else:
        return None
    start = trigger.close_ms - H1 - M5
    end = trigger.close_ms - M5
    points = tuple(
        point for point in inputs.oi
        if isinstance(point, OiPoint) and point.symbol == inputs.symbol
        and type(point.event_ms) is int and start <= point.event_ms <= end
    )
    if len(points) != 13 or any(
        type(point.available_ms) is not int or point.available_ms < point.event_ms
        or (point.receipt_ms is not None
            and (type(point.receipt_ms) is not int or point.receipt_ms < point.event_ms))
        or type(point.unit_available_ms) is not int or type(point.unit_evidence_sha) is not str
        or not isinstance(point.quantity, Decimal)
        or (point.notional is not None and not isinstance(point.notional, Decimal))
        or (point.base_per_contract is not None and not isinstance(point.base_per_contract, Decimal))
        for point in points
    ):
        return None
    mask = evaluate_oi_mask(
        symbol=inputs.symbol,
        namespace="LIVE_PUBLIC" if inputs.evidence_lane == "PERSONAL_PUBLIC_MARKET" else "ARCHIVE",
        lag_ms=M5, hour_ms=trigger.close_ms, as_of_ms=inputs.cycle_ms, observed_oi=points,
        m5_by_open={bar.open_ms: bar for bar in windows["5m"]},
    )
    if mask["status"] != "OK":
        return None
    assert mask["delta_base"] is not None and points[0].quantity is not None
    delta = Decimal(mask["delta_base"])
    initial = points[0].quantity
    if points[0].unit == "CONTRACT":
        assert points[0].base_per_contract is not None
        initial *= points[0].base_per_contract
    if initial <= 0 or delta < Decimal("0.02") * initial:
        return None
    # Confirm that price moved in the breakout direction over the matched OI hour.
    matched = tuple(bar for bar in windows["5m"] if start <= bar.open_ms < end)
    move = matched[-1].close - matched[0].open
    if (direction == "LONG" and move <= 0) or (direction == "SHORT" and move >= 0):
        return None
    return FactorTriggerV1(trigger.close_ms, direction, trigger.close, level, invalidation, delta)


_BUILTINS = MappingProxyType({
    D1_REGIME: FactorSpecV1(D1_REGIME, (("1d", REGIME_WINDOW + REGIME_HISTORY - 1),), _regimes),
    H4_REGIME: FactorSpecV1(H4_REGIME, (("4h", REGIME_WINDOW + REGIME_HISTORY - 1),), _regimes),
    SWEEP_RECLAIM: FactorSpecV1(SWEEP_RECLAIM, (("1h", 48), ("4h", 44)), _sweep),
    SQUEEZE_OI: FactorSpecV1(SQUEEZE_OI, (("4h", 40), ("5m", 13)), _squeeze, required_oi_points=13),
})


@dataclass(frozen=True, slots=True)
class FactorRegistryV1:
    """Closed registry. Construction and lookup accept no evaluator or registration data."""

    specs: Mapping[str, FactorSpecV1] = field(default_factory=lambda: _BUILTINS, init=False)

    def get(self, factor_id: str) -> FactorSpecV1:
        if type(factor_id) is not str or factor_id not in self.specs:
            raise StrategyContractError("UNKNOWN_FACTOR_ID", str(factor_id))
        return self.specs[factor_id]

    @exact
    def evaluate(self, factor_id: str, inputs: StrategyEvaluationInput) -> _FactorValue:
        spec = self.get(factor_id)
        require_contract(
            inputs.cycle_ms - inputs.bar_cutoff_ms < FRAME_WIDTH_MS["15m"],
            "FACTOR_STALE_CUTOFF",
        )
        windows = {frame: _finalized_window(inputs, frame, count)
                   for frame, count in spec.lookback_bars}
        return spec.evaluator(inputs, windows)


FACTOR_REGISTRY_V1 = FactorRegistryV1()
