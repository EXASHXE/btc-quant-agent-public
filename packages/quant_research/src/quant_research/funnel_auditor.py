"""Causal per-cut funnel and an independently callable count-only execution tally."""

from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from itertools import pairwise
from types import MappingProxyType

from quant_research.strategy_lab.factor_registry import (
    _CROWDED_FUNDING,
    _compression,
    _finalized_window,
    _settled_funding,
)
from quant_core.market_context.contracts import SYMBOL_BASE_ASSET, OiPoint
from quant_core.market_context.primitives import atr14_series, axis, ema
from quant_research.strategy_lab.multi_horizon_strategies import SWING_MEDIUM_SPEC, SWING_SHORT_SPEC
from quant_research.strategy_lab.regime_router_v2 import (
    ADMISSION_RULES,
    SQUEEZE_OI_SHADOW_V1,
    SWEEP_RECLAIM_SHADOW_V1,
    TREND_PULLBACK_SHADOW_V1,
    Direction,
    Liquidity,
    RegimeRouterV2,
    Structure,
    _known_price_structure,
    _regime_history,
)
from quant_core.strategy_contracts import StrategyContractError, StrategyEvaluationInput

from ._common import FRAMES, SYMBOLS, ResearchError, digest_text, exact, timestamp
from .exp0_admission import domain_digest
from .exp0_causal_adapter import funding_points
from .records import MarketSlice

BYPASSED_NO_HISTORICAL_L2 = "BYPASSED_NO_HISTORICAL_L2"
ER_GATE = Decimal("0.55")
FROZEN_B2 = "FROZEN_B2"
SWING_SPECS = MappingProxyType(
    {spec.strategy_id: spec for spec in (SWING_SHORT_SPEC, SWING_MEDIUM_SPEC)}
)
LANES = frozenset(
    (
        FROZEN_B2,
        TREND_PULLBACK_SHADOW_V1,
        SWEEP_RECLAIM_SHADOW_V1,
        SQUEEZE_OI_SHADOW_V1,
        *SWING_SPECS,
    )
)
OPPORTUNITY_STAGES = ("scheduled", "valid", "input_ready", "regime")
LANE_STAGES = (
    *OPPORTUNITY_STAGES,
    "admitted",
    "strategy_input_complete",
    "candidate",
    "dedup_eligible_candidate",
)
OI_LAGS_MS = (0, 5 * 60_000, 15 * 60_000)
M5 = FRAMES["5m"]


@dataclass(frozen=True, order=True, slots=True)
class DecisionCut:
    cohort: str
    fold: str
    venue: str
    symbol: str
    decision_ms: int

    def __post_init__(self):
        timestamp(self.decision_ms)
        if (
            not self.decision_ms
            or self.decision_ms % M5
            or self.symbol not in SYMBOLS
            or any(type(key) is not str or not key for key in (self.cohort, self.fold, self.venue))
        ):
            raise ResearchError("Invalid scheduled funnel coordinate")


class PublicationStatus(StrEnum):
    VALID = "VALID"
    INVALID = "PUBLICATION_INVALID"
    DUPLICATE = "PUBLICATION_DEDUP_SUPPRESSED"


@dataclass(frozen=True, slots=True)
class B2Predicates:
    directional: bool | None
    family_match: bool | None
    trigger: bool | None
    obstacle: bool | None
    pre_cost_risk: bool | None
    episode_digest: str | None = None


