"""Synthetic SCI-EXIT-02 matched-entry replay under EXIT_CONTRACT_V1."""

from dataclasses import dataclass, replace
from decimal import Decimal
from enum import StrEnum
from itertools import combinations, pairwise

from ._common import FRAMES, HOUR, ZERO, D, ResearchError, decimal, exact, timestamp
from .causal import atr_series, pivots, round_grid
from .costs import CostModel, Fill, fill
from .exit_attribution import (
    ExitRejection,
    ForwardBar,
    ForwardObservation,
    ModeledExit,
    observe_forward_horizons,
)
from .exit_contract import ExitContract, TargetStage, TrailContract
from .interfaces import EntrySignal, Target
from .records import Kline

_WIDTH = FRAMES["5m"]
_COSTS = CostModel()
_STRUCTURE_FRAME = "4h"
_STRUCTURE_LOOKBACK = 32
_STRUCTURE_PERIOD = 14
_PIVOT_LAG = 2

_FIXED = ExitContract(
    "SCI_EXIT_02_A_FIXED_R_V1",
    6 * HOUR,
    (
        TargetStage("TP1", D("1.25"), D("0.50")),
        TargetStage("TP2", D("1.85"), D("0.30")),
        TargetStage("TP3", D("2.60"), D("0.20")),
    ),
    None,
    residual_fraction=ZERO,
)
_FIXED_TRAIL = TrailContract("TP1", "5m", D(2))
_ADAPTIVE_TRAIL = replace(_FIXED_TRAIL, breakeven_reference=None)


class ExitCohort(StrEnum):
    FAITHFUL_B2 = "FAITHFUL_B2"
    FORCED_ENTRY_DIAGNOSTIC = "FORCED_ENTRY_DIAGNOSTIC"


_BLOCKER_REASONS = tuple(reason.value for reason in ExitRejection) + (
    "TP1_REWARD_RISK",
    "FIRST_OBSTACLE_ROOM",
)


@exact
def attribute_blocker_cooccurrence(blockers_by_opportunity):
    """Count marginal and unordered pair overlaps across fully assessed opportunities.

    Each row is an iterable of blocker codes. An empty row represents a pass.
    Duplicate codes in one row count once. Incomplete assessments are excluded upstream.
    """
    counts = dict.fromkeys(_BLOCKER_REASONS, 0)
    pairs = dict.fromkeys(combinations(_BLOCKER_REASONS, 2), 0)
    assessed = rejected = 0
    for blockers in blockers_by_opportunity:
        reasons = set(blockers)
        if reasons.difference(counts):
            raise ResearchError("Unknown exit blocker")
        ordered = [reason for reason in counts if reason in reasons]
        assessed += 1
        rejected += bool(ordered)
        for reason in ordered:
            counts[reason] += 1
        for pair in combinations(ordered, 2):
            pairs[pair] += 1

    def summary(count):
        return {
            "count": count,
            "share_of_assessed": D(count) / assessed if assessed else None,
            "share_of_rejected": D(count) / rejected if rejected else None,
        }

    return {
        "assessed_count": assessed,
        "passed_count": assessed - rejected,
        "rejected_count": rejected,
        "by_reason": {reason: summary(count) for reason, count in counts.items()},
        "by_pair": {pair: summary(count) for pair, count in pairs.items()},
    }


