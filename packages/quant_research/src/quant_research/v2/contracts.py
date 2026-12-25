"""Immutable inputs and outputs shared by discrete and panel-only research."""

import itertools
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from math import isfinite
from types import MappingProxyType

from .._common import DAY, ZERO, D, ResearchError, decimal, timestamp
from ..baseline_b2 import InstrumentModel
from ..exit_contract import TargetStage, TrailContract
from ..ml_research.empirical.contracts import EXEC_FRAME_MS, HOLDOUT_CUTOFF_MS
from ..ml_research.empirical.replay import ReplayedTradeOutcome as ExecutionTrace
from ..records import validate_symbol

INSTRUMENTS = MappingProxyType(
    {
        symbol: InstrumentModel(
            D(tick), D(step), D(minimum), minimum_price=D(tick), minimum_quantity=D(step)
        )
        for symbol, tick, step, minimum in (
            ("BTCUSDT", "0.10", "0.001", 50),
            ("ETHUSDT", "0.01", "0.001", 20),
            ("SOLUSDT", "0.01", "0.01", 5),
            ("LINKUSDT", "0.001", "0.01", 20),
        )
    }
)


class Pool(StrEnum):
    L1 = "L1"
    L2_FIRST_EXPOSURE = "L2_FIRST_EXPOSURE"
    L2_RECHECK = "L2_RECHECK"
    L3 = "L3"


class RiskBasis(StrEnum):
    UNIT = "1R_PER_TRADE"
    PORTFOLIO = "1R_TOTAL_PORTFOLIO"


@dataclass(frozen=True, slots=True)
class EntrySignal:
    signal_id: str
    strategy_id: str
    symbol: str
    decision_ms: int
    direction: int
    structural_invalidation_price: Decimal

    def __post_init__(self):
        validate_symbol(self.symbol)
        price = decimal(self.structural_invalidation_price)
        object.__setattr__(self, "structural_invalidation_price", price)
        if (
            not self.signal_id
            or not self.strategy_id
            or price <= 0
            or self.direction not in (-1, 1)
            or type(self.direction) is not int
            or timestamp(self.decision_ms) >= HOLDOUT_CUTOFF_MS
            or self.decision_ms % EXEC_FRAME_MS
        ):
            raise ResearchError("Invalid signal or holdout decision")


@dataclass(frozen=True, slots=True)
class ExitSpec:
    exit_id: str
    max_hold_ms: int
    targets: tuple[TargetStage, ...]
    residual_fraction: Decimal = ZERO
    breakeven_after: str | None = None
    trail: TrailContract | None = None
    checkpoints_ms: tuple[int, ...] = ()

    def __post_init__(self):
        object.__setattr__(self, "targets", tuple(self.targets))
        object.__setattr__(self, "checkpoints_ms", tuple(self.checkpoints_ms))
        multiples = tuple(t.r_multiple for t in self.targets)
        labels = {t.label for t in self.targets}
        if (
            not self.exit_id
            or self.checkpoints_ms
            or not self.targets
            or not timestamp(self.max_hold_ms)
            or self.max_hold_ms % EXEC_FRAME_MS
            or self.residual_fraction < 0
            or sum(t.fraction for t in self.targets) + self.residual_fraction != 1
            or any(t.fraction <= 0 or t.r_multiple <= 0 for t in self.targets)
            or multiples != tuple(sorted(set(multiples)))
            or len(labels) != len(self.targets)
            or self.breakeven_after is not None
            and self.breakeven_after not in labels
            or self.trail
            and (self.trail.activate_after not in labels or self.trail.frame != "1h")
        ):
            raise ResearchError("Invalid or unsupported exit schedule")


@dataclass(frozen=True, slots=True)
class ProtocolConfig:
    start_ms: int
    end_ms: int
    symbols: tuple[str, ...]
    frequency: str = "1h"

    def __post_init__(self):
        object.__setattr__(self, "symbols", tuple(self.symbols))
        if (
            not 0 <= timestamp(self.start_ms) < timestamp(self.end_ms) <= HOLDOUT_CUTOFF_MS
            or self.start_ms % DAY
            or self.end_ms % DAY
            or not self.symbols
            or len(set(self.symbols)) != len(self.symbols)
            or self.frequency not in ("1h", "4h", "1d")
        ):
            raise ResearchError("Invalid UTC calendar, frequency or symbols")


@dataclass(frozen=True, slots=True)
class CoverageReport:
    symbol: str
    expected_bars: int
    missing_opens: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class DailyPanel:
    """UTC day starts, retaining invalid dates to prevent resampling across gaps."""

    calendar_date: tuple[int, ...]
    valid_date: tuple[bool, ...]
    daily_net_r: tuple[float, ...]
    active_exposure: tuple[bool, ...]
    coverage_reason: tuple[str, ...]
    risk_basis: RiskBasis = RiskBasis.UNIT

    def __post_init__(self):
        for field in (
            "calendar_date",
            "valid_date",
            "daily_net_r",
            "active_exposure",
            "coverage_reason",
        ):
            object.__setattr__(self, field, tuple(getattr(self, field)))
        dates = self.calendar_date
        if (
            not dates
            or any(
                len(column) != len(dates)
                for column in (
                    self.valid_date,
                    self.daily_net_r,
                    self.active_exposure,
                    self.coverage_reason,
                )
            )
            or dates[0] < 0
            or dates[0] % DAY
            or dates[-1] >= HOLDOUT_CUTOFF_MS
            or any(b - a != DAY for a, b in itertools.pairwise(dates))
            or any(ok and not isfinite(r) for ok, r in zip(self.valid_date, self.daily_net_r))
        ):
            raise ResearchError("Invalid daily panel")


@dataclass(frozen=True, slots=True)
class RunResult:
    scenario: str
    risk_basis: RiskBasis
    panel: DailyPanel
    trades: tuple[ExecutionTrace, ...]
    rejected: tuple[tuple[str, str], ...]
    contributions: tuple[tuple[str, DailyPanel], ...] = ()


@dataclass(frozen=True, slots=True)
class GateResult:
    track: str
    risk_basis: RiskBasis
    checks: tuple[tuple[str, bool], ...]
    diagnostics: tuple[tuple[str, float | None], ...]
    portfolio_basis: RiskBasis | None = None

    @property
    def passed(self):
        return bool(self.checks) and all(value for _, value in self.checks)