@dataclass(frozen=True, slots=True)
class CausalPublication:
    """A causal adapter supplies only a closed snapshot and same-cut diagnostics."""

    cut: DecisionCut
    publication_digest: str
    status: PublicationStatus
    available_ms: int
    market: MarketSlice | None = None
    bar_cutoff_ms: int | None = None
    book: MappingProxyType = field(default_factory=lambda: MappingProxyType({}))
    b2: B2Predicates | None = None
    sweep_episode_digest: str | None = None
    certified_oi: tuple[OiPoint, ...] = ()

    def __post_init__(self):
        digest_text(self.publication_digest)
        if (
            type(self.cut) is not DecisionCut
            or type(self.status) is not PublicationStatus
            or type(self.available_ms) is not int
            or not 0 < self.available_ms <= self.cut.decision_ms
            or (
                self.market is not None
                and (
                    type(self.market) is not MarketSlice
                    or (self.market.symbol, self.market.decision_ms)
                    != (self.cut.symbol, self.cut.decision_ms)
                )
            )
            or (
                self.bar_cutoff_ms is not None
                and (
                    type(self.bar_cutoff_ms) is not int
                    or not 0 < self.bar_cutoff_ms <= self.cut.decision_ms
                )
            )
            or type(self.certified_oi) is not tuple
            or any(
                type(point) is not OiPoint
                or point.symbol != self.cut.symbol
                or not 0 < point.event_ms <= point.available_ms <= self.cut.decision_ms
                for point in self.certified_oi
            )
            or (self.b2 is not None and type(self.b2) is not B2Predicates)
        ):
            raise ResearchError("Publication has an incompatible or forward input")
        if self.sweep_episode_digest is not None:
            digest_text(self.sweep_episode_digest)
        if self.b2 is not None and self.b2.episode_digest is not None:
            digest_text(self.b2.episode_digest)
        if not isinstance(self.book, Mapping) or set(self.book) - {"quote", "depth"}:
            raise ResearchError("Only causal quote and depth inputs may be supplied")
        book = {}
        for name, row in self.book.items():
            keys = {"source_event_ms", "received_venue_upper_ms", "values"}
            fields = (
                {"bidPrice", "askPrice", "bidQty", "askQty"}
                if name == "quote"
                else {"event_ms", "bids", "asks"}
            )
            if (
                not isinstance(row, Mapping)
                or row.keys() != keys
                or not isinstance(row["values"], Mapping)
                or row["values"].keys() != fields
                or type(row["source_event_ms"]) is not int
                or type(row["received_venue_upper_ms"]) is not int
                or not 0
                < row["source_event_ms"]
                <= row["received_venue_upper_ms"]
                <= self.cut.decision_ms
            ):
                raise ResearchError("Incomplete or forward liquidity input")
            values = dict(row["values"])
            if name == "depth":
                if type(values["event_ms"]) is not int or not (
                    row["source_event_ms"] <= values["event_ms"] <= row["received_venue_upper_ms"]
                ):
                    raise ResearchError("Depth event is outside causal bounds")
                for side in ("bids", "asks"):
                    levels = values[side]
                    if not isinstance(levels, (tuple, list)) or any(
                        not isinstance(level, (tuple, list))
                        or len(level) != 2
                        or any(type(item) not in (str, int, Decimal) for item in level)
                        for level in levels
                    ):
                        raise ResearchError("Malformed book levels")
                    values[side] = tuple(tuple(level) for level in levels)
            elif any(type(value) not in (str, int, Decimal) for value in values.values()):
                raise ResearchError("Malformed quote values")
            book[name] = MappingProxyType({**row, "values": MappingProxyType(values)})
        object.__setattr__(self, "book", MappingProxyType(book))


@dataclass(frozen=True, slots=True)
class LaneSpec:
    strategy_id: str
    spec_digest: str

    def __post_init__(self):
        digest_text(self.spec_digest)
        if self.strategy_id not in LANES:
            raise ResearchError("Unsupported EXP-0 funnel lane")


def _efficiency(bars, direction):
    closes = tuple(row.close for row in bars[-7:])
    displacement = closes[-1] - closes[0]
    path = sum(abs(right - left) for left, right in pairwise(closes))
    return direction in (Direction.UP, Direction.DOWN) and abs(displacement) >= ER_GATE * path


