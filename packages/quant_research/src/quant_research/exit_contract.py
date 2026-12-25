"""Versioned exit semantics and the Study 2 common-stop research wrapper."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, is_dataclass, replace
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, Context, Decimal, localcontext
from functools import wraps
from hashlib import sha256
from itertools import pairwise
from types import MappingProxyType
from typing import Any

D = Decimal
ZERO = D(0)
MINUTE = 60_000
HOUR = 60 * MINUTE
DAY = 24 * HOUR
FRAMES = {"1d": DAY, "4h": 4 * HOUR, "1h": HOUR, "15m": 15 * MINUTE, "5m": 5 * MINUTE}
BPS = D(10_000)
LOCKED_FUNDING_FLOOR_RATE = D("0.00010")
CONTEXT = Context(prec=40, rounding=ROUND_HALF_EVEN)
DECIMAL_TEXT = re.compile(r"[+-]?[0-9]{1,40}(?:\.[0-9]{1,40})?\Z")


class ResearchError(ValueError):
    """Invalid, unsupported or incomplete offline research input."""


def _decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, str) and DECIMAL_TEXT.fullmatch(value):
        result = D(value)
    else:
        raise ResearchError("Expected an exact Decimal string")
    if not result.is_finite():
        raise ResearchError("Non-finite Decimal")
    return result


def _timestamp(value: Any) -> int:
    if type(value) is not int or not 0 <= value < 2**63:
        raise ResearchError("Invalid epoch milliseconds")
    return value


def _exact(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with localcontext(CONTEXT):
            return fn(*args, **kwargs)

    return wrapped


def _domain_jsonable(value: Any) -> Any:
    if isinstance(value, Decimal) and value.is_finite():
        if not value:
            return "0"
        text = format(value, "f")
        return text.rstrip("0").rstrip(".") if "." in text else text
    if is_dataclass(value) and not isinstance(value, type):
        return {fld.name: _domain_jsonable(getattr(value, fld.name)) for fld in fields(value)}
    if isinstance(value, Mapping):
        if any(type(key) is not str for key in value):
            raise ResearchError("Canonical JSON keys must be strings")
        return {
            key: _domain_jsonable(value[key])
            for key in sorted(value, key=lambda s: s.encode("utf-16-be"))
        }
    if isinstance(value, (tuple, list)):
        return [_domain_jsonable(item) for item in value]
    if value is None or type(value) in (str, bool):
        return value
    if type(value) is int and abs(value) < 1 << 53:
        return value
    raise ResearchError("Canonical JSON requires safe integers and exact decimal strings")


def _domain_digest(domain: str, value: object) -> str:
    """Hash the archived domain encoding, including dataclass field order."""
    prefix = domain.encode("ascii") + b"\0"
    try:
        payload = json.dumps(
            _domain_jsonable(value),
            ensure_ascii=False,
            sort_keys=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (UnicodeError, RecursionError) as exc:
        raise ResearchError("Invalid canonical JSON encoding") from exc
    return sha256(prefix + payload).hexdigest()


@_exact
def _atr_series(bars, period: int = 14):
    if len(bars) <= period or period < 1:
        raise ResearchError("Insufficient history for Wilder ATR")
    ranges = [
        max(bar.high - bar.low, abs(bar.high - prior.close), abs(bar.low - prior.close))
        for prior, bar in pairwise(bars)
    ]
    result = [sum(ranges[:period], ZERO) / period]
    for value in ranges[period:]:
        result.append((result[-1] * (period - 1) + value) / period)
    return tuple(result)


@_exact
def _round_grid(price: Decimal, tick: Decimal, *, up: bool) -> Decimal:
    return (price / tick).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR) * tick


def _validate_contiguous_frame(market, frame: str, count: int) -> str | None:
    rows = market.bars.get(frame, ())
    if len(rows) < count:
        return f"FEATURE_WARMUP:{frame}"
    width = FRAMES[frame]
    expected_end = market.decision_ms // width * width
    window = rows[-count:]
    if window[-1].close_ms != expected_end or any(
        row.close_ms != expected_end - idx * width for idx, row in enumerate(reversed(window))
    ):
        return f"DATA_GAP:{frame}"
    return None


@dataclass(frozen=True, slots=True)
class CostModel:
    maker_fee: Decimal = Decimal("0.0002")
    taker_fee: Decimal = Decimal("0.0005")
    entry_slippage_bps: Decimal = Decimal(2)
    exit_slippage_bps: Decimal = Decimal(2)
    entry_liquidity: str = "TAKER"
    target_liquidity: str = "MAKER"
    exit_liquidity: str = "TAKER"

    def __post_init__(self):
        for name in ("maker_fee", "taker_fee", "entry_slippage_bps", "exit_slippage_bps"):
            object.__setattr__(self, name, _decimal(getattr(self, name)))
        if not (-1 < self.maker_fee < 1 and 0 <= self.taker_fee < 1):
            raise ResearchError("Invalid maker or taker fee rate")
        if not all(0 <= value < BPS for value in (self.entry_slippage_bps, self.exit_slippage_bps)):
            raise ResearchError("Invalid slippage bps")
        if any(
            value not in {"MAKER", "TAKER"}
            for value in (self.entry_liquidity, self.target_liquidity, self.exit_liquidity)
        ):
            raise ResearchError("Invalid execution liquidity role")

    def fee_rate(self, liquidity: str) -> Decimal:
        return self.maker_fee if liquidity == "MAKER" else self.taker_fee


@dataclass(frozen=True, slots=True)
class Target:
    label: str
    price: Decimal
    fraction: Decimal

    def __post_init__(self):
        object.__setattr__(self, "price", _decimal(self.price))
        object.__setattr__(self, "fraction", _decimal(self.fraction))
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
            object.__setattr__(self, name, _decimal(getattr(self, name)))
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

    @_exact
    def __post_init__(self):
        object.__setattr__(self, "hard_stop", _decimal(self.hard_stop))
        object.__setattr__(self, "risk_per_base", _decimal(self.risk_per_base))
        object.__setattr__(self, "targets", tuple(self.targets))
        if self.hard_stop <= 0 or self.risk_per_base <= 0 or _timestamp(self.max_hold_ms) == 0:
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
    entry: Any
    exit: ExitPlan
    entry_invalidation_price: Decimal | None = None

    @_exact
    def __post_init__(self):
        sign = self.entry.sign
        if self.entry_invalidation_price is not None:
            level = _decimal(self.entry_invalidation_price)
            if level <= 0:
                raise ResearchError("Invalid pre-entry invalidation level")
            object.__setattr__(self, "entry_invalidation_price", level)
        target_prices = tuple(sign * row.price for row in self.exit.targets)
        if target_prices != tuple(sorted(set(target_prices))):
            raise ResearchError("Targets must advance in the intended direction")


@_exact
def _conservative_unit_risk(
    *,
    ref_entry: Decimal,
    hard_stop: Decimal,
    sign: int,
    costs: CostModel,
    funding_rates: tuple[Decimal, ...],
    max_hold_hours: int,
) -> Decimal:
    """Compute conservative per-unit risk including slippage, fees, and multi-8h funding stress."""
    entry_slip_mult = D(1) + sign * costs.entry_slippage_bps / BPS
    exit_slip_mult = D(1) - sign * costs.exit_slippage_bps / BPS
    entry_est = ref_entry * entry_slip_mult
    stop_est = hard_stop * exit_slip_mult
    fee_est = (
        entry_est * costs.fee_rate(costs.entry_liquidity)
        + stop_est * costs.fee_rate(costs.exit_liquidity)
    )
    settlements = max_hold_hours // 8
    latest_rate = funding_rates[-1]
    mean_rate = sum(funding_rates, ZERO) / D(len(funding_rates))
    adverse_rate = max(sign * latest_rate, sign * mean_rate, LOCKED_FUNDING_FLOOR_RATE)
    funding_stress = ref_entry * adverse_rate * D(settlements)
    return sign * (entry_est - stop_est) + fee_est + funding_stress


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
                or _decimal(target.r_multiple) <= 0
                or not 0 < _decimal(target.fraction) <= 1
                for target in self.targets
            )
            or tuple(target.r_multiple for target in self.targets)
            != tuple(sorted({target.r_multiple for target in self.targets}))
            or _decimal(self.residual_fraction) < 0
            or sum((target.fraction for target in self.targets), self.residual_fraction) != 1
            or (
                self.trail is not None
                and self.trail.activate_after not in {target.label for target in self.targets}
            )
        ):
            raise ResearchError("Invalid EXIT_CONTRACT_V1")

    @property
    def contract_hash(self):
        return _domain_digest("QUANT/EXP0/EXIT/V1", self)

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
                    or _decimal(trail.multiplier) <= 0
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

    @_exact
    def materialize(self, selection, market, instrument, costs, *, risk_hold_ms):
        """Rebuild prices and risk from finalized tape data at the verified decision cut."""
        if not isinstance(selection, TradeIntent):
            raise ResearchError("Expected a causal strategy entry selection")
        entry = selection.entry
        sign = entry.sign
        tick = _decimal(instrument["tick"])
        trigger = market.bars.get("5m", ())
        if not trigger or trigger[-1].close_ms != market.decision_ms:
            raise ResearchError("Missing closed trigger reference for the common stop")
        missing = _validate_contiguous_frame(market, self.stop.source_frame, self.stop.lookback)
        if missing:
            raise ResearchError(f"Common stop cannot use incomplete ATR history: {missing}")
        tail = market.bars[self.stop.source_frame][-self.stop.lookback :]
        ref = trigger[-1].close
        atr = _atr_series(tail, self.stop.period)[-1]
        hard_stop = _round_grid(ref - sign * self.stop.multiplier * atr, tick, up=sign < 0)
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
        lower = _round_grid(ref * (1 - COMMON_ENTRY_BAND_BPS / BPS), tick, up=False)
        upper = _round_grid(ref * (1 + COMMON_ENTRY_BAND_BPS / BPS), tick, up=True)
        targets = tuple(
            Target(
                stage.label,
                _round_grid(ref + sign * stage.r_multiple * risk_distance, tick, up=sign < 0),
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
    return _domain_digest(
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