@dataclass(frozen=True, slots=True)
class MatchedEpisode:
    episode_id: str
    signal: EntrySignal
    b2_executable: bool
    reference_price: Decimal
    hard_stop: Decimal
    quantity: Decimal
    tick: Decimal
    window_end_ms: int
    data_through_ms: int
    bars: tuple[Kline, ...]
    structure_bars: tuple[Kline, ...] = ()

    @exact
    def __post_init__(self):
        if (
            not isinstance(self.signal, EntrySignal)
            or not isinstance(self.episode_id, str)
            or not self.episode_id.strip()
            or type(self.b2_executable) is not bool
        ):
            raise ResearchError("Expected an episode identity, entry signal and exact B2 verdict")
        for name in ("reference_price", "hard_stop", "quantity", "tick"):
            object.__setattr__(self, name, decimal(getattr(self, name)))
        timestamp(self.window_end_ms)
        timestamp(self.data_through_ms)
        cut = self.signal.decision_ms
        if (
            cut % _WIDTH
            or self.window_end_ms <= cut
            or self.window_end_ms % _WIDTH
            or self.data_through_ms < cut
            or min(self.reference_price, self.hard_stop, self.quantity, self.tick) <= 0
            or self.signal.sign * (self.reference_price - self.hard_stop) <= 0
            or round_grid(self.hard_stop, self.tick, up=False) != self.hard_stop
        ):
            raise ResearchError("Invalid matched-entry clock or initial risk geometry")

        for name, frame in (("bars", "5m"), ("structure_bars", _STRUCTURE_FRAME)):
            bars = tuple(getattr(self, name))
            if any(
                not isinstance(bar, Kline) or bar.frame != frame or bar.symbol != self.signal.symbol
                for bar in bars
            ) or any(left.open_ms >= right.open_ms for left, right in pairwise(bars)):
                raise ResearchError("Expected ordered, unique, same-symbol finalized bars")
            if name == "bars" and bars and bars[0].open_ms < cut:
                raise ResearchError("Execution bars must start at or after the entry cut")
            object.__setattr__(self, name, bars)


@dataclass(frozen=True, slots=True)
class ArmOutcome:
    arm: str
    status: str
    targets: tuple[Target, ...] = ()
    exits: tuple[Fill, ...] = ()
    net_r: Decimal | None = None
    net_return: Decimal | None = None
    censor_reason: str | None = None
    forward: tuple[ForwardObservation, ...] = ()


@dataclass(frozen=True, slots=True)
class EpisodeOutcome:
    cohort: ExitCohort
    episode_id: str
    symbol: str
    decision_ms: int
    b2_executable: bool
    status: str
    opened: Fill | None = None
    initial_stop: Decimal | None = None
    initial_risk: Decimal | None = None
    arms: tuple[ArmOutcome, ...] = ()


def _fixed_prices(episode):
    sign = episode.signal.sign
    distance = sign * (episode.reference_price - episode.hard_stop)
    return tuple(
        round_grid(
            episode.reference_price + sign * stage.r_multiple * distance, episode.tick, up=sign < 0
        )
        for stage in _FIXED.targets
    )


def _structure_prices(episode, opened):
    cut = episode.signal.decision_ms
    sign = episode.signal.sign
    width = FRAMES[_STRUCTURE_FRAME]
    history = tuple(bar for bar in episode.structure_bars if bar.available_ms <= cut)
    tail = history[-_STRUCTURE_LOOKBACK:]
    if (
        len(tail) != _STRUCTURE_LOOKBACK
        or tail[-1].close_ms != cut // width * width
        or any(left.close_ms != right.open_ms for left, right in pairwise(tail))
    ):
        return (), "NO_TARGET"

    levels = {price for price, _ in pivots(tail, highs=sign > 0, lag=_PIVOT_LAG)}
    if not levels:
        return (), "NO_TARGET"
    anchor = (
        max(episode.reference_price, opened.price)
        if sign > 0
        else min(episode.reference_price, opened.price)
    )
    eligible = sorted((price for price in levels if sign * (price - anchor) > 0), reverse=sign < 0)
    if not eligible:
        return (), "WRONG_SIDE_TARGET"

    buffer = max(episode.tick, D("0.25") * atr_series(tail, _STRUCTURE_PERIOD)[-1])
    prices = tuple(
        round_grid(price - sign * buffer, episode.tick, up=sign < 0)
        for price in eligible[: len(_FIXED.targets)]
    )
    if any(price <= 0 or sign * (price - anchor) <= 0 for price in prices):
        return (), "WRONG_SIDE_TARGET"
    if len(prices) != len(_FIXED.targets) or len(set(prices)) != len(prices):
        return (), "NO_TARGET"
    return prices, None