def _trend_geometry(inputs, direction, lane):
    """Read-only price predicates before ER, risk, or outcome-dependent gates."""
    sign = 1 if direction == Direction.UP else -1
    if lane == TREND_PULLBACK_SHADOW_V1:
        prior, trigger = _finalized_window(inputs, "15m", 2)
        hourly = _finalized_window(inputs, "1h", 22)
        hour_tail = hourly[:-1] if hourly[-1].close_ms > trigger.open_ms else hourly
        history, pullback = hour_tail[-21:-1], hour_tail[-1]
        value = sign * ema(tuple(bar.close for bar in history), 20)[-1]
        band = Decimal("0.25") * atr14_series(history)[-1]
        _, pull_high, pull_low, pull_close = axis(pullback, sign)
        _, prior_high, _, prior_close = axis(prior, sign)
        opened, _, _, close = axis(trigger, sign)
        setup = band > 0 and inputs.cycle_ms - trigger.close_ms < M5
        pull = (
            pull_low <= value + band
            and pull_high >= value - band
            and pull_close >= value - 2 * band
        )
        reversal = prior_close <= value and close > max(value, prior_high, opened)
    else:
        spec = SWING_SPECS[lane].parameters
        trigger_frame, setup_frame = spec["trigger_frame"], spec["setup_frame"]
        prior, trigger = _finalized_window(inputs, trigger_frame, 2)
        setup_bars = tuple(
            row
            for row in _finalized_window(inputs, setup_frame, 4)
            if row.close_ms <= trigger.open_ms
        )[-3:]
        if len(setup_bars) != 3:
            return False, None, None, trigger.close_ms
        _, setup_high, _, setup_close = axis(setup_bars[-1], sign)
        prev_open, prev_high, prev_low, prev_close = axis(prior, sign)
        opened, _, low, close = axis(trigger, sign)
        structure_stop = min(axis(row, sign)[2] for row in setup_bars)
        setup = inputs.cycle_ms - trigger.close_ms < FRAMES[trigger_frame]
        pull = (
            prev_close <= prev_open
            and prev_close <= setup_high
            and min(prev_low, low) > structure_stop
        )
        reversal = close > max(prev_high, setup_close, opened)
    return setup, pull, reversal, trigger.close_ms


def _oi_masks(points, inputs, trigger_ms):
    """Use the same adjacent OI and volume interval at all three eligibility lags."""
    by_event = {point.event_ms: point for point in points}
    if len(by_event) != len(points) or tuple(by_event) != tuple(sorted(by_event)):
        return ("OI_WINDOW_GAP_OR_CONFLICT",) * len(OI_LAGS_MS)
    previous_ms, latest_ms = trigger_ms - 2 * M5, trigger_ms - M5
    previous, latest = (by_event.get(cut) for cut in (previous_ms, latest_ms))
    if previous is None or latest is None:
        if any(event <= previous_ms for event in by_event) and max(by_event) < latest_ms:
            return ("OI_STALE",) * len(OI_LAGS_MS)
        return ("OI_MISSING_OR_UNCERTIFIED",) * len(OI_LAGS_MS)
    try:
        for point in (previous, latest):
            digest_text(point.unit_evidence_sha)
    except ResearchError:
        return ("OI_MISSING_OR_UNCERTIFIED",) * len(OI_LAGS_MS)
    if any(
        point.unit not in ("BASE", "BASE_ASSET")
        or point.base_asset != SYMBOL_BASE_ASSET[inputs.symbol]
        or type(point.quantity) is not Decimal
        or not point.quantity.is_finite()
        or point.quantity < 0
        for point in (previous, latest)
    ):
        return ("OI_WRONG_UNIT",) * len(OI_LAGS_MS)
    if any(
        type(point.receipt_ms) is not int
        or type(point.unit_available_ms) is not int
        or not 0 < point.unit_available_ms <= point.available_ms
        or not point.event_ms <= point.receipt_ms <= point.available_ms
        for point in (previous, latest)
    ):
        return ("OI_MISSING_OR_UNCERTIFIED",) * len(OI_LAGS_MS)
    try:
        _, volume_bar, _ = _finalized_window(inputs, "5m", 3)
    except StrategyContractError:
        return ("OI_VOLUME_UNAVAILABLE",) * len(OI_LAGS_MS)
    if volume_bar.open_ms != previous_ms or volume_bar.close_ms != latest_ms:
        return ("OI_VOLUME_UNAVAILABLE",) * len(OI_LAGS_MS)
    if abs(latest.quantity - previous.quantity) > volume_bar.volume:
        return ("OI_VOLUME_VIOLATION",) * len(OI_LAGS_MS)
    return tuple(
        "OI_LAG"
        if inputs.cycle_ms < max(latest.available_ms, latest_ms + lag, previous_ms + lag)
        else "OI_ELIGIBLE"
        for lag in OI_LAGS_MS
    )


