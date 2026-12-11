"""Versioned exit semantics and the Study 2 common-stop research wrapper."""

from dataclasses import dataclass, replace
from decimal import Decimal
from types import MappingProxyType

from ._common import FRAMES, HOUR, D, ResearchError, decimal, exact
from .causal import atr_series, round_grid
from .costs import BPS, CostModel
from .exp0_admission import domain_digest
from .interfaces import ExitPlan, Target, TradeIntent, TrailingRule
from .simple_baseline import _conservative_unit_risk, _validate_contiguous_frame

EXIT_CONTRACT_V1 = "EXIT_CONTRACT_V1"
COMMON_STOP = "STUDY2_COMMON_STOP_ATR_2X_4H_V1"
COMMON_ENTRY_EXPIRY_MS = 4 * HOUR
COMMON_ENTRY_BAND_BPS = D(50)
COMMON_STOP_FRAME = "4h"
COMMON_STOP_PERIOD = 14
COMMON_STOP_LOOKBACK = 24
COMMON_STOP_MULTIPLIER = D(2)
STAGED_RESIDUAL_FRACTION = D("0.2")


@dataclass(frozen=True, slots=True)
class StopRule:
    formula: str = "REFERENCE_MINUS_SIGN_TIMES_ATR_MULTIPLIER"
    source_frame: str = COMMON_STOP_FRAME
    period: int = COMMON_STOP_PERIOD
    lookback: int = COMMON_STOP_LOOKBACK
    multiplier: Decimal = COMMON_STOP_MULTIPLIER
    algorithm: str = "WILDER_ATR_SMA_SEED_TRUE_RANGE_FROM_PREVIOUS_CLOSE"
    anchor: str = "CLOSED_TRIGGER_REFERENCE"
    availability: str = "CONTIGUOUS_FINALIZED_TAIL_AT_DECISION_CUT"


@dataclass(frozen=True, slots=True)
class TargetStage:
    label: str
    r_multiple: Decimal
    fraction: Decimal


@dataclass(frozen=True, slots=True)
class TrailContract:
    activate_after: str
    frame: str
    multiplier: Decimal
    period: int = 14
    lookback: int = 32
    algorithm: str = "WILDER_ATR_SMA_SEED_TRUE_RANGE_FROM_PREVIOUS_CLOSE"
    breakeven_reference: str | None = "ADVERSE_ENTRY_FILL_PRICE"
    pivot_lag: int | None = None
    pivot_buffer_atr: Decimal | None = None
    update_visibility: str = "CLOSED_FRAME_AT_EXECUTION_BAR_END_EFFECTIVE_NEXT_BAR"
    ratchet: str = "TIGHTEN_ONLY_FROM_FAVORABLE_WATERMARK_SINCE_ENTRY"