def _target_plan(prices):
    return tuple(
        Target(stage.label, price, stage.fraction)
        for stage, price in zip(_FIXED.targets, prices, strict=True)
    )


def _trail_stop(episode, trail, bar_index, bars, watermark):
    tail = bars[bar_index + 1 - trail.lookback : bar_index + 1]
    atr = atr_series(tail, trail.period)
    multiplier = trail.multiplier
    if trail == _ADAPTIVE_TRAIL:
        prior_mean = sum(atr[:-1], ZERO) / (len(atr) - 1)
        if atr[-1] < D("0.70") * prior_mean:
            multiplier = D("1.5")
        elif atr[-1] > D("1.50") * prior_mean:
            multiplier = D("2.5")
    sign = episode.signal.sign
    return round_grid(watermark - sign * multiplier * atr[-1], episode.tick, up=sign < 0)


def _replay_arm(episode, opened, bars, targets, trail):
    sign = episode.signal.sign
    stop = episode.hard_stop
    stop_reason = "HARD_STOP"
    watermark = opened.price
    exits = []
    remaining = opened.quantity
    target_index = 0
    cap = opened.time_ms + _FIXED.max_hold_ms
    for index, bar in enumerate(bars):
        adverse, favorable = (bar.low, bar.high) if sign > 0 else (bar.high, bar.low)
        if sign * (adverse - stop) <= 0:
            gap = sign * (bar.open - stop) <= 0
            exits.append(
                fill(
                    _COSTS,
                    time_ms=bar.open_ms if gap else bar.close_ms,
                    sign=sign,
                    quantity=remaining,
                    reference_price=bar.open if gap else stop,
                    reason=stop_reason,
                )
            )
            return tuple(exits), True
        for target in targets[target_index:]:
            if sign * (favorable - target.price) < 0:
                break
            target_index += 1
            quantity = (
                remaining if target_index == len(targets) else (opened.quantity * target.fraction)
            )
            exits.append(
                fill(
                    _COSTS,
                    time_ms=bar.close_ms,
                    sign=sign,
                    quantity=quantity,
                    reference_price=target.price,
                    reason=target.label,
                    target=True,
                )
            )
            remaining -= quantity
        if not remaining:
            return tuple(exits), True
        if bar.close_ms >= cap:
            exits.append(
                fill(
                    _COSTS,
                    time_ms=bar.close_ms,
                    sign=sign,
                    quantity=remaining,
                    reference_price=bar.close,
                    reason="TIME_EXIT",
                )
            )
            return tuple(exits), True
        watermark = sign * max(sign * watermark, sign * favorable)
        if trail is not None and target_index:
            if trail.breakeven_reference is not None:
                breakeven = round_grid(opened.price, episode.tick, up=sign < 0)
                if sign * breakeven > sign * stop:
                    stop, stop_reason = breakeven, "BREAKEVEN_STOP"
            if index + 1 >= trail.lookback:
                candidate = _trail_stop(episode, trail, index, bars, watermark)
                if sign * candidate > sign * stop:
                    stop, stop_reason = candidate, "TRAILING_STOP"
    return tuple(exits), False