def _strategy_predicates(lane, publication, inputs, route, trend):
    if lane == FROZEN_B2:
        b2 = publication.b2
        if b2 is None:
            return None, {}, None
        return (
            {
                "REGIME_NOT_DIRECTIONAL": b2.directional,
                "NO_FAMILY_MATCH": b2.family_match,
                "TRIGGER_UNCONFIRMED": b2.trigger,
                "OBSTACLE_REJECTED": b2.obstacle,
                "PRE_COST_RISK_REJECTED": b2.pre_cost_risk,
            },
            {},
            b2.episode_digest,
        )
    if lane == SQUEEZE_OI_SHADOW_V1:
        local = _finalized_window(inputs, "4h", 40)
        trigger = local[-1]
        setup = local[-5:-1]
        compression = _compression(local[:-1])
        broke_box = inputs.cycle_ms - trigger.close_ms < M5 and (
            trigger.close > max(row.high for row in setup)
            and trigger.close > trigger.open
            or trigger.close < min(row.low for row in setup)
            and trigger.close < trigger.open
        )
        price_ready = compression and broke_box
        masks = _oi_masks(publication.certified_oi, inputs, trigger.close_ms) if price_ready else ()
        return (
            {
                "FACTOR_COMPRESSION_ABSENT": compression,
                "BOX_BREAK_ABSENT": broke_box,
                # This is the price-only Stage 2A candidate. OI never changes eligibility here.
            },
            {"router_low": str(route.state.volatility) == "LOW", "oi_masks": masks},
            trigger.close_ms,
        )
    if lane == SWEEP_RECLAIM_SHADOW_V1:
        # An adapter supplies the immutable confirmed-pool episode identity at its causal trigger.
        return (
            {"SWEEP_RECLAIM_ABSENT": publication.sweep_episode_digest is not None},
            {},
            (publication.sweep_episode_digest),
        )
    if trend is None:
        return None, {}, None
    setup, pullback, reversal, trigger = trend
    predicates = {
        "SETUP_UNAVAILABLE": setup,
        "PULLBACK_ABSENT": pullback,
        "REVERSAL_ABSENT": reversal,
    }
    if lane == TREND_PULLBACK_SHADOW_V1 and all(predicates.values()):
        sign = 1 if route.state.direction == Direction.UP else -1
        try:
            rate = _settled_funding(inputs, trigger)
        except StrategyContractError as exc:
            predicates[exc.code] = False
        else:
            predicates["TREND_FUNDING_UNAVAILABLE"] = True
            predicates["TREND_FUNDING_CROWDED"] = sign * rate < _CROWDED_FUNDING
    return predicates, {}, trigger


@dataclass(frozen=True, slots=True)
class FunnelRow:
    cut: DecisionCut
    publication_digest: str | None
    lane: LaneSpec
    route: str
    stages: tuple[str, ...]
    first_failure: str | None
    reasons: tuple[str, ...]
    daily: tuple[str, ...] | None = None
    local: tuple[str, ...] | None = None
    regime: tuple[str, ...] | None = None
    er_overlap: tuple[bool, bool, bool, bool, bool | None] | None = None
    oi_masks: tuple[str, ...] = ()
    router_low: bool | None = None


@dataclass(frozen=True, slots=True)
class FunnelSummary:
    global_counts: MappingProxyType
    by_fold_symbol: MappingProxyType
    opportunity_counts: MappingProxyType
    opportunities_by_fold_symbol: MappingProxyType
    rows: tuple[FunnelRow, ...]
    layer_digest: str


