"""Multi-horizon common observed-cost replay engine composing costs, funding, simulator & validation."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from itertools import pairwise
from types import MappingProxyType

from ._common import (
    FRAMES,
    HOUR,
    ZERO,
    D,
    ResearchError,
    decimal,
    digest,
    exact,
    jsonable,
)
from .causal import round_grid
from .costs import CostModel, fill
from .interfaces import ExitPlan, Target, TradeIntent, TrailingRule
from .metrics import calculate_metrics
from .simulator import SimulationConfig, SimulationResult, Simulator, Trade
from .validation import SplitConfig, ValidationPlan, guard_research_window, split_chronologically

MULTI_HORIZON_REPLAY_SCHEMA = "QUANT_RESEARCH_MULTI_HORIZON_REPLAY_V1"
STAGED_EXIT_POLICY_SCHEMA = "QUANT_RESEARCH_STAGED_EXIT_POLICY_V1"
HORIZON_SPLIT_SCHEMA = "QUANT_RESEARCH_HORIZON_SPLIT_V1"

INTRADAY = "INTRADAY"
SWING_SHORT = "SWING_SHORT"
SWING_MEDIUM = "SWING_MEDIUM"

FRICTION_STRESS_MULTIPLIERS: tuple[Decimal, ...] = (D("1.0"), D("1.5"), D("2.0"))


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
    schema_version: str = HORIZON_SPLIT_SCHEMA

    def __post_init__(self):
        spec = get_horizon_spec(self.horizon_bucket)
        required_hours = max(spec.max_hold_hours, self.required_max_hold_hours)
        if self.purge_hours < required_hours or self.embargo_hours < required_hours:
            raise ResearchError(
                f"Horizon {self.horizon_bucket} requires purge & embargo >= {required_hours}h "
                f"(got purge={self.purge_hours}h, embargo={self.embargo_hours}h)"
            )
        assert_horizon_purge_embargo(
            self.plan,
            horizon_bucket=self.horizon_bucket,
            max_hold_hours=required_hours,
        )

    @property
    def split_id(self) -> str:
        return self.plan.split_id


def assert_horizon_purge_embargo(
    plan: ValidationPlan,
    *,
    horizon_bucket: str,
    max_hold_hours: int | None = None,
) -> None:
    """Verify a ValidationPlan satisfies horizon-matched purge & embargo >= max_holding_hours."""
    spec = get_horizon_spec(horizon_bucket)
    required_hours = max(spec.max_hold_hours, max_hold_hours or 0)
    required_ms = required_hours * HOUR
    if plan.config.purge_ms < required_ms:
        raise ResearchError(
            f"Purge {plan.config.purge_ms // HOUR}h is smaller than required {required_hours}h "
            f"for {horizon_bucket}; intraday purge assumptions cannot be inherited"
        )
    if plan.config.embargo_ms < required_ms:
        raise ResearchError(
            f"Embargo {plan.config.embargo_ms // HOUR}h is smaller than required {required_hours}h "
            f"for {horizon_bucket}; intraday embargo assumptions cannot be inherited"
        )
    ordered_dev = (plan.train, *plan.walk_forward)
    for earlier, later in pairwise(ordered_dev):
        if later.start_ms - earlier.end_ms < plan.config.purge_ms + plan.config.embargo_ms:
            raise ResearchError("Adjacent development windows violate horizon purge + embargo gap")
    if plan.final_holdout.start_ms - ordered_dev[-1].end_ms < required_ms:
        raise ResearchError("Final holdout boundary violates horizon purge requirement")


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
) -> HorizonValidationPlan:
    """Build a chronological ValidationPlan with purge and embargo >= max_holding_hours."""
    spec = get_horizon_spec(horizon_bucket)
    required_hours = max(spec.max_hold_hours, max_hold_hours or 0)
    effective_purge_hours = required_hours if purge_hours is None else purge_hours
    effective_embargo_hours = required_hours if embargo_hours is None else embargo_hours
    if (
        type(effective_purge_hours) is not int
        or type(effective_embargo_hours) is not int
        or effective_purge_hours < required_hours
        or effective_embargo_hours < required_hours
    ):
        raise ResearchError(
            f"Horizon {horizon_bucket} requires integer purge_hours and embargo_hours >= {required_hours}h"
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
    """One fixed-episode friction stress evaluation (1x / 1.5x / 2x)."""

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
    """Apply 1x / 1.5x / 2x friction stress on the exact fixed realized episodes of a 1x replay."""
    mults = tuple(decimal(m) for m in multipliers)
    if not mults or any(m <= 0 for m in mults):
        raise ResearchError("Friction stress multipliers must be nonempty and positive")
    baseline_ids = tuple(trade.intent.entry.signal_id for trade in baseline_result.trades)
    scenarios: dict[str, FrictionStressScenario] = {}
    for mult in mults:
        label = f"{format(mult.normalize(), 'f')}x"
        scaled = scale_cost_model(baseline_result.config.costs, mult)
        repriced_trades = tuple(
            reprice_trade_friction(trade, scaled) for trade in baseline_result.trades
        )
        stressed_result = SimulationResult(
            config=replace(baseline_result.config, costs=scaled),
            spec_hash=baseline_result.spec_hash,
            symbols=baseline_result.symbols,
            decisions=baseline_result.decisions,
            trades=repriced_trades,
            ambiguous_intrabar_count=baseline_result.ambiguous_intrabar_count,
            data_gap_count=baseline_result.data_gap_count,
            canceled_entry_count=baseline_result.canceled_entry_count,
            suppressed_entry_count=baseline_result.suppressed_entry_count,
            execution_coverage=baseline_result.execution_coverage,
            occupancy_suppression_count=baseline_result.occupancy_suppression_count,
            censored_entry_count=baseline_result.censored_entry_count,
        )
        ids = tuple(trade.intent.entry.signal_id for trade in repriced_trades)
        gross_pnl = sum((trade.gross_pnl for trade in repriced_trades), ZERO)
        fees = sum((trade.fees for trade in repriced_trades), ZERO)
        slippage = sum((trade.slippage for trade in repriced_trades), ZERO)
        funding_rec = aggregate_funding_reconciliation(repriced_trades)
        signed_net_pnl = sum((trade.net_pnl for trade in repriced_trades), ZERO)
        signed_cum_r = sum((trade.net_r for trade in repriced_trades), ZERO)
        adverse_net_pnl = gross_pnl - fees - slippage - funding_rec.adverse_funding_debit_usdt
        adverse_cum_r = sum(
            (
                (
                    trade.gross_pnl
                    - trade.fees
                    - trade.slippage
                    - reconcile_trade_funding(trade).adverse_funding_debit_usdt
                )
                / trade.initial_risk
                for trade in repriced_trades
            ),
            ZERO,
        )
        n = len(repriced_trades)
        scenarios[label] = FrictionStressScenario(
            multiplier=mult,
            label=label,
            costs=scaled,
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
            adverse_funding_net_pnl_usdt=adverse_net_pnl,
            adverse_funding_cumulative_net_r=adverse_cum_r,
            adverse_funding_net_expectancy_r=(adverse_cum_r / D(n)) if n else None,
            ledger_hash=stressed_result.ledger_hash,
            result=stressed_result,
        )
    return scenarios


@dataclass(frozen=True, slots=True)
class MultiHorizonReplayResult:
    """Unified observed-cost replay output for one strategy & horizon bucket."""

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
    schema_version: str = MULTI_HORIZON_REPLAY_SCHEMA
    report_hash: str = field(init=False)

    def __post_init__(self):
        payload = {
            "schema_version": self.schema_version,
            "strategy_id": self.strategy_id,
            "horizon_bucket": self.horizon_bucket,
            "spec_hash": self.baseline_result.spec_hash,
            "ledger_hash": self.baseline_result.ledger_hash,
            "funding_reconciliation": self.funding_reconciliation,
            "exit_breakdown": self.exit_breakdown,
            "friction_stress": {
                label: {
                    "multiplier": row.multiplier,
                    "trade_count": row.trade_count,
                    "fixed_episode_parity": row.fixed_episode_parity,
                    "ledger_hash": row.ledger_hash,
                    "signed_cumulative_net_r": row.signed_cumulative_net_r,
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
    """Common observed-cost replay engine spanning INTRADAY, SWING_SHORT, and SWING_MEDIUM."""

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
        enforce_horizon_bounds: bool = True,
        prepared=None,
    ) -> MultiHorizonReplayResult:
        """Replay a strategy under unified observed costs, funding reconciliation, and 1x/1.5x/2x stress."""
        horizon_spec = get_horizon_spec(horizon_bucket)
        if validation_plan is not None:
            if validation_plan.horizon_bucket != horizon_bucket:
                raise ResearchError(
                    f"Validation plan horizon {validation_plan.horizon_bucket} != {horizon_bucket}"
                )
            assert_horizon_purge_embargo(
                validation_plan.plan,
                horizon_bucket=horizon_bucket,
                max_hold_hours=horizon_spec.max_hold_hours,
            )

        sample_strategy = strategy_factory() if strategy_factory is not None else None
        strategy_id = (
            sample_strategy.spec.strategy_id if sample_strategy is not None else "PREPARED_STRATEGY"
        )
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
        metrics = calculate_metrics(result)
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
        )

    def replay_summary_dict(self, replay_result: MultiHorizonReplayResult) -> dict:
        """Canonical JSON-serializable summary of a MultiHorizonReplayResult."""
        return jsonable(
            {
                "schema_version": replay_result.schema_version,
                "report_hash": replay_result.report_hash,
                "strategy_id": replay_result.strategy_id,
                "spec_hash": replay_result.baseline_result.spec_hash,
                "horizon_bucket": replay_result.horizon_bucket,
                "horizon_spec": replay_result.horizon_spec,
                "ledger_hash": replay_result.baseline_result.ledger_hash,
                "funding_reconciliation": replay_result.funding_reconciliation,
                "exit_breakdown": replay_result.exit_breakdown,
                "friction_stress": {
                    label: {
                        "multiplier": row.multiplier,
                        "trade_count": row.trade_count,
                        "fixed_episode_parity": row.fixed_episode_parity,
                        "gross_pnl_usdt": row.gross_pnl_usdt,
                        "fees_usdt": row.fees_usdt,
                        "slippage_usdt": row.slippage_usdt,
                        "funding_reconciliation": row.funding_reconciliation,
                        "signed_net_pnl_usdt": row.signed_net_pnl_usdt,
                        "signed_cumulative_net_r": row.signed_cumulative_net_r,
                        "signed_net_expectancy_r": row.signed_net_expectancy_r,
                        "adverse_funding_net_pnl_usdt": row.adverse_funding_net_pnl_usdt,
                        "adverse_funding_cumulative_net_r": row.adverse_funding_cumulative_net_r,
                        "adverse_funding_net_expectancy_r": row.adverse_funding_net_expectancy_r,
                        "ledger_hash": row.ledger_hash,
                    }
                    for label, row in replay_result.friction_stress.items()
                },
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
