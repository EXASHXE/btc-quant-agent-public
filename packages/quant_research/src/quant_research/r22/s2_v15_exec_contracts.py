"""Shared V1.5 execution contracts, risk parameters, action menus, and schemas.

Implements the unified Research 2.2 S2 V1.5 execution contract (ADJUDICATION_V15.md &
S2_HYBRID_ML_PLAN.md) across ETHUSDT, BTCUSDT, and SOLUSDT independently:
  - Starting capital: 10,000 USDT; risk budget: 1% pre-order NAV (100 USDT L2 reference)
  - Hard stop: 1.5 x completed ATR_4H(14) frozen from signal close, 3x max leverage
  - Effective-dated MECH order filters (including SOL_ORDER_FILTER_SCHEDULE), lot rounding, margin checks
  - Activation: 1s; discretionary fills at first subsequent tradable 5m open; shared per-bar
    capacity budget = 10% of prior completed 5m bar volume (zero future volume, no backdating)
  - Entry cancellation after first eligible bar with 3s cancellation latency and late-fill protection
  - PROTECTIVE_FIRST / LOW_THEN_HIGH; BASE_PROXY (6.5 bp/side) and ADVERSE_PROXY (10 bp/side)
  - All R metrics normalized by original budget throughout.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from .._common import ZERO, D, ResearchError, decimal, digest
from .lifecycle import Execution, Scenario, Terms
from .market import DEV_CUTOFF_MS, DEV_START_MS, InstrumentFilterSchedule
from .replay_adapter import (
    ADVERSE_PROXY_COST,
    BASE_PROXY_COST,
    DEFAULT_CAPACITY_FRACTION,
    ExecutionCostSpec,
    IntrabarProbeOrder,
)
from .s2_mech_contracts import (
    DATA03_INVENTORY_SHA256,
    DATA03_MANIFEST_PATH,
    EVAL_START_MS,
    MECH_BASE_TERMS,
    MECH_ORDER_FILTER_SCHEDULES,
    MS_1H,
    MS_4H,
    MS_5M,
    MS_DAY,
    OOS_FOLD_STARTS_MS,
    OOS_FOLD_YEARS,
    SUPPORTED_ASSETS,
)

V15_SHARED_X0_CONTRACT_VERSION = "R22-V15-SHARED-X0-v1"
V15_EXIT_CONTRACT_VERSION = "R22-V15-EXIT-v1"
V15_BASE_COMMIT = "68cdbcc91415fcbf5b288de2a92a6aa51e193d10"

SHARED_X0_EVIDENCE_DIR = Path("/root/workspace/quant/evidence/PKG-R22-V15-SHARED-X0-20261216")
EXIT_EVIDENCE_DIR = Path("/root/workspace/quant/evidence/PKG-R22-V15-EXIT-20261216")
READONLY_H6_EVIDENCE_DIR = Path("/root/workspace/quant/evidence/PKG-R22-S2-H6-DEV-20261216")
READONLY_MECH_EVIDENCE_DIR = Path("/root/workspace/quant/evidence/PKG-R22-S2-MECH-SCREENS-20261216")

OOS_START_MS = int(datetime(2023, 1, 1, tzinfo=UTC).timestamp()) * 1000
STUB_2026_START_MS = int(datetime(2026, 1, 1, tzinfo=UTC).timestamp()) * 1000

V15_HORIZONS_HOURS: tuple[int, ...] = (4, 12, 24, 48)
V15_PRIMARY_HORIZONS_HOURS: tuple[int, ...] = (12, 24)
V15_SHIFTS_HOURS: tuple[int, ...] = (0, 2)

# Canonical 9-action menu (exact order required by PKG-R22-V15-SHARED-X0-v1)
V15_ACTIONS: tuple[str, ...] = (
    "FLAT",
    "LONG_4H",
    "LONG_12H",
    "LONG_24H",
    "LONG_48H",
    "SHORT_4H",
    "SHORT_12H",
    "SHORT_24H",
    "SHORT_48H",
)

# (side, horizon_hours) corresponding to V15_ACTIONS
V15_ACTION_SPECS: tuple[tuple[int, int], ...] = (
    (0, 0),
    (1, 4),
    (1, 12),
    (1, 24),
    (1, 48),
    (-1, 4),
    (-1, 12),
    (-1, 24),
    (-1, 48),
)

V15_ACTION_TO_IDX: MappingProxyType[str, int] = MappingProxyType(
    {name: idx for idx, name in enumerate(V15_ACTIONS)}
)
V15_SPEC_TO_IDX: MappingProxyType[tuple[int, int], int] = MappingProxyType(
    {spec: idx for idx, spec in enumerate(V15_ACTION_SPECS)}
)

V15_DEFAULT_INITIAL_CASH = D("10000")
V15_DEFAULT_RISK_FRACTION = D("0.01")
V15_DEFAULT_L2_BUDGET = D("100")
V15_DEFAULT_MAX_LEVERAGE = D("3.0")
V15_DEFAULT_STOP_ATR_MULT = D("1.5")
V15_DEFAULT_ACTIVATION_MS = 1_000
V15_DEFAULT_CANCEL_MS = 3_000
V15_DEFAULT_CAPACITY_FRACTION = DEFAULT_CAPACITY_FRACTION  # D("0.10")

# Purge allowance covering max 48H contractual window + latency + outage buffer (50h10m)
V15_PURGE_MS = 48 * MS_1H + 2 * MS_5M + 24 * MS_5M  # 50h10m = 180_600_000 ms

ExitKind = Literal["X0", "X1", "X2", "X3"]
ALLOWED_EXIT_KINDS: frozenset[str] = frozenset({"X0", "X1", "X2", "X3"})


@dataclass(frozen=True, slots=True)
class ExitPolicySpec:
    """Exit manager specification shared identically across L2 and L3 replays."""

    kind: ExitKind
    cap_hours: int
    trail_atr_mult: Decimal = V15_DEFAULT_STOP_ATR_MULT
    x2_channel_bars_4h: int = 12
    x2_partial_fraction: Decimal = D("0.5")
    x3_checkpoints_hours: tuple[int, ...] = (4, 8, 12, 16, 20)

    def __post_init__(self) -> None:
        if self.kind not in ALLOWED_EXIT_KINDS:
            raise ResearchError(f"Unsupported exit kind: {self.kind!r}")
        if type(self.cap_hours) is not int or self.cap_hours <= 0:
            raise ResearchError(f"cap_hours must be positive int, got {self.cap_hours!r}")
        if self.kind in ("X1", "X2", "X3") and self.cap_hours != 24:
            raise ResearchError(f"{self.kind} requires cap_hours=24, got {self.cap_hours}")
        if decimal(self.trail_atr_mult) <= ZERO:
            raise ResearchError("trail_atr_mult must be positive")
        if self.x2_channel_bars_4h < 1:
            raise ResearchError("x2_channel_bars_4h must be >= 1")
        if not ZERO < decimal(self.x2_partial_fraction) < D("1"):
            raise ResearchError("x2_partial_fraction must be in (0, 1)")

    @property
    def label(self) -> str:
        if self.kind == "X0":
            return f"X0@{self.cap_hours}H"
        return self.kind


X0_4H = ExitPolicySpec("X0", 4)
X0_12H = ExitPolicySpec("X0", 12)
X0_24H = ExitPolicySpec("X0", 24)
X0_48H = ExitPolicySpec("X0", 48)
X1_SPEC = ExitPolicySpec("X1", 24)
X2_SPEC = ExitPolicySpec("X2", 24)
X3_SPEC = ExitPolicySpec("X3", 24)


@dataclass(frozen=True, slots=True)
class V15ExecutionConfig:
    """Canonical V1.5 execution and risk contract configuration."""

    initial_cash: Decimal = V15_DEFAULT_INITIAL_CASH
    risk_fraction: Decimal = V15_DEFAULT_RISK_FRACTION
    max_leverage: Decimal = V15_DEFAULT_MAX_LEVERAGE
    stop_atr_mult: Decimal = V15_DEFAULT_STOP_ATR_MULT
    capacity_fraction: Decimal = V15_DEFAULT_CAPACITY_FRACTION
    activation_ms: int = V15_DEFAULT_ACTIVATION_MS
    cancel_ms: int = V15_DEFAULT_CANCEL_MS
    priority: Scenario = "PROTECTIVE_FIRST"
    probes: IntrabarProbeOrder = "LOW_THEN_HIGH"

    def __post_init__(self) -> None:
        if decimal(self.initial_cash) <= ZERO:
            raise ResearchError("initial_cash must be positive")
        if not ZERO < decimal(self.risk_fraction) <= D("0.25"):
            raise ResearchError("risk_fraction must be in (0, 0.25]")
        if decimal(self.max_leverage) <= ZERO:
            raise ResearchError("max_leverage must be positive")
        if decimal(self.stop_atr_mult) <= ZERO:
            raise ResearchError("stop_atr_mult must be positive")
        if not ZERO < decimal(self.capacity_fraction) <= D("1"):
            raise ResearchError("capacity_fraction must be in (0, 1]")
        if type(self.activation_ms) is not int or self.activation_ms < 0:
            raise ResearchError("activation_ms must be non-negative int")
        if type(self.cancel_ms) is not int or self.cancel_ms < 0:
            raise ResearchError("cancel_ms must be non-negative int")
        if self.priority not in ("PROTECTIVE_FIRST", "FUNDING_FIRST"):
            raise ResearchError(f"Unsupported priority: {self.priority!r}")
        if self.probes not in ("LOW_THEN_HIGH", "HIGH_THEN_LOW"):
            raise ResearchError(f"Unsupported probes: {self.probes!r}")

    def as_dict(self) -> dict[str, Any]:
        return {
            "initial_cash": str(self.initial_cash),
            "risk_fraction": str(self.risk_fraction),
            "l2_reference_budget": str(self.initial_cash * self.risk_fraction),
            "max_leverage": str(self.max_leverage),
            "stop_atr_mult": str(self.stop_atr_mult),
            "capacity_fraction": str(self.capacity_fraction),
            "activation_ms": self.activation_ms,
            "cancel_ms": self.cancel_ms,
            "priority": self.priority,
            "probes": self.probes,
            "entry_fill_rule": "first_subsequent_tradable_5m_open_after_activation",
            "entry_cancel_rule": "cancel_unmatched_after_first_eligible_bar_with_3s_latency",
            "capacity_rule": "10pct_prior_completed_5m_bar_volume_shared_conserved",
            "r_normalization": "original_budget",
        }

    def digest(self) -> str:
        return digest(self.as_dict())


@dataclass(frozen=True)
class V15AssetPath:
    """Resolved execution path for one (asset, cost_profile)."""

    asset: str
    terms: Terms
    filters: InstrumentFilterSchedule
    cost: ExecutionCostSpec = BASE_PROXY_COST
    config: V15ExecutionConfig = field(default_factory=V15ExecutionConfig)

    def __post_init__(self) -> None:
        if self.asset not in SUPPORTED_ASSETS:
            raise ResearchError(f"Unsupported asset: {self.asset!r}")
        if self.filters.instrument != self.asset:
            raise ResearchError("Filter schedule instrument mismatch")

    @property
    def execution(self) -> Execution:
        return self.cost.to_lifecycle_execution()

    @property
    def scenario_id(self) -> str:
        return digest(
            {
                "asset": self.asset,
                "terms": asdict(self.terms),
                "cost": self.cost.as_dict(),
                "config": self.config.as_dict(),
            }
        )


def make_v15_path(
    asset: str,
    *,
    cost: ExecutionCostSpec = BASE_PROXY_COST,
    config: V15ExecutionConfig | None = None,
) -> V15AssetPath:
    """Build canonical V1.5 asset path reusing MECH effective-dated order filters and base terms."""
    if asset not in SUPPORTED_ASSETS:
        raise ResearchError(f"Unsupported asset {asset!r}; expected one of {SUPPORTED_ASSETS}")
    cfg = config or V15ExecutionConfig()
    base = MECH_BASE_TERMS[asset]
    terms = Terms(
        tick=base.tick,
        lot=base.lot,
        initial=base.initial,
        maintenance=base.maintenance,
        activation_ms=cfg.activation_ms,
        cancel_ms=cfg.cancel_ms,
    )
    return V15AssetPath(
        asset=asset,
        terms=terms,
        filters=MECH_ORDER_FILTER_SCHEDULES[asset],
        cost=cost,
        config=cfg,
    )


def v15_cost_profiles() -> tuple[ExecutionCostSpec, ExecutionCostSpec]:
    return (BASE_PROXY_COST, ADVERSE_PROXY_COST)


@dataclass(frozen=True, slots=True)
class X2Diagnostics:
    """Detailed attribution for X2 (Resistance Partial-TP + Runner) on one episode."""

    channel_high: Decimal | None = None
    channel_low: Decimal | None = None
    raw_level: Decimal | None = None
    projected: bool = False
    target_level: Decimal | None = None
    entry_vwap: Decimal | None = None
    settled_qty: Decimal = ZERO
    partial_qty: Decimal = ZERO
    runner_qty: Decimal = ZERO
    skip_reason: str | None = None  # None | SKIP_INVALID_LEVEL | SKIP_COST_COVER | SKIP_LEG_FILTER
    partial_triggered: bool = False
    partial_trigger_ms: int | None = None
    partial_trigger_close: Decimal | None = None
    partial_filled_qty: Decimal = ZERO
    partial_fill_vwap: Decimal | None = None
    runner_armed: bool = False
    runner_armed_ms: int | None = None
    runner_exit_reason: str | None = None  # RUNNER_FLOOR | RUNNER_X1 | RUNNER_BOTH | TIME | PROTECTIVE | FORCED | TERMINAL
    runner_trigger_close: Decimal | None = None
    runner_exit_qty: Decimal = ZERO
    runner_exit_ref_vwap: Decimal | None = None
    runner_vwap_slippage_bps: Decimal | None = None  # signed adverse slippage vs entry_vwap in bps
    runner_trigger_slippage_bps: Decimal | None = None  # signed adverse slippage vs trigger_close in bps


@dataclass(frozen=True, slots=True)
class EpisodeResult:
    """Exact Decimal execution outcome for one single-episode replay (X0..X3)."""

    asset: str
    decision_ms: int
    side: int
    exit_label: str
    cost_name: str
    feasible: bool
    filled: bool
    stopped: bool
    unresolved_tail: bool
    mark_gap_exposed: bool
    unsupported_reason: str | None
    exit_reason: str
    budget: Decimal
    planned_qty: Decimal
    filled_qty: Decimal
    entry_ref: Decimal | None
    entry_vwap: Decimal | None
    stop: Decimal | None
    first_fill_ms: int | None
    resolution_ms: int  # -1 if unresolved_tail
    holding_ms: int
    blocked_slots: int
    gross_usdt: Decimal
    fees_usdt: Decimal
    impact_usdt: Decimal
    funding_usdt: Decimal
    net_usdt: Decimal
    gross_r: Decimal
    net_r: Decimal
    turnover_usdt: Decimal
    margin_ms: Decimal  # integral of initial_margin * dt_ms
    max_adverse_usdt: Decimal
    late_fill_qty: Decimal = ZERO
    capacity_clipped: bool = False
    x2_diag: X2Diagnostics | None = None
    free_decision_ms: int = 0
    # Chronological (time_ms, cash_after, qty_after) posting checkpoints for fast exact L3 NAV trace
    cash_qty_checkpoints: tuple[tuple[int, Decimal, Decimal], ...] = ()


__all__ = [
    "ADVERSE_PROXY_COST",
    "ALLOWED_EXIT_KINDS",
    "BASE_PROXY_COST",
    "DATA03_INVENTORY_SHA256",
    "DATA03_MANIFEST_PATH",
    "DEV_CUTOFF_MS",
    "DEV_START_MS",
    "EVAL_START_MS",
    "EXIT_EVIDENCE_DIR",
    "MECH_BASE_TERMS",
    "MECH_ORDER_FILTER_SCHEDULES",
    "MS_1H",
    "MS_4H",
    "MS_5M",
    "MS_DAY",
    "OOS_FOLD_STARTS_MS",
    "OOS_FOLD_YEARS",
    "OOS_START_MS",
    "READONLY_H6_EVIDENCE_DIR",
    "READONLY_MECH_EVIDENCE_DIR",
    "SHARED_X0_EVIDENCE_DIR",
    "STUB_2026_START_MS",
    "SUPPORTED_ASSETS",
    "V15_ACTIONS",
    "V15_ACTION_SPECS",
    "V15_ACTION_TO_IDX",
    "V15_BASE_COMMIT",
    "V15_DEFAULT_ACTIVATION_MS",
    "V15_DEFAULT_CANCEL_MS",
    "V15_DEFAULT_CAPACITY_FRACTION",
    "V15_DEFAULT_INITIAL_CASH",
    "V15_DEFAULT_L2_BUDGET",
    "V15_DEFAULT_MAX_LEVERAGE",
    "V15_DEFAULT_RISK_FRACTION",
    "V15_DEFAULT_STOP_ATR_MULT",
    "V15_EXIT_CONTRACT_VERSION",
    "V15_HORIZONS_HOURS",
    "V15_PRIMARY_HORIZONS_HOURS",
    "V15_PURGE_MS",
    "V15_SHARED_X0_CONTRACT_VERSION",
    "V15_SHIFTS_HOURS",
    "V15_SPEC_TO_IDX",
    "X0_4H",
    "X0_12H",
    "X0_24H",
    "X0_48H",
    "X1_SPEC",
    "X2_SPEC",
    "X3_SPEC",
    "EpisodeResult",
    "ExecutionCostSpec",
    "ExitKind",
    "ExitPolicySpec",
    "V15AssetPath",
    "V15ExecutionConfig",
    "X2Diagnostics",
    "make_v15_path",
    "v15_cost_profiles",
]