@exact
def audit_funnel(schedule, publications, lanes, *, stage_2a: bool) -> FunnelSummary:
    """Join a predeclared schedule to same-cut publications and tally each lane."""
    grid = tuple(schedule)
    specs = tuple(lanes)
    if (
        type(stage_2a) is not bool
        or not grid
        or not specs
        or any(type(cut) is not DecisionCut for cut in grid)
        or any(type(lane) is not LaneSpec for lane in specs)
        or len(set(grid)) != len(grid)
        or len({lane.strategy_id for lane in specs}) != len(specs)
    ):
        raise ResearchError("Invalid or duplicate funnel schedule or lane")
    by_cut = {}
    for publication in publications:
        if type(publication) is not CausalPublication or publication.cut in by_cut:
            raise ResearchError("Duplicate or incompatible publication coordinate")
        by_cut[publication.cut] = publication
    if by_cut.keys() - set(grid):
        raise ResearchError("Publication is outside the predeclared schedule")
    specs = tuple(sorted(specs, key=lambda spec: spec.strategy_id))
    candidate_ids = set()
    rows = tuple(
        row
        for cut in sorted(grid)
        for row in _audit_cut(cut, by_cut.get(cut), specs, stage_2a, candidate_ids)
    )
    totals = Counter(dict.fromkeys(LANE_STAGES, 0))
    groups = defaultdict(lambda: Counter(dict.fromkeys(LANE_STAGES, 0)))
    opportunities = Counter(dict.fromkeys(OPPORTUNITY_STAGES, 0))
    opportunity_groups = defaultdict(lambda: Counter(dict.fromkeys(OPPORTUNITY_STAGES, 0)))
    for row in rows[:: len(specs)]:
        common = [stage for stage in row.stages if stage in OPPORTUNITY_STAGES]
        if "regime" not in common:
            common.append(f"first_failure:{row.first_failure}")
        opportunities.update(common)
        opportunity_groups[(row.cut.fold, row.cut.symbol)].update(common)
    for row in rows:
        labels = list(row.stages)
        if row.first_failure is not None:
            labels.append(f"first_failure:{row.first_failure}")
        labels.extend(f"reason:{reason}" for reason in row.reasons)
        if row.er_overlap is not None and row.er_overlap[-1] is not None:
            er, pull = all(row.er_overlap[:4]), row.er_overlap[-1]
            labels.append(
                f"er_overlap:{'PASS' if er else 'FAIL'}:{'PULLBACK' if pull else 'NO_PULLBACK'}"
            )
        labels.extend(f"oi_{lag // 60_000}m:{mask}" for lag, mask in zip(OI_LAGS_MS, row.oi_masks))
        totals.update(labels)
        groups[(row.cut.fold, row.cut.symbol, row.lane.strategy_id)].update(labels)
    return FunnelSummary(
        MappingProxyType(dict(totals)),
        MappingProxyType({key: MappingProxyType(dict(counts)) for key, counts in groups.items()}),
        MappingProxyType(dict(opportunities)),
        MappingProxyType(
            {key: MappingProxyType(dict(counts)) for key, counts in opportunity_groups.items()}
        ),
        rows,
        domain_digest("QUANT/EXP0/CAUSAL_FUNNEL/V1", rows),
    )


