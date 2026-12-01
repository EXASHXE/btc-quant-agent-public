"""Composable strategy contracts. All decisions receive only a causal MarketSlice."""

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal
from types import MappingProxyType
from typing import Protocol

from ._common import FRAMES, ZERO, ResearchError, decimal, digest, exact, jsonable, timestamp
from .records import MarketSlice, validate_symbol


def freeze(value):
    if isinstance(value, Mapping):
        return MappingProxyType({key: freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(freeze(item) for item in value)
    return value


@dataclass(frozen=True, slots=True)
class StrategySpec:
    strategy_id: str
    version: str
    regime: str
    factors: tuple[str, ...]
    entry: str
    exit: str
    parameters: Mapping = field(default_factory=dict)
    warmup_bars: Mapping[str, int] = field(default_factory=dict)
    schema_version: str = field(default="QUANT_RESEARCH_STRATEGY_SPEC_V1", init=False)

    def __post_init__(self):
        if isinstance(self.factors, str):
            raise ResearchError("Expected a sequence of versioned factors")
        object.__setattr__(self, "factors", tuple(self.factors))
        names = (self.strategy_id, self.version, self.regime, self.entry, self.exit, *self.factors)
        if not all(isinstance(name, str) and name.strip() for name in names) or len(
            set(self.factors)
        ) != len(self.factors):
            raise ResearchError("Invalid strategy or module identifiers")
        if not isinstance(self.parameters, Mapping):
            raise ResearchError("Strategy parameters must be a mapping")
        object.__setattr__(self, "parameters", freeze(jsonable(self.parameters)))
        if not isinstance(self.warmup_bars, Mapping) or any(
            frame not in {*FRAMES, "funding", "oi"} or type(count) is not int or count < 0
            for frame, count in self.warmup_bars.items()
        ):
            raise ResearchError("Invalid strategy warmup requirements")
        object.__setattr__(self, "warmup_bars", freeze(self.warmup_bars))

    @property
    def spec_hash(self):
        return digest(self)


@dataclass(frozen=True, slots=True)
class EntrySignal:
    signal_id: str
    symbol: str
    decision_ms: int
    direction: str
    family: str
    regime: str
    entry_low: Decimal
    entry_high: Decimal
    expires_ms: int

    def __post_init__(self):
        validate_symbol(self.symbol)
        timestamp(self.decision_ms)
        timestamp(self.expires_ms)
        if self.direction not in {"LONG", "SHORT"} or self.expires_ms <= self.decision_ms:
            raise ResearchError("Invalid entry direction or expiry")
        for key in ("entry_low", "entry_high"):
            object.__setattr__(self, key, decimal(getattr(self, key)))
        if not 0 < self.entry_low <= self.entry_high:
            raise ResearchError("Invalid entry price band")
        if not all(isinstance(x, str) and x for x in (self.signal_id, self.family, self.regime)):
            raise ResearchError("Entry attribution fields are required")

    @property
    def sign(self):
        return 1 if self.direction == "LONG" else -1


@dataclass(frozen=True, slots=True)
class Target:
    label: str
    price: Decimal
    fraction: Decimal

    def __post_init__(self):
        object.__setattr__(self, "price", decimal(self.price))
        object.__setattr__(self, "fraction", decimal(self.fraction))
        if not self.label or self.price <= 0 or not 0 < self.fraction <= 1:
            raise ResearchError("Invalid target")


@dataclass(frozen=True, slots=True)
class TrailingRule:
    activate_after_target: str
    breakeven_on_activate: bool
    trail_frame: str
    atr_period: int
    atr_multiplier: Decimal
    include_confirmed_pivot: bool = False
    pivot_buffer_atr: Decimal = ZERO
    tick: Decimal = Decimal("0.01")

    def __post_init__(self):
        for name in ("atr_multiplier", "pivot_buffer_atr", "tick"):
            object.__setattr__(self, name, decimal(getattr(self, name)))
        if (
            not self.activate_after_target
            or self.trail_frame not in FRAMES
            or type(self.atr_period) is not int
            or self.atr_period < 1
            or self.atr_multiplier <= 0
            or self.tick <= 0
            or self.pivot_buffer_atr < 0
        ):
            raise ResearchError("Invalid trailing rule")


@dataclass(frozen=True, slots=True)
class ExitPlan:
    hard_stop: Decimal
    targets: tuple[Target, ...]
    risk_per_base: Decimal
    max_hold_ms: int
    trailing: TrailingRule | None = field(default=None, metadata={"omit_none": True})

    @exact
    def __post_init__(self):
        object.__setattr__(self, "hard_stop", decimal(self.hard_stop))
        object.__setattr__(self, "risk_per_base", decimal(self.risk_per_base))
        object.__setattr__(self, "targets", tuple(self.targets))
        if self.hard_stop <= 0 or self.risk_per_base <= 0 or timestamp(self.max_hold_ms) == 0:
            raise ResearchError("Invalid hard stop, risk or holding horizon")
        if (
            any(not isinstance(row, Target) for row in self.targets)
            or sum(row.fraction for row in self.targets) > 1
            or len({row.label for row in self.targets}) != len(self.targets)
        ):
            raise ResearchError("Invalid target schedule")
        if self.trailing is not None and (
            not isinstance(self.trailing, TrailingRule)
            or self.trailing.activate_after_target not in {target.label for target in self.targets}
        ):
            raise ResearchError("Trailing activation must reference an exit target")


@dataclass(frozen=True, slots=True)
class TradeIntent:
    entry: EntrySignal
    exit: ExitPlan
    entry_invalidation_price: Decimal | None = None

    @exact
    def __post_init__(self):
        sign = self.entry.sign
        if self.entry_invalidation_price is not None:
            level = decimal(self.entry_invalidation_price)
            if level <= 0:
                raise ResearchError("Invalid pre-entry invalidation level")
            object.__setattr__(self, "entry_invalidation_price", level)
        target_prices = tuple(sign * row.price for row in self.exit.targets)
        if target_prices != tuple(sorted(set(target_prices))):
            raise ResearchError("Targets must advance in the intended direction")


@dataclass(frozen=True, slots=True)
class Decision:
    symbol: str
    decision_ms: int
    code: str
    reasons: tuple[str, ...] = ()
    episode_id: str | None = None
    intent: TradeIntent | None = None


class RegimeModule(Protocol):
    module_id: str

    def evaluate(self, market: MarketSlice) -> str: ...


class FactorModule(Protocol):
    module_id: str

    def evaluate(self, market: MarketSlice, regime: str) -> Mapping: ...


class EntryModule(Protocol):
    module_id: str

    def evaluate(
        self, market: MarketSlice, regime: str, factors: Mapping[str, Mapping]
    ) -> EntrySignal | None: ...


class ExitModule(Protocol):
    module_id: str

    def evaluate(self, market: MarketSlice, entry: EntrySignal) -> ExitPlan: ...


class Strategy(Protocol):
    spec: StrategySpec

    def evaluate(self, market: MarketSlice) -> tuple[Decision, ...]: ...

    def reset(self, symbol: str) -> None: ...


@dataclass(frozen=True, slots=True)
class ComposedStrategy:
    spec: StrategySpec
    regime: RegimeModule
    factors: tuple[FactorModule, ...]
    entry: EntryModule
    exit: ExitModule

    def __post_init__(self):
        object.__setattr__(self, "factors", tuple(self.factors))
        if (
            self.regime.module_id,
            tuple(f.module_id for f in self.factors),
            self.entry.module_id,
            self.exit.module_id,
        ) != (self.spec.regime, self.spec.factors, self.spec.entry, self.spec.exit):
            raise ResearchError("Strategy implementation differs from its spec")

    def reset(self, symbol):
        """Composed modules are stateless; stateful strategies implement Strategy directly."""

    def accepts_decision_time(self, decision_ms):
        accepts = getattr(self.entry, "accepts_decision_time", None)
        return accepts is None or accepts(decision_ms)

    @exact
    def evaluate(self, market):
        regime = self.regime.evaluate(market)
        factors = MappingProxyType(
            {module.module_id: freeze(module.evaluate(market, regime)) for module in self.factors}
        )
        entry = self.entry.evaluate(market, regime, factors)
        if entry is None:
            return ()
        if (entry.symbol, entry.decision_ms) != (market.symbol, market.decision_ms):
            raise ResearchError("Entry module returned a different decision coordinate")
        entry = replace(entry, regime=regime)
        intent = TradeIntent(entry, self.exit.evaluate(market, entry))
        return (
            Decision(
                market.symbol,
                market.decision_ms,
                "EXECUTABLE",
                episode_id=entry.signal_id,
                intent=intent,
            ),
        )
