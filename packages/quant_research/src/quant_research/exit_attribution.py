"""Offline first-rejection attribution and fixed forward-horizon observations."""

from dataclasses import dataclass
from decimal import Context, Decimal, localcontext
from enum import StrEnum
from types import MappingProxyType

HOUR_MS = 3_600_000
FORWARD_HORIZONS = MappingProxyType(
    {
        "INTRADAY": (1, 4, 6, 12),
        "SWING_SHORT": (24, 48),
        "SWING_MEDIUM": (72, 96, 120),
    }
)
_CONTEXT = Context(prec=40)
_ZERO = Decimal(0)


class ExitRejection(StrEnum):
    CONFIRMATION_LATENCY = "CONFIRMATION_LATENCY"
    ENTRY_ZONE = "ENTRY_ZONE"
    STOP_DISTANCE = "STOP_DISTANCE"
    FIXED_R_VS_FIRST_OBSTACLE = "FIXED_R_VS_FIRST_OBSTACLE"
    LIQUIDITY = "LIQUIDITY"
    FRICTION = "FRICTION"


def attribute_funnel_attrition(first_rejections):
    """Count one first rejection per assessed opportunity, with None for a pass.

    Each reason's shares use all assessed opportunities and all rejections, respectively.
    """
    counts = dict.fromkeys(ExitRejection, 0)
    passed = 0
    for reason in first_rejections:
        if reason is None:
            passed += 1
        else:
            counts[ExitRejection(reason)] += 1
    rejected = sum(counts.values())
    total = passed + rejected
    with localcontext(_CONTEXT):
        return {
            "assessed_count": total,
            "passed_count": passed,
            "rejected_count": rejected,
            "by_reason": {
                reason.value: {
                    "count": count,
                    "share_of_assessed": Decimal(count) / total if total else None,
                    "share_of_rejected": Decimal(count) / rejected if rejected else None,
                }
                for reason, count in counts.items()
            },
        }


def _timestamp(value):
    if type(value) is not int or value < 0:
        raise ValueError("Expected a nonnegative millisecond timestamp")


def _finite_decimal(value):
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("Expected a finite Decimal")


@dataclass(frozen=True, slots=True)
class ForwardBar:
    open_ms: int
    close_ms: int
    high: Decimal
    low: Decimal
    close: Decimal

    def __post_init__(self):
        _timestamp(self.open_ms)
        _timestamp(self.close_ms)
        for value in (self.high, self.low, self.close):
            _finite_decimal(value)
        if self.open_ms >= self.close_ms or not 0 < self.low <= self.close <= self.high:
            raise ValueError("Invalid forward bar")


@dataclass(frozen=True, slots=True)
class ModeledExit:
    time_ms: int
    net_return: Decimal

    def __post_init__(self):
        _timestamp(self.time_ms)
        _finite_decimal(self.net_return)


@dataclass(frozen=True, slots=True)
class ForwardObservation:
    episode_id: str
    entry_ms: int
    horizon_hours: int
    observed_duration_ms: int
    mfe: Decimal | None
    mae: Decimal | None
    forward_return: Decimal | None
    modeled_exit_return: Decimal | None
    hold_duration_ms: int | None
    expired: bool
    censor_reason: str | None