def _audit_cut(cut, publication, lanes, stage_2a, candidate_ids):
    route_name = BYPASSED_NO_HISTORICAL_L2 if stage_2a else "LOCKED_V2_LIQUIDITY"
    pub_digest = publication.publication_digest if publication else None
    stages = ["scheduled"]

    def rows_at_failure(reason):
        return tuple(
            FunnelRow(cut, pub_digest, lane, route_name, tuple(stages), reason, (reason,))
            for lane in lanes
        )

    if publication is None:
        return rows_at_failure("PUBLICATION_ABSENT")
    if publication.status != PublicationStatus.VALID:
        return rows_at_failure(publication.status.value)
    stages.append("valid")
    if publication.market is None or publication.bar_cutoff_ms is None:
        return rows_at_failure("PUBLICATION_LINEAGE_UNAVAILABLE")
    inputs = StrategyEvaluationInput(
        generation_id=publication.publication_digest,
        cycle_ms=cut.decision_ms,
        bar_cutoff_ms=publication.bar_cutoff_ms,
        symbol=cut.symbol,
        evidence_lane=route_name,
        source_origin=cut.venue,
        source_publication_sha256=publication.publication_digest,
        bars=publication.market.bars,
        funding=funding_points(publication.market),
        oi=(),
        context={} if stage_2a else publication.book,
    )
    try:
        if cut.decision_ms - inputs.bar_cutoff_ms >= FRAMES["15m"]:
            return rows_at_failure("FACTOR_STALE_CUTOFF")
        daily, local = (_regime_history(inputs, frame) for frame in ("1d", "4h"))
        _finalized_window(inputs, "5m", 1)
    except StrategyContractError as exc:
        return rows_at_failure(exc.code)
    stages.extend(("input_ready", "regime"))
    route = RegimeRouterV2().route(inputs)
    state = route.state
    d1, h4 = daily[-1], local[-1]
    daily_state = tuple(
        str(getattr(d1, field)) for field in ("direction", "structure", "volatility")
    )
    local_state = tuple(
        str(getattr(h4, field)) for field in ("direction", "structure", "volatility")
    )
    regime = tuple(
        str(getattr(state, field))
        for field in ("direction", "structure", "volatility", "liquidity")
    )
    d_confirm, h_confirm = _known_price_structure(daily), _known_price_structure(local)
    d_er = _efficiency(_finalized_window(inputs, "1d", 7), d1.direction)
    h_er = _efficiency(_finalized_window(inputs, "4h", 7), h4.direction)
    directional = {d1.direction, h4.direction} - {Direction.NEUTRAL}
    price_direction = next(iter(directional)) if len(directional) == 1 else Direction.UNKNOWN
    price_eligible = (
        price_direction in (Direction.UP, Direction.DOWN)
        and d1.structure not in (Structure.TRANSITION, Structure.UNKNOWN)
        and h4.structure not in (Structure.TRANSITION, Structure.UNKNOWN)
        and str(state.volatility) in ("LOW", "NORMAL")
    )
    if stage_2a:
        admitted = {
            lane
            for rule in ADMISSION_RULES
            if state.direction in rule.directions
            and state.structure in rule.structures
            and state.volatility in rule.volatilities
            for lane in rule.strategy_ids
        }
        if not admitted:
            route_reject = (
                "TRANSITION"
                if state.structure == Structure.TRANSITION
                else "UNKNOWN_REGIME"
                if "UNKNOWN" in regime[:3]
                else "NO_MATCHING_MECHANISM"
            )
    else:
        admitted = set(route.eligible_strategy_ids)
        route_reject = route.reason if route.reason != "ADMITTED" else "NO_MATCHING_MECHANISM"
    if admitted:
        route_reject = "NO_MATCHING_MECHANISM"
    if stage_2a or state.liquidity == Liquidity.NORMAL:
        admitted.add(FROZEN_B2)

    result = []
    for lane in lanes:
        lane_stages = stages.copy()
        kind = lane.strategy_id
        trend = None
        overlap = None
        geometry_error = None
        if kind in SWING_SPECS or kind == TREND_PULLBACK_SHADOW_V1:
            if price_eligible:
                try:
                    trend = _trend_geometry(inputs, price_direction, kind)
                except StrategyContractError as exc:
                    geometry_error = exc.code
            overlap = (
                d_er,
                h_er,
                d_confirm,
                h_confirm,
                all(trend[:2]) if trend is not None else None,
            )
        details = {}
        reasons = ()
        if kind not in admitted:
            failure = route_reject
            if kind == SQUEEZE_OI_SHADOW_V1:
                details["router_low"] = regime[2] == "LOW"
        else:
            lane_stages.append("admitted")
            try:
                predicates, details, candidate_id = _strategy_predicates(
                    kind,
                    publication,
                    inputs,
                    route,
                    trend,
                )
            except StrategyContractError as exc:
                predicates, candidate_id = None, None
                geometry_error = exc.code
            if predicates is None:
                failure = geometry_error or "STRATEGY_INPUT_UNAVAILABLE"
            else:
                lane_stages.append("strategy_input_complete")
                if any(
                    value is not None and type(value) is not bool for value in predicates.values()
                ):
                    raise ResearchError("Invalid causal predicate value")
                reasons = tuple(name for name, value in predicates.items() if value is False)
                failure = next(
                    (name for name, value in predicates.items() if value is not True), None
                )
                for name, value in predicates.items():
                    lane_stages.append(f"check:{name}")
                    if value is not True:
                        break
                    lane_stages.append(f"passed:{name}")
                if failure is None:
                    lane_stages.append("candidate")
                    if candidate_id is None:
                        raise ResearchError("Causal candidate is missing a deduplication identity")
                    identity = (cut.cohort, cut.fold, cut.venue, cut.symbol, lane, candidate_id)
                    if identity in candidate_ids:
                        failure = "CANDIDATE_DEDUP_SUPPRESSED"
                    else:
                        candidate_ids.add(identity)
                        lane_stages.append("dedup_eligible_candidate")
        if failure is not None and failure not in reasons:
            reasons = (failure, *reasons)
        result.append(
            FunnelRow(
                cut,
                pub_digest,
                lane,
                route_name,
                tuple(lane_stages),
                failure,
                reasons,
                daily_state,
                local_state,
                regime,
                overlap,
                details.get("oi_masks", ()),
                details.get("router_low"),
            )
        )
    return tuple(result)