@dataclass(frozen=True, slots=True)
class ExitContract:
    policy_id: str
    max_hold_ms: int
    targets: tuple[TargetStage, ...]
    trail: TrailContract | None
    stop: StopRule = StopRule()
    residual_fraction: Decimal = STAGED_RESIDUAL_FRACTION
    version: str = "1"
    effective_from_ms: int = 0
    effective_until_ms: int | None = None
    signal_invalidation: str = "ROUNDED_HARD_STOP"
    entry_target_veto: str = "FIRST_TARGET_REACHED_OR_CROSSED"
    target_r_basis: str = "SIGNED_REFERENCE_TO_ROUNDED_HARD_STOP"
    target_anchor: str = "CLOSED_TRIGGER_REFERENCE"
    fraction_basis: str = "INITIAL_FILLED_QUANTITY"
    partial_quantity_grid: str = "EXACT_MODELED_FRACTION_OF_GRID_ROUNDED_ENTRY"
    rounding: str = "SIGNED_FILTER_TICK_LONG_DOWN_SHORT_UP"
    stop_moves: str = "TARGET_FILLS_THEN_BREAKEVEN_THEN_ATR_THEN_OPTIONAL_PIVOT"
    gap_price: str = "ADVERSE_OPEN_OR_STOP"
    simultaneous_touch: str = "STOP_BEFORE_ORDERED_TARGETS"
    event_precedence: tuple[str, ...] = (
        "NEXT_OPEN_ENTRY_AND_GAP_STOP",
        "STRICTLY_INTERIOR_FUNDING",
        "INTRABAR_EXIT",
        "TRAIL_UPDATE",
        "BOUNDARY_FUNDING_IF_ENTRY_STRICTLY_EARLIER",
        "TIME_OR_WINDOW_EXIT",
        "PENDING_EXPIRY_OR_INVALIDATION",
        "DECISION",
    )
    entry_fee_role: str = "TAKER"
    target_fee_role: str = "MAKER"
    stop_fee_role: str = "TAKER"
    time_fee_role: str = "TAKER"
    clock: str = "FIRST_FINALIZED_EXECUTION_CLOSE_AT_OR_AFTER_FILL_PLUS_MAX_HOLD"
    evaluation_frame: str = "5m"
    terminal: str = "HALF_OPEN_WINDOW_RIGHT_TOUCH_EXCLUDED_OTHER_FORCED_END_CENSORED"
    schema: str = EXIT_CONTRACT_V1

    def __post_init__(self):
        if (
            not self.policy_id
            or self.schema != EXIT_CONTRACT_V1
            or type(self.max_hold_ms) is not int
            or self.max_hold_ms <= 0
            or not self.targets
            or not isinstance(self.targets, tuple)
            or len({target.label for target in self.targets}) != len(self.targets)
            or any(
                not target.label
                or decimal(target.r_multiple) <= 0
                or not 0 < decimal(target.fraction) <= 1
                for target in self.targets
            )
            or tuple(target.r_multiple for target in self.targets)
            != tuple(sorted({target.r_multiple for target in self.targets}))
            or decimal(self.residual_fraction) < 0
            or sum((target.fraction for target in self.targets), self.residual_fraction) != 1
            or (
                self.trail is not None
                and self.trail.activate_after not in {target.label for target in self.targets}
            )
        ):
            raise ResearchError("Invalid EXIT_CONTRACT_V1")

    @property
    def contract_hash(self):
        return domain_digest("QUANT/EXP0/EXIT/V1", self)

    @property
    def time_cap_hash(self):
        """Effective exit semantics with the identity and sole changed time cap factored out."""
        return replace(self, policy_id=EXIT_CONTRACT_V1, max_hold_ms=1).contract_hash

    def require_supported(self, costs: CostModel, start_ms: int, end_ms: int):
        """Permit only semantics implemented by the pinned OHLC simulator and wrapper."""
        default = ExitContract(
            self.policy_id,
            self.max_hold_ms,
            self.targets,
            self.trail,
            residual_fraction=self.residual_fraction,
            effective_from_ms=self.effective_from_ms,
            effective_until_ms=self.effective_until_ms,
            target_fee_role=costs.target_liquidity,
        )
        trail = self.trail
        if (
            self != default
            or costs.entry_liquidity != self.entry_fee_role
            or costs.exit_liquidity != self.stop_fee_role
            or not 0 <= self.effective_from_ms <= start_ms
            or (self.effective_until_ms is not None and end_ms > self.effective_until_ms)
            or (
                trail is not None
                and (
                    trail.frame not in FRAMES
                    or type(trail.period) is not int
                    or type(trail.lookback) is not int
                    or not 0 < trail.period < trail.lookback
                    or decimal(trail.multiplier) <= 0
                    or trail
                    != TrailContract(
                        trail.activate_after,
                        trail.frame,
                        trail.multiplier,
                        period=trail.period,
                        lookback=trail.lookback,
                        breakeven_reference=trail.breakeven_reference,
                    )
                    or trail.breakeven_reference not in (None, "ADVERSE_ENTRY_FILL_PRICE")
                )
            )
        ):
            raise ResearchError("Signed exit semantics are unsupported by the synthetic runner")

    @exact
    def materialize(self, selection, market, instrument, costs, *, risk_hold_ms):
        """Rebuild prices and risk from finalized tape data at the verified decision cut."""
        if not isinstance(selection, TradeIntent):
            raise ResearchError("Expected a causal strategy entry selection")
        entry = selection.entry
        sign = entry.sign
        tick = decimal(instrument["tick"])
        trigger = market.bars.get("5m", ())
        if not trigger or trigger[-1].close_ms != market.decision_ms:
            raise ResearchError("Missing closed trigger reference for the common stop")
        missing = _validate_contiguous_frame(market, self.stop.source_frame, self.stop.lookback)
        if missing:
            raise ResearchError(f"Common stop cannot use incomplete ATR history: {missing}")
        tail = market.bars[self.stop.source_frame][-self.stop.lookback :]
        ref = trigger[-1].close
        atr = atr_series(tail, self.stop.period)[-1]
        hard_stop = round_grid(ref - sign * self.stop.multiplier * atr, tick, up=sign < 0)
        risk_distance = sign * (ref - hard_stop)
        if hard_stop <= 0 or atr <= 0 or risk_distance <= 0:
            raise ResearchError("Invalid common-stop geometry")
        funding_rates = tuple(row.rate for row in market.funding[-3:])
        if len(funding_rates) != 3 or market.decision_ms - market.funding[-1].event_ms > 8 * HOUR:
            raise ResearchError("Common risk requires three timely settled funding observations")
        unit_risk = _conservative_unit_risk(
            ref_entry=ref,
            hard_stop=hard_stop,
            sign=sign,
            costs=costs,
            funding_rates=funding_rates,
            max_hold_hours=risk_hold_ms // HOUR,
        )
        lower = round_grid(ref * (1 - COMMON_ENTRY_BAND_BPS / BPS), tick, up=False)
        upper = round_grid(ref * (1 + COMMON_ENTRY_BAND_BPS / BPS), tick, up=True)
        targets = tuple(
            Target(
                stage.label,
                round_grid(ref + sign * stage.r_multiple * risk_distance, tick, up=sign < 0),
                stage.fraction,
            )
            for stage in self.targets
        )
        if any(sign * (target.price - ref) <= 0 for target in targets):
            raise ResearchError("Rounded target is outside favorable geometry")
        trail = self.trail
        trailing = (
            None
            if trail is None
            else TrailingRule(
                trail.activate_after,
                trail.breakeven_reference is not None,
                trail.frame,
                trail.period,
                trail.multiplier,
                tick=tick,
            )
        )
        return TradeIntent(
            replace(
                entry,
                entry_low=lower,
                entry_high=upper,
                expires_ms=entry.decision_ms + COMMON_ENTRY_EXPIRY_MS,
            ),
            ExitPlan(hard_stop, targets, unit_risk, self.max_hold_ms, trailing),
            entry_invalidation_price=hard_stop,
        )


