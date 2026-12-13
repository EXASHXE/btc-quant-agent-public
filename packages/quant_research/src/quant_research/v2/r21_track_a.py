"""R2.1 Track A, in memory only. All cash and valuation changes go through WP1.

BTC hypothesis: a fresh dislocation may reverse in *traded price* quickly enough to
pay friction and funding. Six 4h periods bound trend, carry and displaced-trade
risk as the shock ages. Basis normalization itself contributes no P&L.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Sequence
from dataclasses import dataclass, replace
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from enum import StrEnum
from math import isfinite
from operator import attrgetter
from statistics import median

from .._common import (
    DAY,
    FUNDING_GRACE,
    FUNDING_WIDTH,
    HOUR,
    MINUTE,
    ZERO,
    D,
    ResearchError,
    decimal,
    domain_digest,
    exact,
    timestamp,
)
from ..exit_contract import TargetStage
from ..ml_research.empirical.contracts import EXEC_FRAME_MS as STEP
from ..ml_research.empirical.contracts import HOLDOUT_CUTOFF_MS
from .contracts import INSTRUMENTS, ExitSpec
from .economics import Fill, Mark, Posting, Settlement, reduce_events
from .r21_learner import (
    SCORE_START_MS,
    FitStatus,
    FittedRidgeModel,
    FoldFitRecord,
    fit_fold,
    quarterly_refit_schedule,
)

ETH, BTC = "ETHUSDT", "BTCUSDT"
CAPITAL = D("10000")
FRICTION = D("0.0013")
CENT = D("0.01")
LONGEST_DELAY = 30 * MINUTE
TRAIN_START = 1_640_995_200_000  # 2022-01-01 UTC
EventId = tuple[str, str, int, int]


class Arm(StrEnum):
    A0 = "A0"
    AD = "AD"
    AL = "AL"
    NO_CONTEXT = "AL_NO_CONTEXT"
    THINNED = "A0_THINNED"


class Scenario(StrEnum):
    S1 = "S1"
    S2 = "S2"
    S5 = "S5"
    SLOW = "SLOW"
    LEGACY = "LEGACY"
    COMBINED = "COMBINED"

    @property
    def delay_ms(self) -> int:
        if self in (Scenario.SLOW, Scenario.COMBINED):
            return LONGEST_DELAY
        return (5 if self == Scenario.LEGACY else 15) * MINUTE

    @property
    def friction_scale(self) -> Decimal:
        return D("1.5") if self in (Scenario.S2, Scenario.COMBINED) else D(1)


def exit_spec(symbol: str) -> ExitSpec:
    if symbol not in (BTC, ETH):
        raise ResearchError("Unknown Track A symbol")
    return ExitSpec(
        "A-BTC-24H" if symbol == BTC else "A-ETH-48H",
        DAY if symbol == BTC else 2 * DAY,
        (TargetStage("FULL", D(2), D(1)),),
    )


def rule_hash(symbol: str) -> str:
    return domain_digest(
        "R21_TRACK_A_TRIGGER_V1",
        (
            symbol,
            exit_spec(symbol),
            ("4h", 42, "1.4826", "first_abs_z_2_same_sign")
            if symbol == BTC
            else ("1h", "0.35", "0.30", "recovery_rising_count_prior_extreme"),
        ),
    )


@dataclass(frozen=True, slots=True)
class DecisionBar:
    """Closed decision frame. Supply prewarmed WP2 fields, None for unsupported values.

    The availability clock covers the frame, excluding the separately as-of joined
    carry. Mark/index lineage, rolling support and freshness belong to the supplier.
    """

    close_ms: int
    available_ms: int
    close: Decimal
    low: Decimal
    high: Decimal
    atr_pct_14: Decimal | None = None
    ema_slope_20_atr: Decimal | None = None
    trend_efficiency_20: Decimal | None = None
    rel_trade_count_20: Decimal | None = None
    taker_buy_imbalance: Decimal | None = None
    mark_index_basis_bps: Decimal | None = None
    funding_event_carry_bps_day: Decimal | None = None
    funding_ms: int | None = None
    funding_available_ms: int | None = None
    funding_interval_ms: int = FUNDING_WIDTH
    vol_compression_ratio_6_60: Decimal | None = None
    valid: bool = True


@dataclass(frozen=True, slots=True)
class InputMask:
    decision_ms: int
    missing_trigger: bool
    missing_a0: bool
    missing_ad: bool
    missing_al: bool

    @property
    def common_complete(self) -> bool:
        return not (self.missing_a0 or self.missing_ad or self.missing_al)


@dataclass(frozen=True, slots=True)
class Opportunity:
    rule_hash: str
    symbol: str
    decision_ms: int
    side: int
    close: Decimal
    atr_pct_14: Decimal | None
    strength: tuple[Decimal, ...]
    invalidation: Decimal | None
    confirmation: Decimal | None
    compression: Decimal | None
    signed_slope: Decimal | None

    @property
    def event_id(self) -> EventId:
        return (self.rule_hash, self.symbol, self.decision_ms, self.side)

    @property
    @exact
    def stop_fraction(self) -> Decimal:
        return max(2 * decimal(self.atr_pct_14), 5 * FRICTION)

    @exact
    def features(self, *, context: bool = True) -> tuple[Decimal, ...]:
        base = (D(self.side), FRICTION / self.stop_fraction, *self.strength)
        if not context:
            return base
        return (
            *base,
            decimal(self.confirmation),
            decimal(self.compression),
            decimal(self.signed_slope),
        )


@dataclass(frozen=True, slots=True)
class OpportunityTape:
    symbol: str
    opportunities: tuple[Opportunity, ...]
    masks: tuple[InputMask, ...]


def _finite(*values):
    return all(isinstance(x, Decimal) and x.is_finite() for x in values)


def _z(basis):
    center = median(basis[:-1])
    scale = D("1.4826") * median(abs(v - center) for v in basis[:-1])
    return (basis[-1] - center) / scale if scale > 0 else None


def _setup(symbol, window):
    a, b, c = window[-3:]
    if symbol == ETH:
        slope, eff = b.ema_slope_20_atr, b.trend_efficiency_20
        prev, rel = b.rel_trade_count_20, c.rel_trade_count_20
        if not _finite(slope, eff, prev, rel) or not 0 <= eff <= 1 or min(prev, rel) < 0:
            return None
        s = 1 if slope > 0 else -1
        cross = (
            abs(slope) >= D("0.35")
            and eff >= D("0.30")
            and s * (b.close - a.close) < 0
            and s * (c.close - a.close) > 0
            and rel > prev
        )
        return cross, s, (abs(slope), eff), b.low if s > 0 else b.high
    basis = [row.mark_index_basis_bps for row in window]
    if not _finite(*basis):
        return None
    prev, z = _z(basis[:-1]), _z(basis[1:])
    if prev is None or z is None:
        return None
    return abs(prev) < 2 <= abs(z) and basis[-1] * z > 0, -1 if z > 0 else 1, (abs(z),), None


def _confirmation(symbol, bar):
    if symbol == ETH:
        v = bar.taker_buy_imbalance
        return v if _finite(v) and abs(v) <= 1 else None
    v = bar.funding_event_carry_bps_day
    if (
        _finite(v)
        and type(bar.funding_ms) is int
        and type(bar.funding_available_ms) is int
        and 0 <= bar.funding_ms <= bar.funding_available_ms <= bar.close_ms
        and type(bar.funding_interval_ms) is int
        and bar.funding_interval_ms > 0
        and bar.close_ms - bar.funding_ms <= bar.funding_interval_ms + FUNDING_GRACE
    ):
        return -v
    return None


@exact
def build_opportunity_tape(
    symbol: str, bars: Sequence[DecisionBar], *, rule_id: str | None = None
) -> OpportunityTape:
    if rule_id == "F5_B_96H":
        raise ResearchError("F5_B_96H is closed")
    if rule_id not in (None, "A-ETH" if symbol == ETH else "A-BTC"):
        raise ResearchError("Unknown trigger identity")
    digest = rule_hash(symbol)
    width, n = (HOUR, 3) if symbol == ETH else (4 * HOUR, 44)
    events, masks = [], []
    contiguous = 0
    last = -1
    for i, bar in enumerate(bars):
        t = timestamp(bar.close_ms)
        if t >= HOLDOUT_CUTOFF_MS or t % width or t <= last:
            raise ResearchError("Invalid decision grid or order")
        if t != last + width:
            contiguous = 0
        last = t
        valid = (
            bar.valid is True
            and bar.available_ms == t
            and _finite(bar.low, bar.high, bar.close)
            and 0 < bar.low <= bar.close <= bar.high
        )
        contiguous = contiguous + 1 if valid else 0
        setup = _setup(symbol, bars[i - n + 1 : i + 1]) if contiguous >= n else None
        confirm = _confirmation(symbol, bar)
        comp, slope = bar.vol_compression_ratio_6_60, bar.ema_slope_20_atr
        base_missing = setup is None or not _finite(bar.atr_pct_14) or bar.atr_pct_14 <= 0
        ad_missing = base_missing or confirm is None
        al_missing = ad_missing or not _finite(comp, slope) or comp < 0
        masks.append(InputMask(t, setup is None, base_missing, ad_missing, al_missing))
        if setup and setup[0]:
            _, s, strength, invalid = setup
            events.append(
                Opportunity(
                    digest,
                    symbol,
                    t,
                    s,
                    bar.close,
                    bar.atr_pct_14,
                    strength,
                    invalid,
                    None if confirm is None else s * confirm,
                    comp,
                    s * slope if _finite(slope) else None,
                )
            )
    return OpportunityTape(symbol, tuple(events), tuple(masks))


@dataclass(frozen=True, slots=True)
class ExecutionBar:
    """The three controls and open are known at open. Extremes are only used at close."""

    open_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    valid_open: bool = True
    margin_safe: bool = True
    protection_ok: bool = True
    # Optional delayed publication of training data, never an execution control.
    label_available_ms: int | None = None


@dataclass(frozen=True, slots=True)
class Market:
    symbol: str
    start_ms: int
    end_ms: int
    bars: tuple[ExecutionBar, ...]
    marks: tuple[Mark, ...]
    settlements: tuple[Settlement, ...]
    funding_times: tuple[int, ...]
    price_grid_tick: Decimal = CENT
    order_tick: Decimal | None = None


@dataclass(frozen=True, slots=True)
class Bracket:
    stop: Decimal
    distance: Decimal
    target: Decimal


@exact
def bracket(open_price: Decimal, side: int, stop_fraction: Decimal, order_tick: Decimal) -> Bracket:
    o, d, tick = map(decimal, (open_price, stop_fraction, order_tick))
    if min(o, d, tick) <= 0 or type(side) is not int or side not in (-1, 1):
        raise ResearchError("Invalid bracket inputs")
    down, up = (ROUND_FLOOR, ROUND_CEILING) if side > 0 else (ROUND_CEILING, ROUND_FLOOR)
    stop = (o * (1 - side * d) / tick).to_integral_value(rounding=down) * tick
    distance = abs(o - stop)
    target = ((o + side * 2 * distance) / tick).to_integral_value(rounding=up) * tick
    if min(stop, target, distance) <= 0:
        raise ResearchError("Infeasible protection")
    return Bracket(stop, distance, target)


@exact
def order_quantity(
    nav: Decimal, close: Decimal, stop_fraction: Decimal, lot_step: Decimal
) -> Decimal:
    nav, p, d, step = map(decimal, (nav, close, stop_fraction, lot_step))
    if min(nav, p, d, step) <= 0:
        raise ResearchError("Invalid sizing inputs")
    coins = min(nav / p, D("0.005") * nav / (p * d))
    return (coins / step).to_integral_value(rounding=ROUND_FLOOR) * step


@dataclass(frozen=True, slots=True)
class DailyNavSeries:
    """UTC days. An unresolved accounting span has no invented NAV or return."""

    calendar_dates: tuple[int, ...]
    valid_date: tuple[bool, ...]
    invalid_reason: tuple[str, ...]
    open_risk_on_day: tuple[bool, ...]
    nav_start: tuple[Decimal | None, ...]
    nav_end: tuple[Decimal | None, ...]
    daily_return: tuple[Decimal | None, ...]
    daily_turnover: tuple[Decimal | None, ...]
    fee_cost: tuple[Decimal | None, ...]
    slip_cost: tuple[Decimal | None, ...]
    funding_pnl: tuple[Decimal | None, ...]
    gross_price_pnl: tuple[Decimal | None, ...]


@exact
def daily_nav_series(
    postings: Sequence[Posting],
    *,
    initial_cash: Decimal,
    start_ms: int,
    end_ms: int,
    invalid_reason: str = "",
) -> DailyNavSeries:
    """Assign economics by WP1 snapshot order, including exact midnight funding."""
    days = tuple(range(start_ms, end_ms, DAY))
    if not days or start_ms % DAY or end_ms % DAY or end_ms > HOLDOUT_CUTOFF_MS:
        raise ResearchError("Invalid daily calendar")
    opening = decimal(initial_cash)
    rows = []
    turnover = fees = slip = funding = ZERO
    active = False
    for p in postings:
        if p.phase == "SNAPSHOT":
            if p.time_ms != start_ms + (len(rows) + 1) * DAY:
                raise ResearchError("Non-contiguous WP1 snapshots")
            ok = opening > 0 and p.nav > 0
            rows.append(
                (
                    ok,
                    "" if ok else "INSOLVENT",
                    active,
                    opening,
                    p.nav,
                    p.nav / opening - 1 if opening > 0 else None,
                    turnover / opening if opening > 0 else None,
                    fees,
                    slip,
                    funding,
                    p.nav - opening + fees + slip - funding,
                )
            )
            opening = p.nav
            active = bool(p.quantity)
            turnover = fees = slip = funding = ZERO
        else:
            active |= bool(p.quantity or p.delta)
            fees += p.fee
            funding += p.funding
            if p.delta:
                turnover += abs(p.delta * p.price)
                slip += p.delta * (p.price - p.reference)
    if len(rows) > len(days) or (len(rows) < len(days) and not invalid_reason):
        raise ResearchError("Incomplete WP1 daily path")
    rows.extend([(False, invalid_reason, False, *(None,) * 8)] * (len(days) - len(rows)))
    return DailyNavSeries(days, *zip(*rows))


@dataclass(frozen=True, slots=True)
class Trade:
    event_id: EventId
    entry: Fill
    exit: Fill
    bracket: Bracket
    reason: str
    ambiguous_tie: bool
    net_pnl: Decimal
    funding_pnl: Decimal

    @property
    @exact
    def net_r(self) -> Decimal:
        return self.net_pnl / (abs(self.entry.delta) * self.bracket.distance)

    @property
    @exact
    def gross_price_pnl(self) -> Decimal:
        return self.entry.delta * (self.exit.reference - self.entry.reference)

    @property
    @exact
    def fee_cost(self) -> Decimal:
        return self.entry.fee + self.exit.fee

    @property
    @exact
    def slip_cost(self) -> Decimal:
        return sum((f.delta * (f.price - f.reference) for f in (self.entry, self.exit)), ZERO)


@dataclass(frozen=True, slots=True)
class Label:
    event_id: EventId
    entry_ms: int
    horizon_ms: int
    available_ms: int
    features: tuple[Decimal, ...]
    net_r: Decimal


@dataclass(frozen=True, slots=True)
class Decision:
    event_id: EventId
    scheduled_ms: int
    reason: str
    eligible: bool = False
    prediction: float | None = None
    model_hash: str | None = None
    reserved_qty: Decimal = ZERO


@dataclass(frozen=True, slots=True)
class Hold:
    event_id: EventId | None
    start_ms: int
    end_ms: int
    reason: str
    fills: tuple[Fill, ...]
    scope: str = "ACCOUNT"
    ambiguous_tie: bool = False


@dataclass(frozen=True, slots=True)
class TrackARunResult:
    symbol: str
    arm: Arm
    scenario: Scenario
    rule_hash: str
    config_hash: str
    daily: DailyNavSeries
    postings: tuple[Posting, ...]
    trades: tuple[Trade, ...]
    decisions: tuple[Decision, ...]
    labels: tuple[Label, ...]
    folds: tuple[FoldFitRecord, ...]
    models: tuple[FittedRidgeModel | None, ...]
    masks: tuple[InputMask, ...]
    holds: tuple[Hold, ...]
    ambiguous_tie_count: int
    diagnostic_only: bool
    diagnostic_24_7: TrackARunResult | None = None

    @property
    def eligible_ids(self) -> tuple[EventId, ...]:
        return tuple(d.event_id for d in self.decisions if d.eligible)

    @property
    def status(self) -> str:
        return "HOLD" if self.holds or not all(self.daily.valid_date) else "OK"


def _fill(t, phase, delta, raw, scenario, event_id):
    scale = scenario.friction_scale
    price = raw * (1 + (1 if delta > 0 else -1) * D("0.00015") * scale)
    source = domain_digest("R21_EXECUTION_V1", (event_id, phase))
    return Fill(t, phase, delta, raw, price, abs(delta * price) * D("0.0005") * scale, source)


def _slice(rows, start, end):
    key = attrgetter("time_ms")
    return rows[bisect_left(rows, start, key=key) : bisect_left(rows, end, key=key)]


def _ordered_events(marks, settlements, fills, scenario):
    # On-grid protections precede funding. An EXIT at T precedes any T+1..31ms
    # settlement, so a midnight gap stop leaves zero coins at that later event.
    rank = {"PROTECTIVE": 1, "EXIT": 3, "OPEN": 4}

    def key(event):
        return (
            event.time_ms,
            0
            if isinstance(event, Mark)
            else 2
            if isinstance(event, Settlement)
            else rank[event.phase],
        )

    q = ZERO
    for event in sorted((*marks, *settlements, *fills), key=key):
        if isinstance(event, Fill):
            q += event.delta
        elif (
            isinstance(event, Settlement)
            and scenario in (Scenario.S5, Scenario.COMBINED)
            and q * event.rate < 0
        ):
            event = replace(event, rate=ZERO)
        yield event


class _Book:
    """Execution lookup plus bounded reductions. Never carries shadow cash or P&L."""

    def __init__(self, market):
        self.market = market
        self.spec = exit_spec(market.symbol)
        self.profile = INSTRUMENTS[market.symbol]
        self.tick = self.profile.tick if market.order_tick is None else decimal(market.order_tick)
        if (
            not TRAIN_START
            <= timestamp(market.start_ms)
            < timestamp(market.end_ms)
            <= HOLDOUT_CUTOFF_MS
            or market.start_ms % DAY
            or market.end_ms % DAY
            or self.tick <= 0
            or decimal(market.price_grid_tick) <= 0
            or self.tick % market.price_grid_tick
        ):
            raise ResearchError("Invalid Track A calendar or ticks")
        self.bars = {}
        last = -1
        for b in market.bars:
            t = timestamp(b.open_ms)
            if not market.start_ms <= t < market.end_ms or t % STEP or t <= last:
                raise ResearchError("Invalid execution grid or order")
            self.bars[t] = b
            last = t
        for times in (
            market.funding_times,
            (m.time_ms for m in market.marks),
            (s.time_ms for s in market.settlements),
        ):
            last = -1
            for t in times:
                if not market.start_ms <= timestamp(t) < market.end_ms or t <= last:
                    raise ResearchError("Invalid economic clock or order")
                last = t
        self.mark_times = {
            m.time_ms
            for m in market.marks
            if m.close_ms == m.time_ms and _finite(m.price) and m.price > 0
        }

    def reduce(self, start, end, cash, fills, scenario):
        data = self.market
        times = data.funding_times
        schedule = times[bisect_left(times, start) : bisect_left(times, end)]
        events = _ordered_events(
            _slice(data.marks, start, end), _slice(data.settlements, start, end), fills, scenario
        )
        # WP1 requires whole UTC days and a terminal buffer. In isolated reductions
        # the unsupplied edges are flat. No later observations enter the label.
        return reduce_events(
            events,
            initial_cash=cash,
            start_ms=start // DAY * DAY,
            end_ms=(end - 1 + 2 * STEP + DAY - 1) // DAY * DAY if end % DAY else end,
            funding_times=schedule,
            tick=data.price_grid_tick,
            lot_step=self.profile.lot_step,
        )

    def admissible(self, qty, price, nav, scenario):
        p = self.profile
        notional = qty * price
        return (
            max(p.minimum_quantity, p.lot_step) <= qty <= p.maximum_quantity
            and price >= p.minimum_price
            and notional >= p.minimum_notional
            and notional * (1 + FRICTION * scenario.friction_scale) <= nav
        )

    def executable(self, event, qty, nav, scenario):
        t = event.decision_ms + scenario.delay_ms
        bar = self.bars.get(t)
        if bar is None or not _finite(bar.open) or bar.open <= 0:
            return "MISSED_OPEN", None
        o = bar.open
        if (
            bar.valid_open is not True
            or t not in self.mark_times
            or o % self.market.price_grid_tick
            or bar.margin_safe is not True
            or bar.protection_ok is not True
            or not self.admissible(qty, o, nav, scenario)
        ):
            return "INVALID_OPEN", None
        if _invalidated(event, o):
            return "INVALIDATED_OPEN", None
        try:
            levels = bracket(o, event.side, event.stop_fraction, self.tick)
        except ResearchError:
            return "INFEASIBLE_PROTECTION", None
        if min(levels.stop, levels.target) * qty < self.profile.minimum_notional:
            return "INFEASIBLE_PROTECTION", None
        return "", levels

    def resolve(self, event, qty, levels, nav, scenario):
        """Jump through one occupied interval. Decisions inside it are still blocked."""
        side = event.side
        entry = event.decision_ms + scenario.delay_ms
        terminal = self.market.end_ms - 2 * STEP
        expiry = entry + self.spec.max_hold_ms
        first = _fill(entry, "OPEN", side * qty, self.bars[entry].open, scenario, event.event_id)
        tie = False
        for t in range(entry, min(expiry, terminal) + STEP, STEP):
            b = self.bars.get(t)
            if (
                b is None
                or not _finite(b.open)
                or b.open <= 0
                or b.open % self.market.price_grid_tick
            ):
                return Hold(event.event_id, t, t + STEP, "MISSING_EXECUTION_OPEN", (first,))
            phase, when, price = "EXIT", t, b.open
            if side * (b.open - levels.stop) <= 0:
                reason = "GAP_STOP"
                break
            if side * (b.open - levels.target) >= 0:
                reason, price = "TARGET", levels.target
                break
            if t == terminal or t == expiry:
                reason = "TERMINAL" if t == terminal else "EXPIRY"
                break
            if (
                not _finite(b.low, b.high)
                or not 0 < b.low <= b.open <= b.high
                or b.low % self.market.price_grid_tick
                or b.high % self.market.price_grid_tick
            ):
                return Hold(event.event_id, t, t + STEP, "INVALID_PROTECTIVE_BAR", (first,))
            stop_hit = b.low <= levels.stop if side > 0 else b.high >= levels.stop
            target_hit = b.high >= levels.target if side > 0 else b.low <= levels.target
            if stop_hit or target_hit:
                tie = stop_hit and target_hit
                phase, when = "PROTECTIVE", t + STEP
                price, reason = (levels.stop, "STOP") if stop_hit else (levels.target, "TARGET")
                break
        last = _fill(when, phase, -first.delta, price, scenario, event.event_id)
        try:
            path = self.reduce(entry, when + 1, nav, (first, last), scenario)
        except ResearchError as exc:
            if str(exc) == "Ambiguous off-grid funding inside protective bar":
                return Hold(
                    event.event_id,
                    when - STEP,
                    when,
                    "AMBIGUOUS_OFFGRID_FUNDING",
                    (first, last),
                    ambiguous_tie=tie,
                )
            return Hold(event.event_id, entry, when + 1, str(exc), (first, last), ambiguous_tie=tie)
        return Trade(
            event.event_id,
            first,
            last,
            levels,
            reason,
            tie,
            path[-1].nav - nav,
            sum((p.funding for p in path), ZERO),
        )


def _invalidated(event, price):
    return event.symbol == ETH and (
        not _finite(event.invalidation)
        or event.invalidation <= 0
        or event.side * (price - event.invalidation) <= 0
    )


def _block(event, arm, book, scenario, nav, pending_until, previous, all_hours):
    t = event.decision_ms
    if t <= pending_until:
        return "PENDING"
    if previous and (t < previous.time_ms or t == previous.time_ms and previous.phase == "EXIT"):
        return "OCCUPIED"
    if not all_hours and (t % DAY >= 16 * HOUR or (t + scenario.delay_ms) % DAY >= 16 * HOUR):
        return "OFF_HOURS"
    if t + LONGEST_DELAY + book.spec.max_hold_ms > book.market.end_ms - 2 * STEP:
        return "CUTOFF"
    if (
        not _finite(event.close, event.atr_pct_14, *event.strength)
        or event.close <= 0
        or event.atr_pct_14 <= 0
        or event.close % book.market.price_grid_tick
        or t not in book.mark_times
    ):
        return "MISSING_BASE"
    if _invalidated(event, event.close):
        return "INVALIDATED_DECISION"
    if arm in (Arm.AD, Arm.AL, Arm.NO_CONTEXT) and not _finite(event.confirmation):
        return "MISSING_AD"
    if arm in (Arm.AL, Arm.NO_CONTEXT) and (
        not _finite(event.compression, event.signed_slope) or event.compression < 0
    ):
        return "MISSING_AL"
    if nav <= 0:
        return "INSOLVENT"
    return ""


def feature_names(symbol: str, *, context: bool = True) -> tuple[str, ...]:
    exit_spec(symbol)
    strength = ("abs_prior_slope", "prior_efficiency") if symbol == ETH else ("abs_z",)
    base = ("side", "friction_over_stop", *strength)
    return (
        (*base, "signed_confirmation", "vol_compression_ratio_6_60", "signed_slope")
        if context
        else base
    )


def _fit(labels, names, fit, end):
    return fit_fold(
        [r.features for r in labels],
        [r.net_r for r in labels],
        names,
        start_ms=[r.entry_ms for r in labels],
        horizon_ms=[r.horizon_ms for r in labels],
        available_ms=[r.available_ms for r in labels],
        fit_ms=fit,
        end_ms=end,
        weight_overlaps=True,
    )


def _thin(event_id, base, fit):
    prior = next((s for s, e in quarterly_refit_schedule() if e == fit), None)
    if prior is None:
        return True
    rows = [d for d in base.decisions if prior <= d.event_id[2] < fit and d.eligible]
    if not rows:
        return False
    takes = sum(d.reason == "FILLED" for d in rows)
    draw = int(domain_digest("R21_A0_THIN_V1", event_id), 16)
    return draw * len(rows) < takes * (1 << 256)


def _gate(event, arm, model, names, record):
    if arm == Arm.AD and event.confirmation <= 0:
        return "DECLINED", None
    if arm in (Arm.AL, Arm.NO_CONTEXT):
        if record is None:
            return "PRE_FIT", None
        if record.status != FitStatus.OK or model is None:
            return record.status.value, None
        try:
            pred = float(model.predict([event.features(context=arm == Arm.AL)], names)[0])
        except (ArithmeticError, ValueError):
            return "INVALID_PREDICTION", None
        if not isfinite(pred):
            return "INVALID_PREDICTION", None
        if pred <= 0:
            return "DECLINED", pred
        return "", pred
    return "", None


def _label(book, event, context):
    qty = order_quantity(CAPITAL, event.close, event.stop_fraction, book.profile.lot_step)
    if not book.admissible(qty, event.close, CAPITAL, Scenario.S1):
        return Hold(
            event.event_id,
            event.decision_ms,
            event.decision_ms + STEP,
            "REFERENCE_UNFILLABLE",
            (),
            "LABEL",
        )
    _, levels = book.executable(event, qty, CAPITAL, Scenario.S1)
    if levels is None:
        due = event.decision_ms + Scenario.S1.delay_ms
        return Hold(event.event_id, due, due + STEP, "REFERENCE_UNFILLABLE", (), "LABEL")
    trade = book.resolve(event, qty, levels, CAPITAL, Scenario.S1)
    if isinstance(trade, Hold):
        return replace(trade, scope="LABEL")
    entry = trade.entry.time_ms
    available = trade.exit.time_ms
    # A protective fill uses the preceding completed bar. An EXIT uses that open.
    stop = trade.exit.time_ms + (STEP if trade.exit.phase == "EXIT" else 0)
    for t in range(entry, stop, STEP):
        release = book.bars[t].label_available_ms
        if release is not None:
            available = max(available, timestamp(release))
    return Label(
        event.event_id,
        entry,
        entry + book.spec.max_hold_ms,
        available,
        event.features(context=context),
        trade.net_r,
    )


def _account(book, start, trades, holds, scenario):
    """Only publish a priced prefix ending at a flat midnight if the account is on HOLD."""
    end = book.market.end_ms
    failure = next((h for h in holds if h.scope == "ACCOUNT"), None)
    through = end
    if failure:
        through = max(start, failure.fills[0].time_ms // DAY * DAY)
        # WP1 also requires a ten-minute buffer at a truncated right edge.
        for trade in reversed(trades):
            if trade.entry.time_ms < through and trade.exit.time_ms > through - 2 * STEP:
                through = trade.entry.time_ms // DAY * DAY
    fills = [
        f for trade in trades if trade.entry.time_ms < through for f in (trade.entry, trade.exit)
    ]
    postings = ()
    if through > start:
        try:
            postings = book.reduce(start, through, CAPITAL, fills, scenario)
        except ResearchError as exc:
            failure = Hold(None, start, through, str(exc), tuple(fills))
            holds.append(failure)
        else:
            expected = CAPITAL + sum((t.net_pnl for t in trades if t.entry.time_ms < through), ZERO)
            if postings[-1].nav != expected:
                raise ResearchError("WP1 episode/account divergence")
    daily = daily_nav_series(
        postings,
        initial_cash=CAPITAL,
        start_ms=start,
        end_ms=end,
        invalid_reason=failure.reason if failure else "",
    )
    if failure and failure.event_id is not None:
        # Distinguish the actual collision from the unpriced continuation. Do not
        # restart the account, erase exposure, or fabricate a carry allocation.
        entry = failure.fills[0].time_ms
        daily = replace(
            daily,
            invalid_reason=tuple(
                reason if not reason or day < failure.end_ms else "UNRESOLVED_AFTER_HOLD"
                for day, reason in zip(daily.calendar_dates, daily.invalid_reason)
            ),
            open_risk_on_day=tuple(
                active
                or day < failure.end_ms
                and day + DAY > entry
                or any(t.entry.time_ms < day + DAY and t.exit.time_ms >= day for t in trades)
                for day, active in zip(daily.calendar_dates, daily.open_risk_on_day)
            ),
        )
    return postings, daily


def _config_hash(book, arm, scenario, all_hours):
    market = book.market
    return domain_digest(
        "R21_TRACK_A_CONFIG_V1",
        (
            rule_hash(market.symbol),
            arm.value,
            scenario.value,
            market.start_ms,
            market.end_ms,
            book.tick,
            market.price_grid_tick,
            book.profile,
            CAPITAL,
            FRICTION,
            scenario.delay_ms,
            scenario.friction_scale,
            LONGEST_DELAY,
            all_hours,
        ),
    )


def _replay(tape, book, arm, scenario, base, all_hours):
    market = book.market
    symbol = market.symbol
    start = max(market.start_ms, SCORE_START_MS)
    digest = rule_hash(symbol)
    learner = arm in (Arm.AL, Arm.NO_CONTEXT)
    train = learner and scenario == Scenario.S1 and not all_hours
    names = feature_names(symbol, context=arm == Arm.AL)
    trades, decisions, labels, holds = [], [], [], []
    folds, models = [], []
    record = model = previous = None
    pending_until = last = -1
    nav = CAPITAL
    opportunities = iter(tape.opportunities)
    event = next(opportunities, None)
    schedule = [(s, e) for s, e in quarterly_refit_schedule() if s < market.end_ms and e > start]
    for fit, end in [(None, start), *schedule]:
        if fit is not None and learner:
            if train:
                record, model = _fit(labels, names, fit, end)
                if any(
                    h.scope == "LABEL"
                    and h.event_id[2] + Scenario.S1.delay_ms + book.spec.max_hold_ms < fit
                    for h in holds
                ):
                    record = replace(
                        record, status=FitStatus.FIT_FAILED, model_hash=None, eff_dof=0.0
                    )
                    model = None
            else:
                record, model = base.folds[len(folds)], base.models[len(models)]
                if (record.fit_ms, record.end_ms) != (fit, end) or record.model_hash != (
                    model.model_hash if model else None
                ):
                    raise ResearchError("Mismatched frozen fold")
            folds.append(record)
            models.append(model)
        while event is not None and event.decision_ms < end:
            op = event
            event = next(opportunities, None)
            t = timestamp(op.decision_ms)
            if (
                not market.start_ms <= t < market.end_ms
                or t <= last
                or t % STEP
                or op.symbol != symbol
                or op.rule_hash != digest
                or type(op.side) is not int
                or op.side not in (-1, 1)
            ):
                raise ResearchError("Invalid or duplicate opportunity")
            last = t
            if fit is None and not train:
                continue
            due = t + scenario.delay_ms
            key = op.event_id
            if arm == Arm.THINNED and not _thin(key, base, fit):
                decisions.append(Decision(key, due, "THINNED"))
                continue
            reason = _block(op, arm, book, scenario, nav, pending_until, previous, all_hours)
            if not reason:
                qty = order_quantity(nav, op.close, op.stop_fraction, book.profile.lot_step)
                if not book.admissible(qty, op.close, nav, scenario):
                    reason = "SIZE_OR_RESERVE"
            if reason:
                decisions.append(Decision(key, due, reason))
                continue
            gate, prediction = _gate(op, arm, model, names, record)
            if not gate:
                pending_until = due
            cancel, levels = book.executable(op, qty, nav, scenario)
            decision = Decision(
                key,
                due,
                cancel or gate or "FILLED",
                not cancel,
                prediction,
                record.model_hash if record else None,
                qty if not gate else ZERO,
            )
            decisions.append(decision)
            if cancel:
                continue
            if train:
                label = _label(book, op, arm == Arm.AL)
                if isinstance(label, Hold):
                    holds.append(label)
                else:
                    labels.append(label)
            if gate:
                continue
            result = book.resolve(op, qty, levels, nav, scenario)
            if isinstance(result, Hold):
                decisions[-1] = replace(decision, reason="HOLD")
                holds.append(result)
                break
            trades.append(result)
            previous = result.exit
            # Until this exit the only possible responses are PENDING or OCCUPIED.
            nav += result.net_pnl
        if holds and holds[-1].scope == "ACCOUNT":
            break
    else:
        if event is not None:
            raise ResearchError("Opportunity beyond replay calendar")
    postings, daily = _account(book, start, trades, holds, scenario)
    config = _config_hash(book, arm, scenario, all_hours)
    return TrackARunResult(
        symbol,
        arm,
        scenario,
        digest,
        config,
        daily,
        postings,
        tuple(trades),
        tuple(decisions),
        tuple(labels),
        tuple(folds),
        tuple(models),
        tape.masks,
        tuple(holds),
        sum(t.ambiguous_tie for t in trades)
        + sum(h.ambiguous_tie for h in holds if h.scope == "ACCOUNT"),
        all_hours or arm in (Arm.NO_CONTEXT, Arm.THINNED) or scenario != Scenario.S1,
    )


@exact
def run_track_a(
    tape: OpportunityTape,
    market: Market,
    arm: Arm | str,
    *,
    scenario: Scenario | str = Scenario.S1,
    base: TrackARunResult | None = None,
    diagnostic_24_7: bool = False,
) -> TrackARunResult:
    """S1 learns chronologically. Stress and 24/7 paths consume only frozen S1 fits."""
    if arm == "F5_B_96H":
        raise ResearchError("F5_B_96H is closed")
    arm, scenario = Arm(arm), Scenario(scenario)
    if tape.symbol != market.symbol or market.end_ms <= SCORE_START_MS:
        raise ResearchError("Mismatched symbol or empty scoring calendar")
    book = _Book(market)
    frozen = arm in (Arm.AL, Arm.NO_CONTEXT) and scenario != Scenario.S1
    if frozen or arm == Arm.THINNED:
        expected = Arm.AL if arm == Arm.THINNED else arm
        if (
            base is None
            or base.arm != expected
            or base.symbol != market.symbol
            or base.scenario != Scenario.S1
            or base.status != "OK"
            or base.rule_hash != rule_hash(tape.symbol)
            or base.config_hash != _config_hash(book, expected, Scenario.S1, False)
            or tuple(d.event_id for d in base.decisions)
            != tuple(e.event_id for e in tape.opportunities)
            or base.daily.calendar_dates
            != tuple(range(max(market.start_ms, SCORE_START_MS), market.end_ms, DAY))
        ):
            raise ResearchError("Matching S1 learned run required")
    result = _replay(tape, book, arm, scenario, base, False)
    if diagnostic_24_7 and result.status == "OK":
        diagnostic = _replay(
            tape,
            book,
            arm,
            scenario,
            result if arm in (Arm.AL, Arm.NO_CONTEXT) and not frozen else base,
            True,
        )
        return replace(result, diagnostic_24_7=diagnostic)
    return result


@dataclass(frozen=True, slots=True)
class Reconciliation:
    shared: tuple[EventId, ...]
    skipped: tuple[EventId, ...]
    blocked: tuple[EventId, ...]
    replacements: tuple[EventId, ...]
    common_complete: tuple[EventId, ...]
    occupied: tuple[tuple[EventId, ...], tuple[EventId, ...]]
    trades: tuple[tuple[Trade, ...], tuple[Trade, ...]]
    daily: tuple[DailyNavSeries, DailyNavSeries]


def reconcile(reference: TrackARunResult, alternative: TrackARunResult) -> Reconciliation:
    """Keep both full paths, including prices, fees, carry and returns for each ID/date."""
    if (
        reference.rule_hash != alternative.rule_hash
        or reference.daily.calendar_dates != alternative.daily.calendar_dates
    ):
        raise ResearchError("Unpaired tapes or calendars")
    left, right = ({t.event_id for t in result.trades} for result in (reference, alternative))
    occupied = tuple(
        tuple(d.event_id for d in run.decisions if d.reason in ("OCCUPIED", "PENDING"))
        for run in (reference, alternative)
    )
    blocked = tuple(d.event_id for d in alternative.decisions if not d.eligible)
    common_times = {m.decision_ms for m in reference.masks if m.common_complete}
    common_times.intersection_update(m.decision_ms for m in alternative.masks if m.common_complete)
    common = tuple(d.event_id for d in reference.decisions if d.event_id[2] in common_times)
    return Reconciliation(
        tuple(sorted(left & right)),
        tuple(sorted(left - right)),
        blocked,
        tuple(sorted(right - left)),
        common,
        occupied,
        (reference.trades, alternative.trades),
        (reference.daily, alternative.daily),
    )