class ExecutionState(StrEnum):
    COMPLETE_FILL = "COMPLETE_FILL"
    VERIFIED_NO_FILL = "VERIFIED_NO_FILL"
    PLANNED_BOUNDARY = "PLANNED_BOUNDARY"
    WITHIN_WINDOW_CENSORED = "WITHIN_WINDOW_CENSORED"
    MISSING_COVERAGE = "MISSING_COVERAGE"
    DUPLICATE = "DUPLICATE"


@dataclass(frozen=True, order=True, slots=True)
class BlindedGroup:
    fold: str
    symbol: str
    arm: str

    def __post_init__(self):
        if self.symbol not in SYMBOLS or any(
            type(value) is not str or not value for value in (self.fold, self.arm)
        ):
            raise ResearchError("Invalid blinded group")


@dataclass(frozen=True, order=True, slots=True)
class BlindedOpportunity:
    group: BlindedGroup
    opportunity_digest: str

    def __post_init__(self):
        if type(self.group) is not BlindedGroup:
            raise ResearchError("Invalid blinded opportunity")
        digest_text(self.opportunity_digest)


@dataclass(frozen=True, slots=True)
class BlindedObservation:
    opportunity: BlindedOpportunity
    state: ExecutionState
    has_intent: bool = False
    entry_receipt_digest: str | None = None

    def __post_init__(self):
        if (
            type(self.opportunity) is not BlindedOpportunity
            or type(self.state) is not ExecutionState
            or type(self.has_intent) is not bool
            or (
                (self.state == ExecutionState.COMPLETE_FILL)
                != (self.entry_receipt_digest is not None)
            )
            or (self.entry_receipt_digest is not None and not self.has_intent)
        ):
            raise ResearchError("Invalid blinded execution classification")
        if self.entry_receipt_digest is not None:
            digest_text(self.entry_receipt_digest)


@dataclass(frozen=True, slots=True)
class BlindedPair:
    anchor: BlindedOpportunity
    candidate: BlindedOpportunity
    require_frozen_entry: bool = False

    def __post_init__(self):
        a, b = self.anchor, self.candidate
        if (
            type(a) is not BlindedOpportunity
            or type(b) is not BlindedOpportunity
            or type(self.require_frozen_entry) is not bool
            or a.group.arm == b.group.arm
            or (a.group.fold, a.group.symbol, a.opportunity_digest)
            != (b.group.fold, b.group.symbol, b.opportunity_digest)
        ):
            raise ResearchError("Blinded pair must share the locked opportunity coordinate")


@dataclass(frozen=True, slots=True)
class BlindedCounts:
    group: BlindedGroup
    scheduled: int
    complete: int
    complete_fills: int
    verified_no_fill: int
    valid_pairs: int
    invalid_pairs: int
    excluded: int
    planned_boundary_exclusions: int
    duplicate_exclusions: int
    unavailable: int
    within_window_censoring: int
    covered: int