def observe_forward_horizons(
    episode_id: str,
    *,
    entry_ms: int,
    entry_price: Decimal,
    direction: str,
    bars,
    data_through_ms: int,
    bar_width_ms: int = 300_000,
    modeled_exit: ModeledExit | None = None,
    expiry_ms: int | None = None,
) -> tuple[ForwardObservation, ...]:
    """Measure signed price returns and unsigned MFE/MAE from the entry anchor.

    Supply bars in time order beginning at entry and an inclusive data cutoff.
    Excursions use the contiguous bar prefix, including after a modeled exit. Expiry is
    a supplied event. An exit or expiry is visible only within the observed prefix.
    """
    _timestamp(entry_ms)
    _timestamp(data_through_ms)
    _finite_decimal(entry_price)
    if not isinstance(episode_id, str) or not episode_id or direction not in ("LONG", "SHORT"):
        raise ValueError("An episode identity and direction are required")
    if entry_price <= 0 or data_through_ms < entry_ms:
        raise ValueError("Invalid entry price or observation cutoff")
    if type(bar_width_ms) is not int or bar_width_ms <= 0 or HOUR_MS % bar_width_ms:
        raise ValueError("Bar width must divide one hour")
    if modeled_exit is not None and modeled_exit.time_ms < entry_ms:
        raise ValueError("Modeled exit precedes entry")
    if expiry_ms is not None:
        _timestamp(expiry_ms)
        if expiry_ms < entry_ms:
            raise ValueError("Expiry precedes entry")

    iterator = iter(bars)
    observed_through = entry_ms
    high = low = last_close = entry_price
    gap = False
    sign = 1 if direction == "LONG" else -1
    observations = []
    with localcontext(_CONTEXT):
        for horizons in FORWARD_HORIZONS.values():
            for hours in horizons:
                end = entry_ms + hours * HOUR_MS
                while not gap and observed_through + bar_width_ms <= min(end, data_through_ms):
                    bar = next(iterator, None)
                    if bar is None or bar.open_ms > observed_through:
                        gap = True
                        break
                    if (
                        bar.open_ms != observed_through
                        or bar.close_ms != observed_through + bar_width_ms
                    ):
                        raise ValueError(
                            "Forward bars must use the declared width and may not overlap"
                        )
                    observed_through = bar.close_ms
                    high, low, last_close = max(high, bar.high), min(low, bar.low), bar.close

                complete = observed_through == end
                has_exit = modeled_exit is not None and modeled_exit.time_ms <= observed_through
                expired = (
                    expiry_ms is not None
                    and expiry_ms <= observed_through
                    and (not has_exit or expiry_ms <= modeled_exit.time_ms)
                )
                observations.append(
                    ForwardObservation(
                        episode_id=episode_id,
                        entry_ms=entry_ms,
                        horizon_hours=hours,
                        observed_duration_ms=observed_through - entry_ms,
                        mfe=((high - entry_price) if sign > 0 else (entry_price - low))
                        / entry_price
                        if observed_through > entry_ms
                        else None,
                        mae=((entry_price - low) if sign > 0 else (high - entry_price))
                        / entry_price
                        if observed_through > entry_ms
                        else None,
                        forward_return=sign * (last_close - entry_price) / entry_price
                        if complete
                        else None,
                        modeled_exit_return=modeled_exit.net_return if has_exit else None,
                        hold_duration_ms=modeled_exit.time_ms - entry_ms if has_exit else None,
                        expired=expired,
                        censor_reason=None
                        if complete
                        else "DATA_GAP"
                        if gap
                        else "OBSERVATION_END",
                    )
                )
    return tuple(observations)


def _mean(values):
    return sum(values, _ZERO) / len(values) if values else None


def forward_horizon_scorecard(observations):
    """Use the earliest entry for each episode across all horizons.

    Excursion and forward-return means use complete paths. Modeled exit and hold means
    include visible exits on censored paths. Duplicate rows at the same entry must agree.
    """
    by_entry = {}
    earliest = {}
    supported_hours = {hours for horizons in FORWARD_HORIZONS.values() for hours in horizons}
    for row in observations:
        if row.horizon_hours not in supported_hours:
            raise ValueError("Unsupported forward horizon")
        key = (row.episode_id, row.entry_ms, row.horizon_hours)
        if by_entry.setdefault(key, row) != row:
            raise ValueError("Conflicting forward observations for the same episode entry")
        earliest[row.episode_id] = min(earliest.get(row.episode_id, row.entry_ms), row.entry_ms)

    by_horizon = {hours: [] for hours in supported_hours}
    for (episode_id, entry_ms, hours), row in sorted(by_entry.items()):
        if entry_ms == earliest[episode_id]:
            by_horizon[hours].append(row)

    scorecard = {}
    with localcontext(_CONTEXT):
        for bucket, horizons in FORWARD_HORIZONS.items():
            for hours in horizons:
                rows = by_horizon[hours]
                complete = [row for row in rows if row.censor_reason is None]
                exits = [row for row in rows if row.modeled_exit_return is not None]
                scorecard[f"{hours}h"] = {
                    "bucket": bucket,
                    "episode_count": len(rows),
                    "complete_count": len(complete),
                    "censored_count": len(rows) - len(complete),
                    "expired_count": sum(row.expired for row in rows),
                    "modeled_exit_count": len(exits),
                    "mean_mfe": _mean([row.mfe for row in complete]),
                    "mean_mae": _mean([row.mae for row in complete]),
                    "mean_forward_return": _mean([row.forward_return for row in complete]),
                    "mean_modeled_exit_return": _mean([row.modeled_exit_return for row in exits]),
                    "mean_hold_duration_ms": _mean([row.hold_duration_ms for row in exits]),
                }
    return scorecard