def _evaluate_episode(episode, cohort):
    signal = episode.signal
    cut = signal.decision_ms
    result = EpisodeOutcome(
        cohort, episode.episode_id, signal.symbol, cut, episode.b2_executable, "EVALUATED"
    )
    if cohort is ExitCohort.FAITHFUL_B2 and not episode.b2_executable:
        return replace(result, status="B2_INELIGIBLE")
    if cut + _FIXED.max_hold_ms >= episode.window_end_ms:
        return replace(result, status="PLANNED_BOUNDARY_EXCLUSION")

    data_through = min(episode.data_through_ms, episode.window_end_ms - 1)
    prefix = []
    expected = cut
    for bar in episode.bars:
        if bar.close_ms > data_through or bar.open_ms != expected:
            break
        prefix.append(bar)
        expected = bar.close_ms
    if not prefix:
        status = "DATA_GAP" if cut + _WIDTH <= data_through else "OBSERVATION_END"
        return replace(result, status=status)

    sign = signal.sign
    opened = fill(
        _COSTS,
        time_ms=cut,
        sign=sign,
        quantity=episode.quantity,
        reference_price=prefix[0].open,
        reason="ENTRY",
        entry=True,
    )
    fixed_prices = _fixed_prices(episode)
    if (
        not signal.entry_low <= opened.price <= signal.entry_high
        or min(sign * opened.reference_price, sign * opened.price) <= sign * episode.hard_stop
        or any(price <= 0 for price in fixed_prices)
        or len(set(fixed_prices)) != len(fixed_prices)
        or sign * fixed_prices[0] <= max(sign * opened.price, sign * episode.reference_price)
    ):
        return replace(result, status="ENTRY_VETO")

    stopped = fill(
        _COSTS,
        time_ms=cut,
        sign=sign,
        quantity=episode.quantity,
        reference_price=episode.hard_stop,
        reason="HARD_STOP",
    )
    risk = sign * (opened.price - stopped.price) * opened.quantity + opened.fee + stopped.fee
    structure_prices, problem = _structure_prices(episode, opened)
    forward_bars = tuple(
        ForwardBar(row.open_ms, row.close_ms, row.high, row.low, row.close) for row in prefix
    )
    arms = []
    for arm, prices, trail in (
        ("A", fixed_prices, None),
        ("B", structure_prices, None),
        ("C", fixed_prices, _FIXED_TRAIL),
        ("D", structure_prices, _ADAPTIVE_TRAIL),
    ):
        modeled_exit = None
        targets = exits = ()
        net_r = net_return = censor = None
        status = problem if arm in ("B", "D") else None
        if status is None:
            targets = _target_plan(prices)
            exits, complete = _replay_arm(episode, opened, prefix, targets, trail)
            status = "COMPLETE" if complete else "CENSORED"
            if complete:
                net = sum(
                    (sign * (row.price - opened.price) * row.quantity - row.fee for row in exits),
                    -opened.fee,
                )
                net_r = net / risk
                net_return = net / (opened.price * opened.quantity)
                modeled_exit = ModeledExit(exits[-1].time_ms, net_return)
            else:
                censor = "DATA_GAP" if expected + _WIDTH <= data_through else "OBSERVATION_END"

        forward = observe_forward_horizons(
            f"{signal.symbol}:{episode.episode_id}",
            entry_ms=cut,
            entry_price=opened.price,
            direction=signal.direction,
            bars=forward_bars,
            data_through_ms=data_through,
            modeled_exit=modeled_exit,
            expiry_ms=cut + _FIXED.max_hold_ms
            if modeled_exit and exits[-1].reason == "TIME_EXIT"
            else None,
        )
        arms.append(ArmOutcome(arm, status, targets, exits, net_r, net_return, censor, forward))
    return replace(
        result, opened=opened, initial_stop=episode.hard_stop, initial_risk=risk, arms=tuple(arms)
    )


@exact
def evaluate_exit_study(episodes, *, cohort: ExitCohort) -> tuple[EpisodeOutcome, ...]:
    """Replay the earliest supplied entry cut per symbol and episode in one explicit cohort."""
    cohort = ExitCohort(cohort)
    seen = {}
    for episode in episodes:
        key = (episode.signal.symbol, episode.episode_id, episode.signal.decision_ms)
        if seen.setdefault(key, episode) != episode:
            raise ResearchError("Conflicting inputs at the same episode entry cut")
    earliest = {}
    for (symbol, episode_id, _), episode in sorted(seen.items()):
        earliest.setdefault((symbol, episode_id), episode)
    return tuple(_evaluate_episode(episode, cohort) for episode in earliest.values())