def tally_blinded_execution(schedule, observations, *, planned_boundary_exclusions=(), pairs=()):
    """Reduce independent execution classifications to predefined counts and coverage numerators."""
    return _tally_blinded_execution(
        schedule, observations, planned_boundary_exclusions, pairs, require_complete_legs=False
    )


def tally_h1_blinded_execution(schedule, observations, *, planned_boundary_exclusions=(), pairs=()):
    """Count H1 matched pairs only when both arms have independently completed a fill."""
    return _tally_blinded_execution(
        schedule, observations, planned_boundary_exclusions, pairs, require_complete_legs=True
    )


def _tally_blinded_execution(
    schedule, observations, planned_boundary_exclusions, pairs, *, require_complete_legs
):
    opportunities = tuple(schedule)
    if any(type(item) is not BlindedOpportunity for item in opportunities):
        raise ResearchError("Invalid blinded schedule")
    grid = set(opportunities)
    exclusions = frozenset(planned_boundary_exclusions)
    if len(grid) != len(opportunities) or exclusions - grid:
        raise ResearchError("Duplicate blinded schedule or unknown planned exclusion")
    by_key = {}
    for row in observations:
        if (
            type(row) is not BlindedObservation
            or row.opportunity not in grid
            or row.opportunity in by_key
        ):
            raise ResearchError("Duplicate or unscheduled blinded classification")
        if (row.state == ExecutionState.PLANNED_BOUNDARY) != (row.opportunity in exclusions):
            raise ResearchError("Execution boundary classification differs from the planned mask")
        by_key[row.opportunity] = row
    counts = defaultdict(Counter)
    for key in grid:
        row = by_key.get(key)
        state = (
            row.state
            if row
            else (
                ExecutionState.PLANNED_BOUNDARY
                if key in exclusions
                else ExecutionState.MISSING_COVERAGE
            )
        )
        group = counts[key.group]
        group[state] += 1

    paired = set()
    measured = {ExecutionState.COMPLETE_FILL, ExecutionState.VERIFIED_NO_FILL}
    for pair in pairs:
        if type(pair) is not BlindedPair:
            raise ResearchError("Invalid blinded pair")
        keys = {pair.anchor, pair.candidate}
        if keys - grid or keys & paired:
            raise ResearchError("Duplicate or unscheduled blinded pair")
        paired.update(keys)
        if keys <= exclusions:
            continue
        legs = [by_key.get(key) for key in keys]
        if any(leg is None or leg.state not in measured for leg in legs):
            result = "invalid_pairs"
        elif not any(leg.has_intent for leg in legs):
            continue
        elif (
            require_complete_legs and any(leg.state != ExecutionState.COMPLETE_FILL for leg in legs)
        ) or (
            pair.require_frozen_entry
            and (
                legs[0].entry_receipt_digest is None
                or legs[0].entry_receipt_digest != legs[1].entry_receipt_digest
            )
        ):
            result = "invalid_pairs"
        else:
            result = "valid_pairs"
        for key in keys:
            counts[key.group][result] += 1

    output = []
    for group, c in sorted(counts.items()):
        fills, no_fill = c[ExecutionState.COMPLETE_FILL], c[ExecutionState.VERIFIED_NO_FILL]
        boundary, duplicate = c[ExecutionState.PLANNED_BOUNDARY], c[ExecutionState.DUPLICATE]
        censored, missing = (
            c[ExecutionState.WITHIN_WINDOW_CENSORED],
            c[ExecutionState.MISSING_COVERAGE],
        )
        complete, excluded, unavailable = fills + no_fill, boundary + duplicate, censored + missing
        output.append(
            BlindedCounts(
                group,
                complete + excluded + unavailable,
                complete,
                fills,
                no_fill,
                c["valid_pairs"],
                c["invalid_pairs"],
                excluded,
                boundary,
                duplicate,
                unavailable,
                censored,
                complete + censored,
            )
        )
    return tuple(output)