def common_stop_wrapper_hash(risk_hold_ms):
    return domain_digest(
        "QUANT/EXP0/ENTRY_WRAPPER/V1",
        {
            "id": COMMON_STOP,
            "stop": StopRule(),
            "trigger": "FINALIZED_5M_CLOSE_AT_DECISION",
            "entry_band_bps": COMMON_ENTRY_BAND_BPS,
            "band_rounding": ["LOW_DOWN", "HIGH_UP"],
            "expiry_ms": COMMON_ENTRY_EXPIRY_MS,
            "scheduler": "NEXT_BAR_OPEN",
            "quantity_grid": "SIGNED_FILTER_LOT_FLOOR",
            "risk": "LOCKED_ADVERSE_UNIT_RISK_THREE_PIT_FUNDING_RATES",
            "risk_hold_ms": risk_hold_ms,
        },
    )


def _staged(name, hours, tp1, tp2, frame, multiplier, lookback=32):
    return ExitContract(
        name,
        hours * HOUR,
        (TargetStage("TP1", D(tp1), D("0.5")), TargetStage("TP2", D(tp2), D("0.3"))),
        TrailContract("TP1", frame, D(multiplier), lookback=lookback),
    )


INTRADAY_STAGED_EXIT_V1 = _staged("INTRADAY_STAGED_EXIT_V1", 12, "1.2", "2.2", "15m", "1.8")
SWING_SHORT_STAGED_EXIT_V1 = _staged("SWING_SHORT_STAGED_EXIT_V1", 48, "1.5", "2.8", "1h", "2")
SWING_MEDIUM_STAGED_EXIT_V1 = _staged("SWING_MEDIUM_STAGED_EXIT_V1", 120, "1.5", "3", "4h", "2.25")
DONCHIAN_ATR_STAGED_TRAIL_V1 = _staged(
    "DONCHIAN_ATR_STAGED_TRAIL_V1",
    96,
    "2",
    "3.5",
    "4h",
    "2.5",
    lookback=24,
)
STUDY2_PURE_RANGE_STAGED_24H_V1 = replace(
    INTRADAY_STAGED_EXIT_V1,
    policy_id="STUDY2_PURE_RANGE_STAGED_24H_V1",
    max_hold_ms=24 * HOUR,
)
STAGED_EXIT_CONTRACTS = MappingProxyType(
    {
        contract.policy_id: contract
        for contract in (
            INTRADAY_STAGED_EXIT_V1,
            SWING_SHORT_STAGED_EXIT_V1,
            SWING_MEDIUM_STAGED_EXIT_V1,
            DONCHIAN_ATR_STAGED_TRAIL_V1,
            STUDY2_PURE_RANGE_STAGED_24H_V1,
        )
    }
)
