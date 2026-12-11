"""Multi-horizon BAR_MODELED_REPLAY engine composing costs, funding, simulator & validation."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from itertools import pairwise
from time import time_ns
from types import MappingProxyType

from ._common import (
    FRAMES,
    HOUR,
    ZERO,
    D,
    ResearchError,
    decimal,
    digest,
    digest_text,
    exact,
    jsonable,
    timestamp,
)
from .causal import round_grid
from .costs import CostModel, fill
from .exit_contract import ExitContract, common_stop_wrapper_hash
from .exp0_admission import (
    ENTRY_AXIS,
    RESULT_DOMAIN,
    SYNTHETIC_SCOPE,
    TIME_CAP_AXIS,
    AdmissionTrust,
    _load_tape,
    _object,
    domain_digest,
    public_key_bytes,
    sign_envelope,
    verify_admission,
    verify_envelope,
)
from .interfaces import Decision, ExitPlan, Strategy, Target, TradeIntent, TrailingRule
from .metrics import calculate_metrics
from .simulator import (
    NEXT_BAR_OPEN,
    PreparedSignals,
    SimulationConfig,
    SimulationResult,
    Simulator,
    Trade,
)
from .validation import SplitConfig, ValidationPlan, guard_research_window, split_chronologically

MULTI_HORIZON_REPLAY_SCHEMA = "QUANT_RESEARCH_MULTI_HORIZON_REPLAY_V1"
STAGED_EXIT_POLICY_SCHEMA = "QUANT_RESEARCH_STAGED_EXIT_POLICY_V1"
HORIZON_SPLIT_SCHEMA = "QUANT_RESEARCH_HORIZON_SPLIT_V1"
PARTITION_BINDING_SCHEMA = "QUANT_RESEARCH_PARTITION_BINDING_V1"

REPLAY_FIDELITY_BAR_MODELED = "BAR_MODELED_REPLAY"
REPLAY_FIDELITY_DISCLOSURE = (
    "5m OHLC bar-modeled fills, fixed maker/taker fee and adverse bps slippage schedule, "
    "and archived/proxy 8h funding marks. Does not constitute L2 orderbook/trade-sequence "
    "observed-cost execution (separately deferred) or observed-cost scientific qualification."
)
REPLAY_QUALIFICATION_PARTITIONED = "PARTITIONED_DEV_WF_BOUND"
REPLAY_QUALIFICATION_SYNTHETIC = "SYNTHETIC_NON_QUALIFYING"

INTRADAY = "INTRADAY"
SWING_SHORT = "SWING_SHORT"
SWING_MEDIUM = "SWING_MEDIUM"

FRICTION_STRESS_MULTIPLIERS: tuple[Decimal, ...] = (D("1.0"), D("1.5"), D("2.0"))
TIER_3_ALL_TAKER_LABEL = "tier_3_all_taker_18bps"
TIER_3_ALL_TAKER_COSTS = CostModel(
    taker_fee=D("0.0005"),
    entry_slippage_bps=D(4),
    exit_slippage_bps=D(4),
    entry_liquidity="TAKER",
    target_liquidity="TAKER",
    exit_liquidity="TAKER",
)


@dataclass(frozen=True, slots=True)
class HorizonSpec:
    """Canonical holding horizon envelope with matched purge & embargo floors."""

    bucket: str
    min_hold_hours: int
    max_hold_hours: int
    min_purge_hours: int
    min_embargo_hours: int

    def __post_init__(self):
        if (
            not self.bucket
            or type(self.min_hold_hours) is not int
            or type(self.max_hold_hours) is not int
            or type(self.min_purge_hours) is not int
            or type(self.min_embargo_hours) is not int
            or not (0 < self.min_hold_hours <= self.max_hold_hours)
            or self.min_purge_hours < self.max_hold_hours
            or self.min_embargo_hours < self.max_hold_hours
        ):
            raise ResearchError("Invalid HorizonSpec: purge and embargo must be >= max_hold_hours")

    @property
    def min_hold_ms(self) -> int:
        return self.min_hold_hours * HOUR

    @property
    def max_hold_ms(self) -> int:
        return self.max_hold_hours * HOUR

    @property
    def min_purge_ms(self) -> int:
        return self.min_purge_hours * HOUR

    @property
    def min_embargo_ms(self) -> int:
        return self.min_embargo_hours * HOUR

    def accepts_max_hold_ms(self, max_hold_ms: int) -> bool:
        return self.min_hold_ms <= max_hold_ms <= self.max_hold_ms


HORIZON_SPECS = MappingProxyType(
    {
        INTRADAY: HorizonSpec(
            bucket=INTRADAY,
            min_hold_hours=4,
            max_hold_hours=12,
            min_purge_hours=12,
            min_embargo_hours=12,
        ),
        SWING_SHORT: HorizonSpec(
            bucket=SWING_SHORT,
            min_hold_hours=24,
            max_hold_hours=48,
            min_purge_hours=48,
            min_embargo_hours=48,
        ),
        SWING_MEDIUM: HorizonSpec(
            bucket=SWING_MEDIUM,
            min_hold_hours=72,
            max_hold_hours=120,
            min_purge_hours=120,
            min_embargo_hours=120,
        ),
    }
)


def get_horizon_spec(bucket: str) -> HorizonSpec:
    spec = HORIZON_SPECS.get(bucket)
    if spec is None:
        raise ResearchError(f"Unsupported horizon bucket: {bucket}")
    return spec


def classify_horizon_bucket(max_hold_ms: int) -> str:
    """Classify a max_hold_ms into its canonical horizon bucket, failing closed if out of range."""
    for bucket, spec in HORIZON_SPECS.items():
        if spec.accepts_max_hold_ms(max_hold_ms):
            return bucket
    raise ResearchError(
        f"Holding horizon {max_hold_ms} ms does not fit INTRADAY (4-12h), "
        f"SWING_SHORT (24-48h), or SWING_MEDIUM (72-120h)"
    )


@dataclass(frozen=True, slots=True)
class HorizonValidationPlan:
    """Chronological validation split enforcing horizon-matched purge and embargo >= max_hold_hours."""

    horizon_bucket: str
    required_max_hold_hours: int
    purge_hours: int
    embargo_hours: int
    plan: ValidationPlan
    dataset_manifest_hash: str | None = None
    strategy_spec_hash: str | None = None
    execution_delay_ms: int = 0
    schema_version: str = HORIZON_SPLIT_SCHEMA

    def __post_init__(self):
        spec = get_horizon_spec(self.horizon_bucket)
        required_hours = max(spec.max_hold_hours, self.required_max_hold_hours)
        timestamp(self.execution_delay_ms)
        if self.dataset_manifest_hash is not None:
            digest_text(self.dataset_manifest_hash)
        if self.strategy_spec_hash is not None:
            digest_text(self.strategy_spec_hash)
        if self.purge_hours < required_hours or self.embargo_hours < required_hours:
            raise ResearchError(
                f"Horizon {self.horizon_bucket} requires purge & embargo >= {required_hours}h "
                f"(got purge={self.purge_hours}h, embargo={self.embargo_hours}h)"
            )
        assert_horizon_purge_embargo(
            self.plan,
            horizon_bucket=self.horizon_bucket,
            max_hold_hours=required_hours,
            execution_delay_ms=self.execution_delay_ms,
        )

    @property
    def split_id(self) -> str:
        return self.plan.split_id


@dataclass(frozen=True, slots=True)
class PartitionBinding:
    """Pre-simulation binding of a replay window to a permitted DEV/WF ValidationPlan partition."""

    partition: str
    selected_window_start_ms: int
    selected_window_end_ms: int
    simulation_start_ms: int
    simulation_end_ms: int
    split_id: str
    dataset_manifest_hash: str
    strategy_spec_hash: str
    horizon_bucket: str
    required_max_hold_hours: int
    execution_delay_ms: int
    holdout_seal: str
    final_holdout_status: str = "SEALED"
    qualification_status: str = REPLAY_QUALIFICATION_PARTITIONED
    schema_version: str = PARTITION_BINDING_SCHEMA


def assert_horizon_purge_embargo(
    plan: ValidationPlan,
    *,
    horizon_bucket: str,
    max_hold_hours: int | None = None,
    execution_delay_ms: int = 0,
) -> None:
    """Verify a ValidationPlan satisfies horizon-matched purge & embargo >= horizon + execution_delay."""
    spec = get_horizon_spec(horizon_bucket)
    timestamp(execution_delay_ms)
    required_hours = max(spec.max_hold_hours, max_hold_hours or 0)
    required_ms = required_hours * HOUR + execution_delay_ms
    if plan.config.purge_ms < required_ms:
        raise ResearchError(
            f"Purge {plan.config.purge_ms // HOUR}h ({plan.config.purge_ms}ms) is smaller than "
            f"required {required_hours}h + {execution_delay_ms}ms execution delay for "
            f"{horizon_bucket}; intraday purge assumptions cannot be inherited"
        )
    if plan.config.embargo_ms < required_ms:
        raise ResearchError(
            f"Embargo {plan.config.embargo_ms // HOUR}h ({plan.config.embargo_ms}ms) is smaller than "
            f"required {required_hours}h + {execution_delay_ms}ms execution delay for "
            f"{horizon_bucket}; intraday embargo assumptions cannot be inherited"
        )
    ordered_dev = (plan.train, *plan.walk_forward)
    for earlier, later in pairwise(ordered_dev):
        if later.start_ms - earlier.end_ms < plan.config.purge_ms + plan.config.embargo_ms:
            raise ResearchError("Adjacent development windows violate horizon purge + embargo gap")
    if plan.final_holdout.start_ms - ordered_dev[-1].end_ms < required_ms:
        raise ResearchError("Final holdout boundary violates horizon purge requirement")


def bind_validation_plan_to_replay(
    *,
    validation_plan: HorizonValidationPlan,
    partition: str | None,
    config: SimulationConfig,
    horizon_bucket: str,
    dataset_manifest_hash: str | None,
    actual_spec_hash: str,
    expected_spec_hash: str | None = None,
    label_horizon_hours: int | None = None,
) -> PartitionBinding:
    """Enforce chronological, partition, manifest, spec, and horizon binding BEFORE simulation."""
    if not isinstance(validation_plan, HorizonValidationPlan):
        raise ResearchError("Expected a HorizonValidationPlan")
    if not partition or not isinstance(partition, str):
        raise ResearchError("Explicit permitted DEV/WF partition name is required when binding a ValidationPlan")
    if validation_plan.horizon_bucket != horizon_bucket:
        raise ResearchError(
            f"Validation plan horizon {validation_plan.horizon_bucket} != {horizon_bucket}"
        )

    effective_manifest = dataset_manifest_hash or validation_plan.dataset_manifest_hash
    if effective_manifest is None:
        raise ResearchError("dataset_manifest_hash is required to bind a ValidationPlan to replay")
    digest_text(effective_manifest)
    if (
        validation_plan.dataset_manifest_hash is not None
        and validation_plan.dataset_manifest_hash != effective_manifest
    ):
        raise ResearchError(
            "Dataset manifest hash mismatch between ValidationPlan and replay call"
        )

    digest_text(actual_spec_hash)
    if expected_spec_hash is not None:
        digest_text(expected_spec_hash)
        if actual_spec_hash != expected_spec_hash:
            raise ResearchError("Strategy spec hash mismatch against expected_spec_hash")
    if (
        validation_plan.strategy_spec_hash is not None
        and validation_plan.strategy_spec_hash != actual_spec_hash
    ):
        raise ResearchError(
            "Strategy spec hash mismatch between ValidationPlan and replayed strategy"
        )

    spec = get_horizon_spec(horizon_bucket)
    if label_horizon_hours is not None and (
        type(label_horizon_hours) is not int or label_horizon_hours <= 0
    ):
        raise ResearchError("label_horizon_hours must be a positive integer when provided")
    required_hours = max(
        spec.max_hold_hours,
        validation_plan.required_max_hold_hours,
        label_horizon_hours or 0,
    )
    execution_delay_ms = config.entry_delay_bars * FRAMES["5m"]
    assert_horizon_purge_embargo(
        validation_plan.plan,
        horizon_bucket=horizon_bucket,
        max_hold_hours=required_hours,
        execution_delay_ms=execution_delay_ms,
    )

    # Fails closed for final_holdout / final-holdout and unknown partition names.
    selected = validation_plan.plan.select(partition)
    holdout = validation_plan.plan.final_holdout
    if config.start_ms < holdout.end_ms and config.end_ms > holdout.start_ms:
        raise ResearchError("Simulation window overlaps the sealed final holdout of ValidationPlan")
    if config.start_ms < selected.start_ms or config.end_ms > selected.end_ms:
        raise ResearchError(
            f"Simulation window [{config.start_ms}, {config.end_ms}] lies outside permitted "
            f"ValidationPlan partition '{partition}' [{selected.start_ms}, {selected.end_ms}]"
        )

    sealed = validation_plan.plan.sealed_metadata(effective_manifest, actual_spec_hash, partition)
    return PartitionBinding(
        partition=partition,
        selected_window_start_ms=selected.start_ms,
        selected_window_end_ms=selected.end_ms,
        simulation_start_ms=config.start_ms,
        simulation_end_ms=config.end_ms,
        split_id=validation_plan.split_id,
        dataset_manifest_hash=effective_manifest,
        strategy_spec_hash=actual_spec_hash,
        horizon_bucket=horizon_bucket,
        required_max_hold_hours=required_hours,
        execution_delay_ms=execution_delay_ms,
        holdout_seal=sealed["holdout_seal"],
        final_holdout_status=sealed["final_holdout_status"],
        qualification_status=REPLAY_QUALIFICATION_PARTITIONED,
    )


def build_horizon_validation_plan(
    *,
    horizon_bucket: str,
    utc_boundaries: Sequence[str] | None = None,
    start_ms: int | None = None,
    end_ms: int | None = None,
    train_ms: int | None = None,
    walk_forward_ms: int | None = None,
    holdout_ms: int | None = None,
    max_hold_hours: int | None = None,
    purge_hours: int | None = None,
    embargo_hours: int | None = None,
    dataset_manifest_hash: str | None = None,
    strategy_spec_hash: str | None = None,
    execution_delay_ms: int = 0,
) -> HorizonValidationPlan:
    """Build a chronological ValidationPlan with purge and embargo >= max_holding_hours + delay."""
    spec = get_horizon_spec(horizon_bucket)
    timestamp(execution_delay_ms)
    required_hours = max(spec.max_hold_hours, max_hold_hours or 0)
    delay_hours_ceil = (execution_delay_ms + HOUR - 1) // HOUR if execution_delay_ms else 0
    min_required_hours = required_hours + delay_hours_ceil
    effective_purge_hours = min_required_hours if purge_hours is None else purge_hours
    effective_embargo_hours = min_required_hours if embargo_hours is None else embargo_hours
    if (
        type(effective_purge_hours) is not int
        or type(effective_embargo_hours) is not int
        or effective_purge_hours < min_required_hours
        or effective_embargo_hours < min_required_hours
    ):
        raise ResearchError(
            f"Horizon {horizon_bucket} requires integer purge_hours and embargo_hours >= {min_required_hours}h"
        )
    purge_ms = effective_purge_hours * HOUR
    embargo_ms = effective_embargo_hours * HOUR

    if utc_boundaries is not None:
        config = SplitConfig.from_calendar(
            tuple(utc_boundaries),
            purge_ms=purge_ms,
            embargo_ms=embargo_ms,
        )
    else:
        if None in (start_ms, end_ms, train_ms, walk_forward_ms, holdout_ms):
            raise ResearchError(
                "Provide either utc_boundaries or (start_ms, end_ms, train_ms, walk_forward_ms, holdout_ms)"
            )
        config = SplitConfig(
            start_ms=start_ms,
            end_ms=end_ms,
            train_ms=train_ms,
            walk_forward_ms=walk_forward_ms,
            holdout_ms=holdout_ms,
            purge_ms=purge_ms,
            embargo_ms=embargo_ms,
        )
    plan = split_chronologically(config)
    return HorizonValidationPlan(
        horizon_bucket=horizon_bucket,
        required_max_hold_hours=required_hours,
        purge_hours=effective_purge_hours,
        embargo_hours=effective_embargo_hours,
        plan=plan,
        dataset_manifest_hash=dataset_manifest_hash,
        strategy_spec_hash=strategy_spec_hash,
        execution_delay_ms=execution_delay_ms,
    )


@dataclass(frozen=True, slots=True)
class StagedExitStage:
    """One versioned partial take-profit stage in R-multiples."""

    label: str
    r_multiple: Decimal
    fraction: Decimal

    def __post_init__(self):
        object.__setattr__(self, "r_multiple", decimal(self.r_multiple))
        object.__setattr__(self, "fraction", decimal(self.fraction))
        if not self.label or self.r_multiple <= 0 or not (ZERO < self.fraction <= D(1)):
            raise ResearchError("Invalid staged exit stage")


DEFAULT_TRAIL_ATR_MULTIPLIER = D("2.0")
DEFAULT_TICK = D("0.01")


@dataclass(frozen=True, slots=True)
class StagedExitPolicy:
    """Versioned staged partial exits (TP1/TP2/runner), trailing stop, hard stop & time exit."""

    policy_id: str
    version: str
    horizon_bucket: str
    max_hold_hours: int
    stages: tuple[StagedExitStage, ...]
    runner_fraction: Decimal = ZERO
    trailing_activate_after: str | None = None
    breakeven_on_activate: bool = True
    trail_frame: str = "4h"
    trail_atr_period: int = 14
    trail_atr_multiplier: Decimal = DEFAULT_TRAIL_ATR_MULTIPLIER
    include_confirmed_pivot: bool = False
    pivot_buffer_atr: Decimal = ZERO
    schema_version: str = STAGED_EXIT_POLICY_SCHEMA

    def __post_init__(self):
        spec = get_horizon_spec(self.horizon_bucket)
        if type(self.max_hold_hours) is not int or not spec.accepts_max_hold_ms(
            self.max_hold_hours * HOUR
        ):
            raise ResearchError(
                f"max_hold_hours={self.max_hold_hours} does not fit {self.horizon_bucket}"
            )
        object.__setattr__(self, "stages", tuple(self.stages))
        object.__setattr__(self, "runner_fraction", decimal(self.runner_fraction))
        object.__setattr__(self, "trail_atr_multiplier", decimal(self.trail_atr_multiplier))
        object.__setattr__(self, "pivot_buffer_atr", decimal(self.pivot_buffer_atr))
        if not self.policy_id or not self.version:
            raise ResearchError("policy_id and version are required")
        if not self.stages:
            raise ResearchError("At least one staged exit target is required")
        if any(not isinstance(stage, StagedExitStage) for stage in self.stages):
            raise ResearchError("Expected StagedExitStage entries")
        stage_r = tuple(stage.r_multiple for stage in self.stages)
        if stage_r != tuple(sorted(set(stage_r))):
            raise ResearchError("Staged exit R multiples must be strictly increasing")
        if len({stage.label for stage in self.stages}) != len(self.stages):
            raise ResearchError("Staged exit labels must be unique")
        total_fraction = sum((stage.fraction for stage in self.stages), ZERO) + self.runner_fraction
        if self.runner_fraction < 0 or total_fraction != D(1):
            raise ResearchError("Stage fractions plus runner_fraction must sum exactly to 1")
        if self.trailing_activate_after is not None:
            if self.trailing_activate_after not in {stage.label for stage in self.stages}:
                raise ResearchError("trailing_activate_after must reference a stage label")
            if self.trail_frame not in FRAMES or self.trail_atr_period < 1 or self.trail_atr_multiplier <= 0:
                raise ResearchError("Invalid trailing stop parameters")

    @property
    def policy_hash(self) -> str:
        return digest(self)

    @exact
    def build_exit_plan(
        self,
        *,
        ref_entry: Decimal,
        hard_stop: Decimal,
        risk_per_base: Decimal,
        sign: int,
        tick: Decimal = DEFAULT_TICK,
    ) -> ExitPlan:
        """Build an ExitPlan adhering to this versioned staged exit policy."""
        if sign not in (1, -1):
            raise ResearchError("sign must be +1 or -1")
        ref_entry = decimal(ref_entry)
        hard_stop = decimal(hard_stop)
        risk_per_base = decimal(risk_per_base)
        tick = decimal(tick)
        nominal_risk = sign * (ref_entry - hard_stop)
        if nominal_risk <= 0 or hard_stop <= 0 or risk_per_base <= 0:
            raise ResearchError("Invalid stop geometry for staged exit plan")
        targets = tuple(
            Target(
                stage.label,
                round_grid(ref_entry + sign * stage.r_multiple * nominal_risk, tick, up=(sign < 0)),
                stage.fraction,
            )
            for stage in self.stages
        )
        trailing = (
            TrailingRule(
                activate_after_target=self.trailing_activate_after,
                breakeven_on_activate=self.breakeven_on_activate,
                trail_frame=self.trail_frame,
                atr_period=self.trail_atr_period,
                atr_multiplier=self.trail_atr_multiplier,
                include_confirmed_pivot=self.include_confirmed_pivot,
                pivot_buffer_atr=self.pivot_buffer_atr,
                tick=tick,
            )
            if self.trailing_activate_after is not None
            else None
        )
        return ExitPlan(
            hard_stop=hard_stop,
            targets=targets,
            risk_per_base=risk_per_base,
            max_hold_ms=self.max_hold_hours * HOUR,
            trailing=trailing,
        )


INTRADAY_STAGED_EXIT_V1 = StagedExitPolicy(
    policy_id="INTRADAY_STAGED_EXIT_V1",
    version="1",
    horizon_bucket=INTRADAY,
    max_hold_hours=12,
    stages=(
        StagedExitStage("TP1", D("1.20"), D("0.50")),
        StagedExitStage("TP2", D("2.20"), D("0.30")),
    ),
    runner_fraction=D("0.20"),
    trailing_activate_after="TP1",
    breakeven_on_activate=True,
    trail_frame="15m",
    trail_atr_period=14,
    trail_atr_multiplier=D("1.80"),
)

SWING_SHORT_STAGED_EXIT_V1 = StagedExitPolicy(
    policy_id="SWING_SHORT_STAGED_EXIT_V1",
    version="1",
    horizon_bucket=SWING_SHORT,
    max_hold_hours=48,
    stages=(
        StagedExitStage("TP1", D("1.50"), D("0.50")),
        StagedExitStage("TP2", D("2.80"), D("0.30")),
    ),
    runner_fraction=D("0.20"),
    trailing_activate_after="TP1",
    breakeven_on_activate=True,
    trail_frame="1h",
    trail_atr_period=14,
    trail_atr_multiplier=D("2.00"),
)

SWING_MEDIUM_STAGED_EXIT_V1 = StagedExitPolicy(
    policy_id="SWING_MEDIUM_STAGED_EXIT_V1",
    version="1",
    horizon_bucket=SWING_MEDIUM,
    max_hold_hours=120,
    stages=(
        StagedExitStage("TP1", D("1.50"), D("0.50")),
        StagedExitStage("TP2", D("3.00"), D("0.30")),
    ),
    runner_fraction=D("0.20"),
    trailing_activate_after="TP1",
    breakeven_on_activate=True,
    trail_frame="4h",
    trail_atr_period=14,
    trail_atr_multiplier=D("2.25"),
)


@dataclass(frozen=True, slots=True)
class FundingReconciliation:
    """Exact funding debit vs signed funding reconciliation across 8h settled crossings."""

    crossing_count: int
    adverse_crossing_count: int
    favorable_crossing_count: int
    zero_crossing_count: int
    mark_proxy_crossing_count: int
    adverse_funding_debit_usdt: Decimal
    favorable_funding_credit_usdt: Decimal
    signed_funding_pnl_usdt: Decimal
    signed_reconciliation_delta_usdt: Decimal
    reconciliation_exact: bool


@exact
def reconcile_trade_funding(trade: Trade) -> FundingReconciliation:
    """Compute adverse funding debit and exact signed funding reconciliation for one trade."""
    adverse_debit = ZERO
    favorable_credit = ZERO
    signed_total = ZERO
    adverse_count = favorable_count = zero_count = proxy_count = 0
    for row in trade.funding:
        signed_total += row.cashflow
        if row.cashflow < 0:
            adverse_debit += -row.cashflow
            adverse_count += 1
        elif row.cashflow > 0:
            favorable_credit += row.cashflow
            favorable_count += 1
        else:
            zero_count += 1
        if row.mark_basis != "ARCHIVED_MARK":
            proxy_count += 1
    # Conservative adverse-only funding PnL is -adverse_debit.
    # Signed reconciliation delta = signed_total - (-adverse_debit) == favorable_credit.
    delta = signed_total + adverse_debit
    exact_match = (signed_total == favorable_credit - adverse_debit) and (
        signed_total == trade.funding_pnl
    )
    return FundingReconciliation(
        crossing_count=len(trade.funding),
        adverse_crossing_count=adverse_count,
        favorable_crossing_count=favorable_count,
        zero_crossing_count=zero_count,
        mark_proxy_crossing_count=proxy_count,
        adverse_funding_debit_usdt=adverse_debit,
        favorable_funding_credit_usdt=favorable_credit,
        signed_funding_pnl_usdt=signed_total,
        signed_reconciliation_delta_usdt=delta,
        reconciliation_exact=exact_match,
    )


@exact
def aggregate_funding_reconciliation(trades: Sequence[Trade]) -> FundingReconciliation:
    """Aggregate adverse funding debit and signed funding reconciliation across trades."""
    per_trade = tuple(reconcile_trade_funding(trade) for trade in trades)
    adverse_debit = sum((row.adverse_funding_debit_usdt for row in per_trade), ZERO)
    favorable_credit = sum((row.favorable_funding_credit_usdt for row in per_trade), ZERO)
    signed_total = sum((row.signed_funding_pnl_usdt for row in per_trade), ZERO)
    delta = signed_total + adverse_debit
    exact_match = all(row.reconciliation_exact for row in per_trade) and (
        signed_total == favorable_credit - adverse_debit
    )
    return FundingReconciliation(
        crossing_count=sum(row.crossing_count for row in per_trade),
        adverse_crossing_count=sum(row.adverse_crossing_count for row in per_trade),
        favorable_crossing_count=sum(row.favorable_crossing_count for row in per_trade),
        zero_crossing_count=sum(row.zero_crossing_count for row in per_trade),
        mark_proxy_crossing_count=sum(row.mark_proxy_crossing_count for row in per_trade),
        adverse_funding_debit_usdt=adverse_debit,
        favorable_funding_credit_usdt=favorable_credit,
        signed_funding_pnl_usdt=signed_total,
        signed_reconciliation_delta_usdt=delta,
        reconciliation_exact=exact_match,
    )


@dataclass(frozen=True, slots=True)
class TradeExitAudit:
    """Per-trade execution exit audit including staged partials, trailing, gap stops & time exits."""

    signal_id: str
    symbol: str
    direction: str
    opened_ms: int
    closed_ms: int
    holding_hours: Decimal
    exit_reasons: tuple[str, ...]
    partial_exit_count: int
    trailing_stop_exit: bool
    breakeven_stop_exit: bool
    hard_stop_exit: bool
    time_exit: bool
    window_end_censored: bool
    stop_gap_adverse_price_delta: Decimal
    funding: FundingReconciliation
    gross_r: Decimal
    signed_net_r: Decimal
    adverse_funding_net_r: Decimal
    signed_vs_adverse_delta_r: Decimal


@exact
def audit_trade_exit(trade: Trade) -> TradeExitAudit:
    """Inspect a realized Trade for staged partials, trailing/hard/time exits, gap pricing & funding."""
    sign = trade.intent.entry.sign
    reasons = tuple(row.reason for row in trade.exits)
    target_labels = {target.label for target in trade.intent.exit.targets}
    partial_count = sum(1 for row in trade.exits if row.reason in target_labels)
    hard_stop_exit = any(row.reason == "HARD_STOP" for row in trade.exits)
    trailing_stop_exit = any(row.reason == "TRAILING_STOP" for row in trade.exits)
    breakeven_stop_exit = any(row.reason == "BREAKEVEN_STOP" for row in trade.exits)
    time_exit = any(row.reason == "TIME_EXIT" for row in trade.exits)
    window_end_censored = trade.exits[-1].reason == "WINDOW_END"

    gap_delta = ZERO
    for row in trade.exits:
        if row.reason == "HARD_STOP":
            # If bar.open gapped through hard_stop, reference_price is worse than planned hard_stop.
            adverse_gap = sign * (trade.intent.exit.hard_stop - row.reference_price)
            gap_delta = max(gap_delta, adverse_gap)

    funding_rec = reconcile_trade_funding(trade)
    gross_r = trade.gross_pnl / trade.initial_risk
    adverse_net_pnl = (
        trade.gross_pnl - trade.fees - trade.slippage - funding_rec.adverse_funding_debit_usdt
    )
    adverse_net_r = adverse_net_pnl / trade.initial_risk
    return TradeExitAudit(
        signal_id=trade.intent.entry.signal_id,
        symbol=trade.intent.entry.symbol,
        direction=trade.intent.entry.direction,
        opened_ms=trade.opened.time_ms,
        closed_ms=trade.closed_ms,
        holding_hours=D(trade.closed_ms - trade.opened.time_ms) / D(HOUR),
        exit_reasons=reasons,
        partial_exit_count=partial_count,
        trailing_stop_exit=trailing_stop_exit,
        breakeven_stop_exit=breakeven_stop_exit,
        hard_stop_exit=hard_stop_exit,
        time_exit=time_exit,
        window_end_censored=window_end_censored,
        stop_gap_adverse_price_delta=gap_delta,
        funding=funding_rec,
        gross_r=gross_r,
        signed_net_r=trade.net_r,
        adverse_funding_net_r=adverse_net_r,
        signed_vs_adverse_delta_r=trade.net_r - adverse_net_r,
    )


@exact
def scale_cost_model(base_costs: CostModel, multiplier: Decimal) -> CostModel:
    """Scale maker/taker fees and entry/exit slippage bps by a positive stress multiplier."""
    multiplier = decimal(multiplier)
    if multiplier <= 0:
        raise ResearchError("Friction stress multiplier must be positive")
    return CostModel(
        maker_fee=base_costs.maker_fee * multiplier,
        taker_fee=base_costs.taker_fee * multiplier,
        entry_slippage_bps=base_costs.entry_slippage_bps * multiplier,
        exit_slippage_bps=base_costs.exit_slippage_bps * multiplier,
        entry_liquidity=base_costs.entry_liquidity,
        target_liquidity=base_costs.target_liquidity,
        exit_liquidity=base_costs.exit_liquidity,
    )


@exact
def reprice_trade_friction(trade: Trade, scaled_costs: CostModel) -> Trade:
    """Re-price fees and slippage for one fixed episode holding timestamps, refs & funding fixed."""
    sign = trade.intent.entry.sign
    target_labels = {target.label for target in trade.intent.exit.targets}
    opened = fill(
        scaled_costs,
        time_ms=trade.opened.time_ms,
        sign=sign,
        quantity=trade.opened.quantity,
        reference_price=trade.opened.reference_price,
        reason=trade.opened.reason,
        entry=True,
    )
    exits = tuple(
        fill(
            scaled_costs,
            time_ms=row.time_ms,
            sign=sign,
            quantity=row.quantity,
            reference_price=row.reference_price,
            reason=row.reason,
            target=row.reason in target_labels,
        )
        for row in trade.exits
    )
    fees = opened.fee + sum((row.fee for row in exits), ZERO)
    slippage = opened.slippage + sum((row.slippage for row in exits), ZERO)
    net_pnl = trade.gross_pnl - fees - slippage + trade.funding_pnl
    return Trade(
        intent=trade.intent,
        opened=opened,
        exits=exits,
        funding=trade.funding,
        initial_risk=trade.initial_risk,
        gross_pnl=trade.gross_pnl,
        fees=fees,
        slippage=slippage,
        funding_pnl=trade.funding_pnl,
        net_pnl=net_pnl,
        net_r=net_pnl / trade.initial_risk,
    )


@dataclass(frozen=True, slots=True)
class FrictionStressScenario:
    """Fixed-episode cost stress with signed settlement and stressed debit reported separately."""

    multiplier: Decimal
    label: str
    costs: CostModel
    trade_count: int
    episode_ids: tuple[str, ...]
    fixed_episode_parity: bool
    gross_pnl_usdt: Decimal
    fees_usdt: Decimal
    slippage_usdt: Decimal
    funding_reconciliation: FundingReconciliation
    signed_net_pnl_usdt: Decimal
    signed_cumulative_net_r: Decimal
    signed_net_expectancy_r: Decimal | None
    stressed_adverse_funding_debit_usdt: Decimal
    adverse_funding_net_pnl_usdt: Decimal
    adverse_funding_cumulative_net_r: Decimal
    adverse_funding_net_expectancy_r: Decimal | None
    ledger_hash: str
    result: SimulationResult


@exact
def run_fixed_episode_friction_stress(
    baseline_result: SimulationResult,
    *,
    multipliers: Sequence[Decimal] = FRICTION_STRESS_MULTIPLIERS,
) -> dict[str, FrictionStressScenario]:
    """Reprice fixed episodes at the requested multipliers and the 18 bps all-taker rung."""
    mults = tuple(decimal(m) for m in multipliers)
    if not mults or any(m <= 0 for m in mults):
        raise ResearchError("Friction stress multipliers must be nonempty and positive")
    baseline_ids = tuple(trade.intent.entry.signal_id for trade in baseline_result.trades)
    funding_rec = aggregate_funding_reconciliation(baseline_result.trades)
    adverse_debits = tuple(
        reconcile_trade_funding(trade).adverse_funding_debit_usdt
        for trade in baseline_result.trades
    )
    rungs = [
        (
            f"{format(mult.normalize(), 'f')}x",
            mult,
            scale_cost_model(baseline_result.config.costs, mult),
        )
        for mult in mults
    ]
    # Tier 3 is an absolute execution-cost schedule with the baseline funding debit.
    rungs.append((TIER_3_ALL_TAKER_LABEL, D(1), TIER_3_ALL_TAKER_COSTS))
    scenarios: dict[str, FrictionStressScenario] = {}
    for label, mult, costs in rungs:
        repriced_trades = tuple(
            reprice_trade_friction(trade, costs) for trade in baseline_result.trades
        )
        stressed_result = replace(
            baseline_result,
            config=replace(baseline_result.config, costs=costs),
            trades=repriced_trades,
        )
        ids = tuple(trade.intent.entry.signal_id for trade in repriced_trades)
        gross_pnl = sum((trade.gross_pnl for trade in repriced_trades), ZERO)
        fees = sum((trade.fees for trade in repriced_trades), ZERO)
        slippage = sum((trade.slippage for trade in repriced_trades), ZERO)
        signed_net_pnl = sum((trade.net_pnl for trade in repriced_trades), ZERO)
        signed_cum_r = sum((trade.net_r for trade in repriced_trades), ZERO)
        stressed_debit = funding_rec.adverse_funding_debit_usdt * mult
        adverse_net_pnl = gross_pnl - fees - slippage - stressed_debit
        adverse_cum_r = sum(
            (
                (trade.gross_pnl - trade.fees - trade.slippage - debit * mult)
                / trade.initial_risk
                for trade, debit in zip(repriced_trades, adverse_debits, strict=True)
            ),
            ZERO,
        )
        n = len(repriced_trades)
        scenarios[label] = FrictionStressScenario(
            multiplier=mult,
            label=label,
            costs=costs,
            trade_count=n,
            episode_ids=ids,
            fixed_episode_parity=(ids == baseline_ids),
            gross_pnl_usdt=gross_pnl,
            fees_usdt=fees,
            slippage_usdt=slippage,
            funding_reconciliation=funding_rec,
            signed_net_pnl_usdt=signed_net_pnl,
            signed_cumulative_net_r=signed_cum_r,
            signed_net_expectancy_r=(signed_cum_r / D(n)) if n else None,
            stressed_adverse_funding_debit_usdt=stressed_debit,
            adverse_funding_net_pnl_usdt=adverse_net_pnl,
            adverse_funding_cumulative_net_r=adverse_cum_r,
            adverse_funding_net_expectancy_r=(adverse_cum_r / D(n)) if n else None,
            ledger_hash=stressed_result.ledger_hash,
            result=stressed_result,
        )
    return scenarios


@dataclass(frozen=True, slots=True)
class MultiHorizonReplayResult:
    """Bar-modeled multi-horizon replay output for one strategy & horizon bucket (non-qualifying)."""

    strategy_id: str
    horizon_bucket: str
    horizon_spec: HorizonSpec
    baseline_result: SimulationResult
    baseline_metrics: dict
    funding_reconciliation: FundingReconciliation
    trade_audits: tuple[TradeExitAudit, ...]
    exit_breakdown: dict[str, int]
    friction_stress: MappingProxyType
    validation_plan: HorizonValidationPlan | None = None
    partition_binding: PartitionBinding | None = None
    qualification_status: str = REPLAY_QUALIFICATION_SYNTHETIC
    dataset_manifest_hash: str | None = None
    replay_fidelity: str = REPLAY_FIDELITY_BAR_MODELED
    replay_fidelity_disclosure: str = REPLAY_FIDELITY_DISCLOSURE
    observed_cost_scientific_qualification: bool = False
    schema_version: str = MULTI_HORIZON_REPLAY_SCHEMA
    report_hash: str = field(init=False)

    def __post_init__(self):
        if self.replay_fidelity != REPLAY_FIDELITY_BAR_MODELED:
            raise ResearchError("MultiHorizonReplayResult fidelity must be BAR_MODELED_REPLAY")
        if self.observed_cost_scientific_qualification is not False:
            raise ResearchError("BAR_MODELED_REPLAY cannot claim observed-cost scientific qualification")
        payload = {
            "schema_version": self.schema_version,
            "replay_fidelity": self.replay_fidelity,
            "observed_cost_scientific_qualification": self.observed_cost_scientific_qualification,
            "qualification_status": self.qualification_status,
            "dataset_manifest_hash": self.dataset_manifest_hash,
            "partition_binding": self.partition_binding,
            "strategy_id": self.strategy_id,
            "horizon_bucket": self.horizon_bucket,
            "spec_hash": self.baseline_result.spec_hash,
            "ledger_hash": self.baseline_result.ledger_hash,
            "funding_reconciliation": self.funding_reconciliation,
            "exit_breakdown": self.exit_breakdown,
            "mark_to_market": self.baseline_metrics.get("mark_to_market"),
            "friction_stress": {
                label: {
                    "multiplier": row.multiplier,
                    "costs": row.costs,
                    "trade_count": row.trade_count,
                    "fixed_episode_parity": row.fixed_episode_parity,
                    "ledger_hash": row.ledger_hash,
                    "signed_cumulative_net_r": row.signed_cumulative_net_r,
                    "stressed_adverse_funding_debit_usdt": row.stressed_adverse_funding_debit_usdt,
                    "adverse_funding_cumulative_net_r": row.adverse_funding_cumulative_net_r,
                }
                for label, row in self.friction_stress.items()
            },
        }
        object.__setattr__(self, "report_hash", digest(payload))


def _validate_intents_against_horizon(
    intents: Sequence[TradeIntent],
    horizon_spec: HorizonSpec,
) -> None:
    for intent in intents:
        if not horizon_spec.accepts_max_hold_ms(intent.exit.max_hold_ms):
            raise ResearchError(
                f"Intent {intent.entry.signal_id} max_hold_ms={intent.exit.max_hold_ms} "
                f"exceeds declared horizon {horizon_spec.bucket} "
                f"[{horizon_spec.min_hold_hours}h, {horizon_spec.max_hold_hours}h]"
            )


class MultiHorizonReplayEngine:
    """Bar-modeled multi-horizon replay engine (BAR_MODELED_REPLAY) for INTRADAY/SWING_SHORT/SWING_MEDIUM."""

    replay_fidelity = REPLAY_FIDELITY_BAR_MODELED

    def __init__(
        self,
        config: SimulationConfig,
        *,
        censor_window_entries: bool = False,
        enforce_holdout_guard: bool = True,
        friction_multipliers: Sequence[Decimal] = FRICTION_STRESS_MULTIPLIERS,
    ):
        if enforce_holdout_guard:
            guard_research_window(config.start_ms, config.end_ms)
        self.config = config
        self.censor_window_entries = censor_window_entries
        self.friction_multipliers = tuple(decimal(m) for m in friction_multipliers)

    @exact
    def replay(
        self,
        tapes,
        strategy_factory,
        *,
        horizon_bucket: str,
        validation_plan: HorizonValidationPlan | None = None,
        partition: str | None = None,
        dataset_manifest_hash: str | None = None,
        expected_spec_hash: str | None = None,
        label_horizon_hours: int | None = None,
        allow_synthetic_unpartitioned: bool = False,
        enforce_horizon_bounds: bool = True,
        prepared=None,
    ) -> MultiHorizonReplayResult:
        """Replay a strategy under BAR_MODELED_REPLAY with pre-simulation ValidationPlan binding."""
        horizon_spec = get_horizon_spec(horizon_bucket)
        sample_strategy = strategy_factory() if strategy_factory is not None else None
        if sample_strategy is None and prepared is None:
            raise ResearchError("Provide either strategy_factory or prepared signals")
        actual_spec_hash = (
            sample_strategy.spec.spec_hash if sample_strategy is not None else prepared.spec_hash
        )
        if (
            sample_strategy is not None
            and prepared is not None
            and sample_strategy.spec.spec_hash != prepared.spec_hash
        ):
            raise ResearchError("Prepared signals spec_hash differs from strategy_factory spec_hash")
        strategy_id = (
            sample_strategy.spec.strategy_id if sample_strategy is not None else "PREPARED_STRATEGY"
        )

        # T3-F01: Strictly enforce chronological & metadata ValidationPlan binding BEFORE simulation.
        partition_binding: PartitionBinding | None = None
        if validation_plan is not None:
            partition_binding = bind_validation_plan_to_replay(
                validation_plan=validation_plan,
                partition=partition,
                config=self.config,
                horizon_bucket=horizon_bucket,
                dataset_manifest_hash=dataset_manifest_hash,
                actual_spec_hash=actual_spec_hash,
                expected_spec_hash=expected_spec_hash,
                label_horizon_hours=label_horizon_hours,
            )
            qualification_status = partition_binding.qualification_status
            bound_manifest_hash = partition_binding.dataset_manifest_hash
        else:
            if not allow_synthetic_unpartitioned:
                raise ResearchError(
                    "Replay requires a bound HorizonValidationPlan, partition, and dataset_manifest_hash; "
                    "pass allow_synthetic_unpartitioned=True only for SYNTHETIC_NON_QUALIFYING runs"
                )
            if dataset_manifest_hash is not None:
                digest_text(dataset_manifest_hash)
            if expected_spec_hash is not None:
                digest_text(expected_spec_hash)
                if actual_spec_hash != expected_spec_hash:
                    raise ResearchError("Strategy spec hash mismatch against expected_spec_hash")
            qualification_status = REPLAY_QUALIFICATION_SYNTHETIC
            bound_manifest_hash = dataset_manifest_hash

        tapes = tuple(tapes)
        simulator = Simulator(self.config, censor_window_entries=self.censor_window_entries)
        result = simulator.run(tapes, strategy_factory=strategy_factory, prepared=prepared)

        if enforce_horizon_bounds:
            intents = tuple(
                row.intent
                for row in result.decisions
                if row.code == "EXECUTABLE" and row.intent is not None
            )
            _validate_intents_against_horizon(intents, horizon_spec)

        audits = tuple(audit_trade_exit(trade) for trade in result.trades)
        funding_rec = aggregate_funding_reconciliation(result.trades)
        exit_breakdown = {
            "total_trades": len(audits),
            "trades_with_partial_exits": sum(1 for row in audits if row.partial_exit_count > 0),
            "total_partial_exit_fills": sum(row.partial_exit_count for row in audits),
            "trailing_stop_exits": sum(1 for row in audits if row.trailing_stop_exit),
            "breakeven_stop_exits": sum(1 for row in audits if row.breakeven_stop_exit),
            "hard_stop_exits": sum(1 for row in audits if row.hard_stop_exit),
            "hard_stop_gap_through_exits": sum(
                1 for row in audits if row.stop_gap_adverse_price_delta > 0
            ),
            "time_exits": sum(1 for row in audits if row.time_exit),
            "window_end_censored_exits": sum(1 for row in audits if row.window_end_censored),
        }
        stress = run_fixed_episode_friction_stress(
            result, multipliers=self.friction_multipliers
        )
        metrics = calculate_metrics(result, tapes=tapes)
        return MultiHorizonReplayResult(
            strategy_id=strategy_id,
            horizon_bucket=horizon_bucket,
            horizon_spec=horizon_spec,
            baseline_result=result,
            baseline_metrics=metrics,
            funding_reconciliation=funding_rec,
            trade_audits=audits,
            exit_breakdown=exit_breakdown,
            friction_stress=MappingProxyType(stress),
            validation_plan=validation_plan,
            partition_binding=partition_binding,
            qualification_status=qualification_status,
            dataset_manifest_hash=bound_manifest_hash,
            replay_fidelity=REPLAY_FIDELITY_BAR_MODELED,
            replay_fidelity_disclosure=REPLAY_FIDELITY_DISCLOSURE,
            observed_cost_scientific_qualification=False,
        )

    def replay_summary_dict(self, replay_result: MultiHorizonReplayResult) -> dict:
        """Canonical JSON-serializable summary of a MultiHorizonReplayResult."""
        return jsonable(
            {
                "schema_version": replay_result.schema_version,
                "report_hash": replay_result.report_hash,
                "replay_fidelity": replay_result.replay_fidelity,
                "replay_fidelity_disclosure": replay_result.replay_fidelity_disclosure,
                "observed_cost_scientific_qualification": (
                    replay_result.observed_cost_scientific_qualification
                ),
                "qualification_status": replay_result.qualification_status,
                "dataset_manifest_hash": replay_result.dataset_manifest_hash,
                "strategy_id": replay_result.strategy_id,
                "spec_hash": replay_result.baseline_result.spec_hash,
                "horizon_bucket": replay_result.horizon_bucket,
                "horizon_spec": replay_result.horizon_spec,
                "ledger_hash": replay_result.baseline_result.ledger_hash,
                "funding_reconciliation": replay_result.funding_reconciliation,
                "exit_breakdown": replay_result.exit_breakdown,
                "mark_to_market": replay_result.baseline_metrics.get("mark_to_market"),
                "friction_stress": {
                    label: {
                        "multiplier": row.multiplier,
                        "costs": row.costs,
                        "trade_count": row.trade_count,
                        "fixed_episode_parity": row.fixed_episode_parity,
                        "gross_pnl_usdt": row.gross_pnl_usdt,
                        "fees_usdt": row.fees_usdt,
                        "slippage_usdt": row.slippage_usdt,
                        "funding_reconciliation": row.funding_reconciliation,
                        "signed_net_pnl_usdt": row.signed_net_pnl_usdt,
                        "signed_cumulative_net_r": row.signed_cumulative_net_r,
                        "signed_net_expectancy_r": row.signed_net_expectancy_r,
                        "stressed_adverse_funding_debit_usdt": row.stressed_adverse_funding_debit_usdt,
                        "adverse_funding_net_pnl_usdt": row.adverse_funding_net_pnl_usdt,
                        "adverse_funding_cumulative_net_r": row.adverse_funding_cumulative_net_r,
                        "adverse_funding_net_expectancy_r": row.adverse_funding_net_expectancy_r,
                        "ledger_hash": row.ledger_hash,
                    }
                    for label, row in replay_result.friction_stress.items()
                },
                "partition_binding": replay_result.partition_binding,
                "validation": (
                    None
                    if replay_result.validation_plan is None
                    else {
                        "horizon_bucket": replay_result.validation_plan.horizon_bucket,
                        "required_max_hold_hours": replay_result.validation_plan.required_max_hold_hours,
                        "purge_hours": replay_result.validation_plan.purge_hours,
                        "embargo_hours": replay_result.validation_plan.embargo_hours,
                        "split_id": replay_result.validation_plan.split_id,
                    }
                ),
            }
        )


@dataclass(frozen=True, slots=True)
class Exp0Arm:
    """An implementation installed in the trusted runner, before any request is admitted."""

    strategy_factory: Callable[[], Strategy]
    exit_contract: ExitContract
    risk_hold_ms: int


@dataclass(frozen=True, slots=True)
class SignedExp0Replay:
    result: SimulationResult
    provenance: bytes


def exp0_scenario_hash(config, risk_hold_ms):
    return domain_digest("QUANT/EXP0/SCENARIO/V1", {
        "config": config,
        "entry_wrapper_sha256": common_stop_wrapper_hash(risk_hold_ms),
        "funding": "SIGNED_SETTLEMENT_WITH_PER_CROSSING_ADVERSE_ONLY_RECONCILIATION",
        "mark": "SETTLEMENT_MARK_OR_DECLARED_LAST_CLOSED_5M_PROXY",
        "max_observed_delay_ms": 0,
        "planned_exclusions": "COMMON_RIGHT_BOUNDARY_GUARD",
        "instrument_rules": "VERIFIED_TICK_AND_LOT",
        "fill_model": "OHLC_NEXT_OPEN_WITH_ADVERSE_FRICTION",
    })


def _decision_grid_hash(result):
    grid = {
        (row.decision_ms, row.symbol,
         row.code if row.code in {"EXP0_MISSING_EXECUTION_BAR", "EXP0_BOUNDARY_EXCLUDED"}
         else "SCHEDULED")
        for row in result.decisions
    }
    return domain_digest("QUANT/EXP0/OPPORTUNITY_GRID/V1", sorted(grid))


def _replay_evidence_state(result):
    missing_inputs = any(
        row.code in {"EXP0_MISSING_EXECUTION_BAR", "EXP0_INPUT_UNAVAILABLE", "DATA_GAP", "FEATURE_WARMUP"}
        for row in result.decisions
    )
    censored = (
        missing_inputs or any(row.missing_bars for row in result.execution_coverage)
        or result.data_gap_count or result.censored_entry_count
        or any(trade.exits[-1].reason == "WINDOW_END" for trade in result.trades)
    )
    if censored:
        return "UNAVAILABLE_OR_CENSORED_EVIDENCE"
    if result.trades:
        return "OBSERVED_TRADES_COMPLETE"
    if not any(row.code not in {"EXP0_BOUNDARY_EXCLUDED", "EXP0_UNSCHEDULED_ENTRY_POLICY"}
               for row in result.decisions):
        return "UNAVAILABLE_OR_CENSORED_EVIDENCE"
    return "VERIFIED_NO_ENTRY"


def frozen_entry_receipt_hash(result):
    """Bind the full pre-exit entry ledger and initial fills, including fixed R0."""
    intents = [
        [row.intent.entry, row.intent.entry_invalidation_price, row.intent.exit.hard_stop,
         row.intent.exit.risk_per_base]
        for row in result.decisions if row.intent is not None
    ]
    receipts = sorted(
        ((trade.intent.entry.symbol, trade.intent.entry.decision_ms, trade.intent.entry.direction,
          trade.opened, trade.intent.exit.hard_stop, trade.initial_risk)
         for trade in result.trades),
        key=lambda row: row[:3],
    )
    return domain_digest("QUANT/EXP0/ENTRY_RECEIPTS/V1", {
        "grid": _decision_grid_hash(result), "intents": intents, "receipts": receipts,
    })


class _Exp0Simulator(Simulator):
    """Pinned simulator with the signed lot filter applied at the single entry path."""

    def __init__(self, config, filters):
        super().__init__(config, censor_window_entries=True)
        self.filters = filters

    def _enter(self, intent, bar, *, at_open):
        position = super()._enter(intent, bar, at_open=at_open)
        if position is None:
            return None
        opened = position.opened
        lot = decimal(self.filters[intent.entry.symbol]["lot"])
        quantity = round_grid(opened.quantity, lot, up=False)
        if quantity <= ZERO:
            return None
        position.opened = fill(
            self.config.costs, time_ms=opened.time_ms, sign=intent.entry.sign,
            quantity=quantity, reference_price=opened.reference_price, reason="ENTRY", entry=True,
        )
        position.remaining = quantity
        return position


class Exp0ReplayRunner:
    """Offline synthetic runner. Provision its pins, key and factory registry independently."""

    def __init__(
        self, trust: AdmissionTrust, runner_private_key: bytes, arms: Mapping[str, Exp0Arm],
        *, clock_ms: Callable[[], int] = lambda: time_ns() // 1_000_000,
    ):
        if trust.scope != SYNTHETIC_SCOPE:
            raise ResearchError("EXP-0 replay requires synthetic admission trust")
        if public_key_bytes(runner_private_key) != trust.runner_key:
            raise ResearchError("Runner signing key differs from the pinned verification key")
        self._trust = trust
        self._signing_key = runner_private_key
        self._arms = MappingProxyType(dict(arms))
        self._clock_ms = clock_ms

    @exact
    def replay(self, *, envelope: bytes, manifest: bytes, partition_plan: bytes,
               arm_id: str, config: SimulationConfig) -> SignedExp0Replay:
        """Admit bytes and rebuild decisions internally. No caller tapes or prepared signals enter."""
        now = self._clock_ms()
        admission = verify_admission(self._trust, envelope, manifest, partition_plan, now_ms=now)
        body, plan = admission.body, admission.plan
        if arm_id not in body["arms"] or body["arms"].keys() - self._arms.keys():
            raise ResearchError("Arm is absent from the signed and installed registries")
        if (
            (config.start_ms, config.end_ms) != (plan["start_ms"], plan["end_ms"])
            or config.execution_mode != NEXT_BAR_OPEN
        ):
            raise ResearchError("Replay clock or evaluation interval differs from signed EXP-0 scope")
        installed = {name: self._arms[name] for name in body["arms"]}
        exit_only = {
            name for pair in body["comparisons"] if pair["axis"] != ENTRY_AXIS
            for name in (pair["anchor"], pair["candidate"])
        }
        required_guard = max((
            max(arm.exit_contract.max_hold_ms, 48 * HOUR if name in exit_only else 0)
            for name, arm in installed.items()
        ))
        width = FRAMES["5m"]
        if plan["guard_ms"] < ((required_guard + width - 1) // width
                              + config.entry_delay_bars) * width:
            raise ResearchError("Signed boundary guard is shorter than the compared arms require")
        for name, arm in installed.items():
            expected = body["arms"][name]
            arm.exit_contract.require_supported(config.costs, config.start_ms, config.end_ms)
            if (
                type(arm.risk_hold_ms) is not int or not 0 < arm.risk_hold_ms <= plan["guard_ms"]
                or exp0_scenario_hash(config, arm.risk_hold_ms) != body["scenario_sha256"]
                or common_stop_wrapper_hash(arm.risk_hold_ms) != expected["wrapper_sha256"]
                or arm.exit_contract.contract_hash != expected["exit_sha256"]
                or arm.strategy_factory().spec.spec_hash != expected["spec_sha256"]
                or (name in exit_only) != (expected["frozen_entry_sha256"] is not None)
            ):
                raise ResearchError("Installed arm or execution scenario differs from signed scope")
        for pair in body["comparisons"]:
            left, right = (body["arms"][pair[key]] for key in ("anchor", "candidate"))
            if pair["axis"] == ENTRY_AXIS:
                valid = left["exit_sha256"] == right["exit_sha256"] and not (
                    {pair["anchor"], pair["candidate"]} & exit_only
                )
            else:
                a, b = (installed[pair[key]].exit_contract for key in ("anchor", "candidate"))
                valid = (
                    left["spec_sha256"] == right["spec_sha256"]
                    and left["frozen_entry_sha256"] == right["frozen_entry_sha256"]
                    and a.contract_hash != b.contract_hash
                    and a.targets[0] == b.targets[0]
                    and (pair["axis"] != TIME_CAP_AXIS
                         or (a.max_hold_ms != b.max_hold_ms and a.time_cap_hash == b.time_cap_hash))
                )
            if not valid:
                raise ResearchError("Signed comparison changes undeclared inputs or entry eligibility")
        required_frames = {"5m", "4h"}
        for arm in installed.values():
            required_frames.update(frame for frame, count in arm.strategy_factory().spec.warmup_bars.items()
                                   if frame in FRAMES and count > 0)
            if arm.exit_contract.trail is not None:
                required_frames.add(arm.exit_contract.trail.frame)
        available_bars = {(row["symbol"], row["frame"]) for row in admission.manifest["series"]
                          if row["class"] == "BAR"}
        if any((symbol, frame) not in available_bars
               for symbol in plan["symbols"] for frame in required_frames):
            raise ResearchError("Required feature or trailing series is absent from the signed manifest")

        verified = _load_tape(self._trust, admission)
        arm = installed[arm_id]
        signed_arm = body["arms"][arm_id]
        prepared = self._prepare(verified, arm, signed_arm["spec_sha256"], config)
        simulator = _Exp0Simulator(config, verified.filters)
        if arm_id in exit_only:
            result = self._replay_frozen_episodes(simulator, verified.markets, prepared)
        else:
            result = simulator.run(verified.markets, prepared=prepared)
        receipts = frozen_entry_receipt_hash(result)
        if arm_id in exit_only and receipts != signed_arm["frozen_entry_sha256"]:
            raise ResearchError("Replay did not reproduce the frozen entry receipts")
        provenance = {
            "schema": "EXP0_RESULT_V1",
            "scope": SYNTHETIC_SCOPE,
            "runner_id": self._trust.runner_id,
            "admission_id": body["admission_id"],
            "admission_sha256": admission.digest,
            "issued_ms": now,
            "valid_from_ms": body["valid_from_ms"],
            "valid_until_ms": body["valid_until_ms"],
            "manifest_sha256": body["manifest_sha256"],
            "plan_sha256": body["partition_plan_sha256"],
            "tape_sha256": verified.tape_root,
            "source_commit": body["source_commit"],
            "build_digest": body["build_digest"],
            "fidelity": body["fidelity"],
            "cutoff": body["cutoff"],
            "scenario_sha256": body["scenario_sha256"],
            "plan": plan,
            "arm_id": arm_id,
            "arm": signed_arm,
            "comparisons": body["comparisons"],
            "max_hold_ms": arm.exit_contract.max_hold_ms,
            "risk_hold_ms": arm.risk_hold_ms,
            "time_cap_sha256": arm.exit_contract.time_cap_hash,
            "receipts_sha256": receipts,
            "grid_sha256": _decision_grid_hash(result),
            "evidence_state": _replay_evidence_state(result),
            "result_sha256": domain_digest("QUANT/EXP0/REPLAY_CONTENT/V1", result),
        }
        return SignedExp0Replay(result, sign_envelope(RESULT_DOMAIN, provenance, self._signing_key))

    @staticmethod
    def _prepare(verified, arm, spec_hash, config):
        plan = verified.admission.plan
        exclusions = frozenset(plan["excluded_decision_ms"])
        width = FRAMES["5m"]
        ledger = []
        for tape in verified.markets:
            strategy = arm.strategy_factory()
            if strategy.spec.spec_hash != spec_hash:
                raise ResearchError("Strategy spec changed during preparation")
            strategy.reset(tape.symbol)
            warmup = dict(strategy.spec.warmup_bars)
            warmup["4h"] = max(warmup.get("4h", 0), arm.exit_contract.stop.lookback)
            warmup["5m"] = max(warmup.get("5m", 0), 1)
            warmup["funding"] = max(warmup.get("funding", 0), 3)
            accepts = getattr(strategy, "accepts_decision_time", lambda _: True)
            available = {bar.close_ms for bar in tape.execution_bars(config.start_ms, config.end_ms)}
            for cut in range(config.start_ms, config.end_ms, width):
                if cut in exclusions:
                    decision = Decision(tape.symbol, cut, "EXP0_BOUNDARY_EXCLUDED", ())
                elif cut not in available:
                    strategy.reset(tape.symbol)
                    decision = Decision(tape.symbol, cut, "EXP0_MISSING_EXECUTION_BAR", ())
                elif not accepts(cut):
                    decision = Decision(tape.symbol, cut, "EXP0_UNSCHEDULED_ENTRY_POLICY", ())
                else:
                    ledger.extend(Exp0ReplayRunner._prepare_cut(
                        tape, cut, strategy, warmup, arm, config, verified.filters[tape.symbol],
                    ))
                    continue
                ledger.append(decision)
        trail = arm.exit_contract.trail
        trail_history = MappingProxyType({} if trail is None else {trail.frame: trail.lookback})
        return PreparedSignals(
            config.start_ms, config.end_ms, plan["symbols"], spec_hash,
            tuple(sorted(ledger, key=lambda row: (row.decision_ms, row.symbol))), trail_history,
        )

    @staticmethod
    def _prepare_cut(tape, cut, strategy, warmup, arm, config, filters):
        market = tape.slice(cut, limit=max(warmup.values()))
        if any(
            len(market.funding if frame == "funding" else market.oi if frame == "oi"
                 else market.bars.get(frame, ())) < count
            for frame, count in warmup.items()
        ):
            return (Decision(tape.symbol, cut, "EXP0_INPUT_UNAVAILABLE", ("FEATURE_WARMUP",)),)
        market = tape.slice(cut, warmup_bars=warmup)
        for frame, count in warmup.items():
            if frame in FRAMES and count > 0:
                bars = market.bars[frame]
                width = FRAMES[frame]
                expected_last = cut // width * width
                if any(bar.close_ms != expected_last - index * width
                       for index, bar in enumerate(reversed(bars))):
                    strategy.reset(tape.symbol)
                    return (Decision(tape.symbol, cut, "EXP0_INPUT_UNAVAILABLE", (f"DATA_GAP:{frame}",)),)
        current = market.funding[-1]
        cadence = current.interval_hours * HOUR
        if cut - current.event_ms >= cadence or any(
            row.event_ms != current.event_ms - i * cadence
            for i, row in enumerate(reversed(market.funding))
        ):
            return (Decision(tape.symbol, cut, "EXP0_INPUT_UNAVAILABLE", ("FUNDING_GAP_OR_STALE",)),)
        decisions = tuple(strategy.evaluate(market))
        if not decisions:
            return (Decision(tape.symbol, cut, "EXP0_NO_INTENT"),)
        if sum(decision.intent is not None for decision in decisions) > 1:
            raise ResearchError("EXP-0 accepts at most one intent at each symbol decision cut")
        rebuilt = []
        for decision in decisions:
            Simulator._verify_decision(decision, tape.symbol, cut)
            if (decision.code == "EXECUTABLE") != (decision.intent is not None):
                raise ResearchError("Executable decision and strategy selection disagree")
            if decision.intent is not None:
                decision = replace(decision, intent=arm.exit_contract.materialize(
                    decision.intent, market, filters, config.costs, risk_hold_ms=arm.risk_hold_ms,
                ))
            rebuilt.append(decision)
        return tuple(rebuilt)

    @staticmethod
    def _replay_frozen_episodes(simulator, markets, prepared):
        # Replay the same immutable intent grid without each leg's portfolio occupancy.
        coverage = simulator.run(markets, prepared=replace(prepared, decisions=()))
        by_symbol = {market.symbol: market for market in markets}
        episodes = (
            simulator.run(
                (by_symbol[decision.symbol],),
                prepared=replace(prepared, symbols=(decision.symbol,), decisions=(decision,)),
            )
            for decision in prepared.decisions if decision.intent is not None
        )
        trades = []
        ambiguous = canceled = censored = 0
        for episode in episodes:
            trades.extend(episode.trades)
            ambiguous += episode.ambiguous_intrabar_count
            canceled += episode.canceled_entry_count
            censored += episode.censored_entry_count
        return replace(
            coverage, decisions=prepared.decisions,
            trades=tuple(sorted(trades, key=lambda t: (t.closed_ms, t.intent.entry.symbol,
                                                       t.opened.time_ms))),
            ambiguous_intrabar_count=ambiguous, canceled_entry_count=canceled,
            censored_entry_count=censored,
        )


def verify_exp0_replay(item: SignedExp0Replay, trust: AdmissionTrust) -> dict:
    """Check runner authority and the complete in-memory replay before reading outcome values."""
    if trust.scope != SYNTHETIC_SCOPE:
        raise ResearchError("EXP-0 replay requires synthetic admission trust")
    if type(item) is not SignedExp0Replay or type(item.result) is not SimulationResult:
        raise ResearchError("Unsigned EXP-0 replay result")
    body = verify_envelope(RESULT_DOMAIN, item.provenance, trust.runner_key)
    _object(body, ("schema", "scope", "runner_id", "admission_id", "admission_sha256",
                   "issued_ms", "valid_from_ms", "valid_until_ms", "manifest_sha256",
                   "plan_sha256", "tape_sha256", "source_commit", "build_digest", "fidelity",
                   "cutoff", "scenario_sha256", "plan", "arm_id", "arm", "comparisons",
                   "max_hold_ms", "risk_hold_ms", "time_cap_sha256", "receipts_sha256",
                   "grid_sha256", "evidence_state", "result_sha256"))
    result = item.result
    if (
        (body["schema"], body["scope"], body["runner_id"], body["source_commit"], body["build_digest"],
         body["fidelity"], body["plan"]["holdout_seal"], body["plan"]["holdout_start_ms"])
        != ("EXP0_RESULT_V1", SYNTHETIC_SCOPE, trust.runner_id, trust.source_commit,
            trust.build_digest, REPLAY_FIDELITY_BAR_MODELED, trust.holdout_seal, trust.holdout_start_ms)
        or body["admission_id"] in trust.revoked_admissions
        or not body["valid_from_ms"] <= body["issued_ms"] < body["valid_until_ms"]
        or body["arm"]["spec_sha256"] != result.spec_hash
        or body["scenario_sha256"] != exp0_scenario_hash(result.config, body["risk_hold_ms"])
        or body["arm"]["wrapper_sha256"] != common_stop_wrapper_hash(body["risk_hold_ms"])
        or any(row.intent.exit.max_hold_ms != body["max_hold_ms"]
               for row in result.decisions if row.intent is not None)
        or (body["plan"]["start_ms"], body["plan"]["end_ms"], tuple(body["plan"]["symbols"]))
        != (result.config.start_ms, result.config.end_ms, result.symbols)
        or body["result_sha256"] != domain_digest("QUANT/EXP0/REPLAY_CONTENT/V1", result)
        or body["grid_sha256"] != _decision_grid_hash(result)
        or body["receipts_sha256"] != frozen_entry_receipt_hash(result)
        or body["evidence_state"] != _replay_evidence_state(result)
    ):
        raise ResearchError("Replay content or authority differs from signed EXP-0 provenance")
    return body
