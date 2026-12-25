"""R2.1 Track B (BTCUSDT daily continuous risk & timing), in memory only.

All cash, financing, fee, slippage and valuation postings flow exclusively through
WP1 ``reduce_events`` and ``daily_nav_series`` from Track A. No DATA-04 or ATR inputs.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Sequence
from dataclasses import dataclass, replace
from decimal import ROUND_DOWN, Decimal
from enum import StrEnum
from math import exp, fsum, isfinite, log, sqrt, tanh
from operator import attrgetter

import numpy as np

from .._common import (
    DAY,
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
from ..ml_research.empirical.contracts import EXEC_FRAME_MS as STEP
from ..ml_research.empirical.contracts import HOLDOUT_CUTOFF_MS
from .contracts import INSTRUMENTS
from .economics import Fill, Mark, Posting, Settlement, reduce_events
from .r21_learner import (
    SCORE_START_MS,
    FitStatus,
    FittedRidgeModel,
    FoldFitRecord,
    fit_fold,
    mature_training_mask,
    quarterly_refit_schedule,
)
from .r21_track_a import DailyNavSeries, daily_nav_series

BTC = "BTCUSDT"
CAPITAL = D("10000")
CENT = D("0.01")
TARGET_VOL = 0.01
TARGET_VOL_DECIMAL = D("0.01")
BAND_RISK_MULTIPLIER = 0.1
FEE_RATE = D("0.0005")
SLIP_RATE = D("0.00015")
ONE_WAY_FRICTION = FEE_RATE + SLIP_RATE
ROUND_TRIP_FRICTION = 2 * ONE_WAY_FRICTION
BARS_PER_DAY = DAY // STEP  # 288
BARS_PER_4H = (4 * HOUR) // STEP  # 48
RISK_WINDOW_DAYS = 28
RISK_CLOSES_REQUIRED = RISK_WINDOW_DAYS * BARS_PER_DAY + 1  # 8,065
SCALED_PARENT_LOOKBACK = 28
BL_FEATURES = ("log_v1", "log_v7", "log_v28")


class PolicyB(StrEnum):
    """Selectable Track B policies, controls, and interaction diagnostic."""

    BD = "BD"
    BL = "BL"
    BT = "BT"
    CASH = "CASH"
    BH = "BH"
    M = "M"
    SCALED_PARENT = "SCALED_PARENT"
    BT_BL = "BT_BL"


SELECTABLE_POLICIES = frozenset({PolicyB.BD, PolicyB.BL, PolicyB.BT})
CONTROL_POLICIES = frozenset({PolicyB.CASH, PolicyB.BH, PolicyB.M, PolicyB.SCALED_PARENT})


class ScenarioB(StrEnum):
    """Track B execution friction, financing and delay scenarios."""

    S1 = "S1"
    S2 = "S2"
    S5 = "S5"
    SLOW = "SLOW"
    COMBINED = "COMBINED"

    @property
    def delay_ms(self) -> int:
        return 15 * MINUTE if self in (ScenarioB.SLOW, ScenarioB.COMBINED) else 5 * MINUTE

    @property
    def friction_scale(self) -> Decimal:
        return D("1.5") if self in (ScenarioB.S2, ScenarioB.COMBINED) else D(1)

    @property
    def adverse_only_funding(self) -> bool:
        return self in (ScenarioB.S5, ScenarioB.COMBINED)


def policy_rule_hash(policy: PolicyB | str) -> str:
    p = PolicyB(policy)
    return domain_digest(
        "R21_TRACK_B_RULE_V1",
        (
            BTC,
            p.value,
            "b=0.01",
            "band=0.1*b",
            "5m_rv_1_7_28",
            "4h_trend_28d_long_only" if p in (PolicyB.BT, PolicyB.BT_BL) else "risk_only",
            BL_FEATURES if p in (PolicyB.BL, PolicyB.BT_BL) else (),
        ),
    )


def vol_target_weight(variance: float, *, b: float = TARGET_VOL) -> float:
    """Return w(v) = min(1, b / sqrt(v)) for positive finite daily variance v."""
    if not (isfinite(variance) and variance > 0.0 and isfinite(b) and b > 0.0):
        raise ResearchError("Variance and target volatility must be finite and positive")
    return min(1.0, b / sqrt(variance))


def trend_gate(close_now: float, close_28d_ago: float, v28: float) -> float:
    """Return long-only trend gate g = (1 + tanh(log(C[t]/C[t-28d]) / sqrt(28*V28))) / 2."""
    if not (
        isfinite(close_now)
        and close_now > 0.0
        and isfinite(close_28d_ago)
        and close_28d_ago > 0.0
        and isfinite(v28)
        and v28 > 0.0
    ):
        raise ResearchError("Invalid trend gate inputs")
    z = log(close_now / close_28d_ago) / sqrt(RISK_WINDOW_DAYS * v28)
    if not isfinite(z):
        raise ResearchError("Non-finite trend z-score")
    return 0.5 * (1.0 + tanh(z))


@dataclass(frozen=True, slots=True)
class Bar5m:
    """5m traded BTCUSDT bar.

    ``open`` and ``margin_safe`` are known at ``open_ms``.
    ``close`` is known at ``available_ms`` (defaults to ``open_ms + 5m``).
    ``label_available_ms`` optionally delays training-label publication only.
    """

    open_ms: int
    open: Decimal
    close: Decimal
    available_ms: int | None = None
    valid_open: bool = True
    valid_close: bool = True
    margin_safe: bool = True
    label_available_ms: int | None = None


@dataclass(frozen=True, slots=True)
class Bar4h:
    """Optional explicit closing 4h traded bar for BT timing."""

    close_ms: int
    available_ms: int
    close: Decimal
    valid: bool = True


@dataclass(frozen=True, slots=True)
class TrackBMarket:
    """In-memory BTCUSDT market inputs for Track B replay.

    ``bars`` may start earlier than ``start_ms`` for 28-day warm-up, while all
    timestamps must remain strictly inside ``[0, end_ms)`` with ``end_ms <= HOLDOUT_CUTOFF_MS``.
    ``price_grid_tick`` defaults to ``0.01`` (NB-01: never round historical BTC prices to 0.10).
    """

    start_ms: int
    end_ms: int
    bars: tuple[Bar5m, ...]
    marks: tuple[Mark, ...]
    settlements: tuple[Settlement, ...]
    funding_times: tuple[int, ...]
    symbol: str = BTC
    bars_4h: tuple[Bar4h, ...] | None = None
    price_grid_tick: Decimal = CENT
    initial_cash: Decimal = CAPITAL


@dataclass(frozen=True, slots=True)
class DailyRiskInputs:
    """Causal Track B inputs available at midnight ``decision_ms``."""

    decision_ms: int
    v1: float | None
    v7: float | None
    v28: float | None
    d_var: float | None
    close_4h: float | None
    close_4h_28d: float | None
    trend_g: float | None
    risk_valid: bool
    trend_valid: bool

    @property
    def common_valid(self) -> bool:
        return self.risk_valid and self.trend_valid


@dataclass(frozen=True, slots=True)
class BLLabel:
    """Forward 24h open-to-open realized variance label for BL training."""

    decision_ms: int
    start_ms: int
    horizon_ms: int
    available_ms: int
    d_var: float
    realized_y: float
    log_ratio_target: float
    features: tuple[float, float, float]


@dataclass(frozen=True, slots=True)
class BLFoldModel:
    """Frozen quarterly BL fold record paired with training-only Duan smearing."""

    record: FoldFitRecord
    model: FittedRidgeModel | None
    smearing: float | None

    @property
    def bl_model_hash(self) -> str | None:
        if self.model is None or self.smearing is None or self.record.status != FitStatus.OK:
            return None
        return domain_digest(
            "R21_TRACK_B_BL_MODEL_V1",
            (self.model.model_hash, float.hex(self.smearing)),
        )


@dataclass(frozen=True, slots=True)
class TrackBDecision:
    """Per-midnight decision, risk-band, execution and diagnostic audit record."""

    decision_ms: int
    scheduled_exec_ms: int
    policy: PolicyB
    target_weight: float | None
    marked_weight: Decimal | None
    nav_decision: Decimal | None
    mark_decision: Decimal | None
    drift: float | None
    risk_drift: float | None
    band_triggered: bool
    band_override: bool
    no_new_risk: bool
    reason: str
    delta_qty: Decimal = ZERO
    fill: Fill | None = None
    v28: float | None = None
    d_var: float | None = None
    l_var: float | None = None
    trend_g: float | None = None
    scale_factor: float | None = None
    model_hash: str | None = None
    qlike_l: float | None = None
    qlike_d: float | None = None
    realized_y: float | None = None


@dataclass(frozen=True, slots=True)
class TrackBHold:
    """Explicit accounting or terminal flattening hold."""

    start_ms: int
    end_ms: int
    reason: str
    fills: tuple[Fill, ...]


@dataclass(frozen=True, slots=True)
class QLikeDiagnostics:
    """Out-of-fold BL variance-forecast QLIKE, calibration and high-loss-day diagnostics."""

    n_scored: int
    mean_qlike_l: float | None
    mean_qlike_d: float | None
    mean_qlike_improvement: float | None
    calibration_ratio_l: float | None
    calibration_ratio_d: float | None
    high_vol_days: int
    high_vol_qlike_l: float | None
    high_vol_qlike_d: float | None
    high_vol_calibration_l: float | None
    high_vol_mean_w_l: float | None
    high_vol_mean_w_d: float | None
    high_loss_days: int
    high_loss_qlike_l: float | None
    high_loss_qlike_d: float | None
    high_loss_mean_w_l: float | None
    high_loss_mean_w_d: float | None


@dataclass(frozen=True, slots=True)
class TrackBAttribution:
    """Complete economic and risk attribution over a Track B run."""

    valid_days: int
    total_days: int
    initial_nav: Decimal
    final_nav: Decimal | None
    net_pnl: Decimal | None
    gross_price_pnl: Decimal
    total_fee_cost: Decimal
    total_slip_cost: Decimal
    total_funding_pnl: Decimal
    mean_daily_return: float | None
    compounded_wealth: float | None
    realized_daily_vol: float | None
    realized_annualized_vol: float | None
    mean_daily_turnover: float | None
    mean_signed_exposure: float | None
    mean_abs_exposure: float | None
    mean_excess_loss: float | None
    max_excess_loss: float | None
    excess_loss_days: int
    mean_utility: float | None
    max_drawdown: float | None


@dataclass(frozen=True, slots=True)
class ExposureMatchDiagnostics:
    """Causal exposure and realized beta match between candidate and scaled parent."""

    n_common_days: int
    mean_candidate_exposure: float | None
    mean_scaled_parent_exposure: float | None
    residual_exposure_mismatch: float | None
    mean_abs_exposure_mismatch: float | None
    candidate_beta: float | None
    scaled_parent_beta: float | None
    realized_beta_mismatch: float | None


@dataclass(frozen=True, slots=True)
class TrackBRunResult:
    """Immutable result of one Track B policy, control or diagnostic replay."""

    symbol: str
    policy: PolicyB
    scenario: ScenarioB
    band_enabled: bool
    selectable: bool
    control_only: bool
    diagnostic_only: bool
    rule_hash: str
    config_hash: str
    daily: DailyNavSeries
    daily_signed_exposure: tuple[float | None, ...]
    daily_abs_exposure: tuple[float | None, ...]
    postings: tuple[Posting, ...]
    fills: tuple[Fill, ...]
    decisions: tuple[TrackBDecision, ...]
    risk_inputs: tuple[DailyRiskInputs, ...]
    labels: tuple[BLLabel, ...]
    folds: tuple[FoldFitRecord, ...]
    bl_models: tuple[BLFoldModel, ...]
    holds: tuple[TrackBHold, ...]
    attribution: TrackBAttribution
    qlike: QLikeDiagnostics | None = None
    exposure_match: ExposureMatchDiagnostics | None = None
    candidate_policy: PolicyB | None = None
    candidate_config_hash: str | None = None
    parent_policy: PolicyB | None = None
    parent_config_hash: str | None = None
    base_config_hash: str | None = None

    @property
    def status(self) -> str:
        return "HOLD" if self.holds or not all(self.daily.valid_date) else "OK"


def _finite_dec(*values: object) -> bool:
    return all(isinstance(v, Decimal) and v.is_finite() for v in values)


def _floor_to_step(amount: Decimal, step: Decimal) -> Decimal:
    return (amount / step).to_integral_value(rounding=ROUND_DOWN) * step


def _slice_events(rows: Sequence, start: int, end: int):
    key = attrgetter("time_ms")
    return rows[bisect_left(rows, start, key=key) : bisect_left(rows, end, key=key)]


def _ordered_events(
    marks: Sequence[Mark],
    settlements: Sequence[Settlement],
    fills: Sequence[Fill],
    scenario: ScenarioB,
):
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
        elif isinstance(event, Settlement) and scenario.adverse_only_funding and q * event.rate < 0:
            event = replace(event, rate=ZERO)
        yield event


def _make_fill(
    exec_ms: int,
    phase: str,
    delta: Decimal,
    raw: Decimal,
    scenario: ScenarioB,
    policy: PolicyB,
    decision_ms: int,
    tag: str = "REBAL",
) -> Fill:
    scale = scenario.friction_scale
    slip_dir = D(1) if delta > 0 else D(-1)
    price = raw * (D(1) + slip_dir * SLIP_RATE * scale)
    fee = abs(delta * price) * FEE_RATE * scale
    source = domain_digest(
        "R21_TRACK_B_EXEC_V1",
        (BTC, policy.value, scenario.value, tag, decision_ms, exec_ms, phase),
    )
    return Fill(exec_ms, phase, delta, raw, price, fee, source)


class _TrackBBook:
    """Validated in-memory 5m/4h bars, marks, settlements and causal input engine."""

    def __init__(self, market: TrackBMarket):
        if market.symbol != BTC:
            raise ResearchError("Track B supports BTCUSDT only")
        self.market = market
        self.profile = INSTRUMENTS[BTC]
        self.price_tick = decimal(market.price_grid_tick)
        self.capital = decimal(market.initial_cash)
        if (
            not 0 <= timestamp(market.start_ms) < timestamp(market.end_ms) <= HOLDOUT_CUTOFF_MS
            or market.start_ms % DAY
            or market.end_ms % DAY
            or market.end_ms <= SCORE_START_MS
            or self.price_tick <= 0
            or self.capital <= 0
        ):
            raise ResearchError("Invalid Track B calendar, tick or initial capital")
        self.score_start = max(market.start_ms, SCORE_START_MS)

        self.bars_by_open: dict[int, Bar5m] = {}
        self.closes_by_close: dict[int, tuple[float, int]] = {}
        last_open = -1
        for bar in market.bars:
            o_ms = timestamp(bar.open_ms)
            if o_ms >= market.end_ms or o_ms % STEP or o_ms <= last_open:
                raise ResearchError("Invalid 5m execution grid or order")
            c_ms = o_ms + STEP
            avail = c_ms if bar.available_ms is None else timestamp(bar.available_ms)
            if avail < c_ms:
                raise ResearchError("5m bar available before bar close")
            if bar.label_available_ms is not None:
                timestamp(bar.label_available_ms)
            self.bars_by_open[o_ms] = bar
            if bar.valid_close is True and _finite_dec(bar.close) and bar.close > 0:
                c_f = float(bar.close)
                if isfinite(c_f) and c_f > 0.0:
                    self.closes_by_close[c_ms] = (c_f, avail)
            last_open = o_ms

        self.bars_4h_map: dict[int, tuple[float, int]] | None = None
        if market.bars_4h is not None:
            bars_4h_map: dict[int, tuple[float, int]] = {}
            last_4h = -1
            for b4 in market.bars_4h:
                c_ms = timestamp(b4.close_ms)
                avail = timestamp(b4.available_ms)
                if c_ms > market.end_ms or c_ms % (4 * HOUR) or c_ms <= last_4h or avail < c_ms:
                    raise ResearchError("Invalid 4h bar grid, order or availability")
                if b4.valid is True and _finite_dec(b4.close) and b4.close > 0:
                    c_f = float(b4.close)
                    if isfinite(c_f) and c_f > 0.0:
                        bars_4h_map[c_ms] = (c_f, avail)
                last_4h = c_ms
            self.bars_4h_map = bars_4h_map

        for series in (
            market.funding_times,
            (m.time_ms for m in market.marks),
            (s.time_ms for s in market.settlements),
        ):
            prev = -1
            for t in series:
                if not 0 <= timestamp(t) < market.end_ms or t <= prev:
                    raise ResearchError("Invalid mark or settlement clock or order")
                prev = t

        self.marks_by_close: dict[int, Mark] = {}
        self.marks_by_time: dict[int, Mark] = {}
        for m in market.marks:
            if (
                m.close_ms % STEP == 0
                and m.close_ms <= m.time_ms < m.close_ms + STEP
                and m.source != "LAST_CLOSED_5M_PROXY"
                and _finite_dec(m.price)
                and m.price > 0
            ):
                self.marks_by_close[m.close_ms] = m
                self.marks_by_time[m.time_ms] = m

        # Precompute complete UTC-day RV and max availability without bridging any gap.
        self._day_rv_cache: dict[int, tuple[float, int] | None] = {}
        self._bucket_4h_cache: dict[int, tuple[float, int] | None] = {}

    def day_rv(self, day_start_ms: int) -> tuple[float, int] | None:
        """Return (RV_d, max_available_ms) for complete UTC day [d, d + DAY), else None."""
        cached = self._day_rv_cache.get(day_start_ms, ...)
        if cached is not ...:
            return cached
        first = self.closes_by_close.get(day_start_ms)
        if first is None:
            self._day_rv_cache[day_start_ms] = None
            return None
        prev_c, max_avail = first
        sq_returns: list[float] = []
        for k in range(1, BARS_PER_DAY + 1):
            item = self.closes_by_close.get(day_start_ms + k * STEP)
            if item is None:
                self._day_rv_cache[day_start_ms] = None
                return None
            cur_c, avail = item
            max_avail = max(max_avail, avail)
            lr = log(cur_c / prev_c)
            sq_returns.append(lr * lr)
            prev_c = cur_c
        rv = fsum(sq_returns)
        result = (rv, max_avail) if isfinite(rv) else None
        self._day_rv_cache[day_start_ms] = result
        return result

    def closing_4h(self, close_ms: int, decision_ms: int) -> float | None:
        """Return complete 4h traded close at ``close_ms`` available by ``decision_ms``."""
        if self.bars_4h_map is not None:
            item = self.bars_4h_map.get(close_ms)
            if item is None or item[1] > decision_ms:
                return None
            return item[0]
        cached = self._bucket_4h_cache.get(close_ms, ...)
        if cached is ...:
            max_avail = -1
            last_close = 0.0
            ok = True
            for k in range(1, BARS_PER_4H + 1):
                c_ms = close_ms - (BARS_PER_4H - k) * STEP
                item = self.closes_by_close.get(c_ms)
                if item is None:
                    ok = False
                    break
                last_close, avail = item
                max_avail = max(max_avail, avail)
            cached = (last_close, max_avail) if ok else None
            self._bucket_4h_cache[close_ms] = cached
        if cached is None or cached[1] > decision_ms:
            return None
        return cached[0]

    def daily_inputs(self, decision_ms: int) -> DailyRiskInputs:
        """Compute causal V1, V7, V28, D and 4h trend gate strictly available by ``decision_ms``."""
        rvs: list[float] = []
        risk_ok = True
        for offset in range(1, RISK_WINDOW_DAYS + 1):
            rec = self.day_rv(decision_ms - offset * DAY)
            if rec is None or rec[1] > decision_ms:
                risk_ok = False
                break
            rvs.append(rec[0])

        v1 = v7 = v28 = d_var = None
        if risk_ok:
            c_v1 = rvs[0]
            c_v7 = fsum(rvs[:7]) / 7.0
            c_v28 = fsum(rvs) / float(RISK_WINDOW_DAYS)
            if (
                isfinite(c_v1)
                and c_v1 > 0.0
                and isfinite(c_v7)
                and c_v7 > 0.0
                and isfinite(c_v28)
                and c_v28 > 0.0
            ):
                v1, v7, v28 = c_v1, c_v7, c_v28
                d_var = (v1 + v7 + v28) / 3.0
            else:
                risk_ok = False

        c_now = self.closing_4h(decision_ms, decision_ms)
        c_prev = self.closing_4h(decision_ms - RISK_WINDOW_DAYS * DAY, decision_ms)
        trend_g = None
        trend_ok = False
        if risk_ok and v28 is not None and c_now is not None and c_prev is not None:
            trend_g = trend_gate(c_now, c_prev, v28)
            trend_ok = isfinite(trend_g)

        return DailyRiskInputs(
            decision_ms=decision_ms,
            v1=v1,
            v7=v7,
            v28=v28,
            d_var=d_var,
            close_4h=c_now,
            close_4h_28d=c_prev,
            trend_g=trend_g,
            risk_valid=risk_ok,
            trend_valid=trend_ok,
        )

    def forward_variance_y(self, decision_ms: int) -> tuple[float, int] | None:
        """Compute y(t) = sum of 288 squared 5m log open-to-open returns from t+5m to t+24h+5m.

        Returns ``(y, available_ms)`` if all 289 opens are strictly inside ``end_ms``, valid,
        positive, finite and ``y > 0``; otherwise ``None``.
        """
        start_open = decision_ms + STEP
        end_open = decision_ms + DAY + STEP
        if end_open >= self.market.end_ms:
            return None
        first = self.bars_by_open.get(start_open)
        if first is None or first.valid_open is not True or not _finite_dec(first.open):
            return None
        if first.open <= 0:
            return None
        prev_o = float(first.open)
        if not isfinite(prev_o) or prev_o <= 0.0:
            return None
        available = end_open
        if first.label_available_ms is not None:
            available = max(available, first.label_available_ms)
        sq_returns: list[float] = []
        for k in range(1, BARS_PER_DAY + 1):
            bar = self.bars_by_open.get(start_open + k * STEP)
            if bar is None or bar.valid_open is not True or not _finite_dec(bar.open):
                return None
            if bar.open <= 0:
                return None
            cur_o = float(bar.open)
            if not isfinite(cur_o) or cur_o <= 0.0:
                return None
            if bar.label_available_ms is not None:
                available = max(available, bar.label_available_ms)
            lr = log(cur_o / prev_o)
            sq_returns.append(lr * lr)
            prev_o = cur_o
        y = fsum(sq_returns)
        if not isfinite(y) or y <= 0.0:
            return None
        return y, available

    def mark_at(self, time_ms: int) -> Mark | None:
        """Latest valid closed 5m mark strictly under 5m old and available by ``time_ms``."""
        slot = time_ms // STEP * STEP
        m = self.marks_by_close.get(slot)
        if m is not None and m.time_ms <= time_ms and 0 <= time_ms - m.close_ms < STEP:
            return m
        return None

    def reduce(
        self, start: int, end: int, cash: Decimal, fills: Sequence[Fill], scenario: ScenarioB
    ) -> tuple[Posting, ...]:
        data = self.market
        ft = data.funding_times
        schedule = ft[bisect_left(ft, start) : bisect_left(ft, end)]
        events = _ordered_events(
            _slice_events(data.marks, start, end),
            _slice_events(data.settlements, start, end),
            fills,
            scenario,
        )
        return reduce_events(
            events,
            initial_cash=cash,
            start_ms=start,
            end_ms=end,
            funding_times=schedule,
            tick=self.price_tick,
            lot_step=self.profile.lot_step,
        )


def compute_daily_risk_inputs(
    market: TrackBMarket, *, start_ms: int | None = None, end_ms: int | None = None
) -> tuple[DailyRiskInputs, ...]:
    """Compute causal Track B daily inputs on exact UTC midnights in ``[start_ms, end_ms)``."""
    book = _TrackBBook(market)
    s = book.score_start if start_ms is None else timestamp(start_ms)
    e = market.end_ms if end_ms is None else timestamp(end_ms)
    if s % DAY or e % DAY or not 0 <= s < e <= market.end_ms:
        raise ResearchError("Invalid daily input window")
    return tuple(book.daily_inputs(day) for day in range(s, e, DAY))


def _fit_bl_fold(labels: Sequence[BLLabel], fit_ms: int, end_ms: int) -> BLFoldModel:
    if labels:
        x = np.array([row.features for row in labels], dtype=np.float64)
        y = np.array([row.log_ratio_target for row in labels], dtype=np.float64)
        starts = np.array([row.start_ms for row in labels], dtype=np.int64)
        horizons = np.array([row.horizon_ms for row in labels], dtype=np.int64)
        avails = np.array([row.available_ms for row in labels], dtype=np.int64)
    else:
        x = np.empty((0, len(BL_FEATURES)), dtype=np.float64)
        y = np.empty(0, dtype=np.float64)
        starts = np.empty(0, dtype=np.int64)
        horizons = np.empty(0, dtype=np.int64)
        avails = np.empty(0, dtype=np.int64)

    record, model = fit_fold(
        x,
        y,
        BL_FEATURES,
        start_ms=starts,
        horizon_ms=horizons,
        available_ms=avails,
        fit_ms=fit_ms,
        end_ms=end_ms,
        weight_overlaps=False,
    )
    if record.status != FitStatus.OK or model is None:
        return BLFoldModel(record, None, None)

    mask = mature_training_mask(horizons, avails, fit_ms)
    x_train = x[mask]
    y_train = y[mask]
    try:
        preds = model.predict(x_train, BL_FEATURES)
        with np.errstate(over="raise", invalid="raise"):
            smearing = float(np.mean(np.exp(y_train - preds)))
    except (ArithmeticError, ValueError, FloatingPointError):
        failed = replace(record, status=FitStatus.FIT_FAILED, model_hash=None, eff_dof=0.0)
        return BLFoldModel(failed, None, None)

    if not isfinite(smearing) or smearing <= 0.0:
        failed = replace(record, status=FitStatus.FIT_FAILED, model_hash=None, eff_dof=0.0)
        return BLFoldModel(failed, None, None)
    return BLFoldModel(record, model, smearing)


def _predict_bl_variance(
    fold_model: BLFoldModel | None, inputs: DailyRiskInputs
) -> tuple[float | None, str]:
    if fold_model is None:
        return None, "PRE_FIT"
    if (
        fold_model.record.status != FitStatus.OK
        or fold_model.model is None
        or fold_model.smearing is None
    ):
        return None, fold_model.record.status.value
    if not inputs.risk_valid or inputs.v1 is None or inputs.v7 is None or inputs.v28 is None:
        return None, "MISSING_RISK_INPUT"
    if inputs.d_var is None or inputs.d_var <= 0.0:
        return None, "MISSING_RISK_INPUT"
    feats = [[log(inputs.v1), log(inputs.v7), log(inputs.v28)]]
    try:
        pred = float(fold_model.model.predict(feats, BL_FEATURES)[0])
        l_var = inputs.d_var * exp(pred) * fold_model.smearing
    except (ArithmeticError, ValueError, OverflowError):
        return None, "INVALID_PREDICTION"
    if not isfinite(l_var) or l_var <= 0.0:
        return None, "INVALID_PREDICTION"
    return l_var, ""


def _time_weighted_exposures(
    postings: Sequence[Posting], start_ms: int, end_ms: int, valid_flags: Sequence[bool]
) -> tuple[tuple[float | None, ...], tuple[float | None, ...]]:
    """Compute exact millisecond time-weighted signed and absolute exposure per UTC day."""
    days = tuple(range(start_ms, end_ms, DAY))
    signed_out: list[float | None] = []
    abs_out: list[float | None] = []
    idx = 0
    n_post = len(postings)
    q = ZERO
    cur_nav = None
    cur_mark: Decimal | None = None

    for day_idx, day_start in enumerate(days):
        day_end = day_start + DAY
        if not valid_flags[day_idx]:
            signed_out.append(None)
            abs_out.append(None)
            while idx < n_post and postings[idx].time_ms <= day_end:
                p = postings[idx]
                if p.phase == "SNAPSHOT" and p.time_ms == day_end:
                    idx += 1
                    break
                idx += 1
            continue

        cursor = day_start
        weighted_signed = 0.0
        weighted_abs = 0.0

        while idx < n_post:
            p = postings[idx]
            if p.time_ms > day_end:
                break
            if p.phase == "SNAPSHOT" and p.time_ms == day_end:
                if (
                    day_end > cursor
                    and q != ZERO
                    and cur_nav is not None
                    and cur_nav > 0
                    and cur_mark is not None
                ):
                    exp_val = float((q * cur_mark) / cur_nav)
                    dt = day_end - cursor
                    weighted_signed += exp_val * dt
                    weighted_abs += abs(exp_val) * dt
                cursor = day_end
                q = p.quantity
                cur_nav = p.nav
                cur_mark = p.mark.price if p.mark is not None else cur_mark
                idx += 1
                break
            if p.time_ms == day_end and p.phase in ("EXIT", "OPEN"):
                break
            if (
                p.time_ms > cursor
                and q != ZERO
                and cur_nav is not None
                and cur_nav > 0
                and cur_mark is not None
            ):
                exp_val = float((q * cur_mark) / cur_nav)
                dt = p.time_ms - cursor
                weighted_signed += exp_val * dt
                weighted_abs += abs(exp_val) * dt
            cursor = max(cursor, p.time_ms)
            q = p.quantity
            cur_nav = p.nav
            if p.mark is not None:
                cur_mark = p.mark.price
            idx += 1

        if (
            day_end > cursor
            and q != ZERO
            and cur_nav is not None
            and cur_nav > 0
            and cur_mark is not None
        ):
            exp_val = float((q * cur_mark) / cur_nav)
            dt = day_end - cursor
            weighted_signed += exp_val * dt
            weighted_abs += abs(exp_val) * dt
        signed_out.append(weighted_signed / DAY)
        abs_out.append(weighted_abs / DAY)

    return tuple(signed_out), tuple(abs_out)


def _nav_max_drawdown(dates: Sequence[int], returns: Sequence[float]) -> float | None:
    """Compounded fractional NAV drawdown restarting across calendar gaps."""
    if not returns:
        return None
    max_dd = 0.0
    wealth = 1.0
    peak = 1.0
    prev_day: int | None = None
    for day, r in zip(dates, returns, strict=True):
        if prev_day is not None and day - prev_day != DAY:
            wealth = 1.0
            peak = 1.0
        wealth *= 1.0 + r
        peak = max(peak, wealth)
        dd = 1.0 - wealth / peak if peak > 0.0 else 1.0
        max_dd = max(max_dd, dd)
        prev_day = day
    return max_dd


def _build_attribution(
    daily: DailyNavSeries,
    signed_exp: Sequence[float | None],
    abs_exp: Sequence[float | None],
    initial_cash: Decimal,
) -> TrackBAttribution:
    valid_dates: list[int] = []
    valid_returns: list[float] = []
    valid_turnovers: list[float] = []
    valid_signed: list[float] = []
    valid_abs: list[float] = []
    gross_pnl = ZERO
    fees = ZERO
    slip = ZERO
    funding = ZERO
    final_nav: Decimal | None = None

    for i, ok in enumerate(daily.valid_date):
        if not ok:
            continue
        r_dec = daily.daily_return[i]
        t_dec = daily.daily_turnover[i]
        if r_dec is None or t_dec is None:
            continue
        valid_dates.append(daily.calendar_dates[i])
        valid_returns.append(float(r_dec))
        valid_turnovers.append(float(t_dec))
        if signed_exp[i] is not None:
            valid_signed.append(signed_exp[i])
        if abs_exp[i] is not None:
            valid_abs.append(abs_exp[i])
        gross_pnl += daily.gross_price_pnl[i] or ZERO
        fees += daily.fee_cost[i] or ZERO
        slip += daily.slip_cost[i] or ZERO
        funding += daily.funding_pnl[i] or ZERO
        final_nav = daily.nav_end[i]

    n = len(valid_returns)
    if n == 0:
        return TrackBAttribution(
            valid_days=0,
            total_days=len(daily.calendar_dates),
            initial_nav=initial_cash,
            final_nav=None,
            net_pnl=None,
            gross_price_pnl=ZERO,
            total_fee_cost=ZERO,
            total_slip_cost=ZERO,
            total_funding_pnl=ZERO,
            mean_daily_return=None,
            compounded_wealth=None,
            realized_daily_vol=None,
            realized_annualized_vol=None,
            mean_daily_turnover=None,
            mean_signed_exposure=None,
            mean_abs_exposure=None,
            mean_excess_loss=None,
            max_excess_loss=None,
            excess_loss_days=0,
            mean_utility=None,
            max_drawdown=None,
        )

    mean_r = fsum(valid_returns) / n
    wealth = 1.0
    for r in valid_returns:
        wealth *= 1.0 + r
    comp_wealth = wealth - 1.0
    if n >= 2:
        daily_vol = float(np.std(np.array(valid_returns, dtype=np.float64), ddof=1))
    else:
        daily_vol = 0.0
    ann_vol = daily_vol * sqrt(365.0)
    excess_losses = [max(0.0, -r - TARGET_VOL) for r in valid_returns]
    utilities = [r - loss for r, loss in zip(valid_returns, excess_losses, strict=True)]
    mdd = _nav_max_drawdown(valid_dates, valid_returns)

    return TrackBAttribution(
        valid_days=n,
        total_days=len(daily.calendar_dates),
        initial_nav=initial_cash,
        final_nav=final_nav,
        net_pnl=(final_nav - initial_cash) if final_nav is not None else None,
        gross_price_pnl=gross_pnl,
        total_fee_cost=fees,
        total_slip_cost=slip,
        total_funding_pnl=funding,
        mean_daily_return=mean_r,
        compounded_wealth=comp_wealth,
        realized_daily_vol=daily_vol,
        realized_annualized_vol=ann_vol,
        mean_daily_turnover=fsum(valid_turnovers) / n,
        mean_signed_exposure=fsum(valid_signed) / len(valid_signed) if valid_signed else None,
        mean_abs_exposure=fsum(valid_abs) / len(valid_abs) if valid_abs else None,
        mean_excess_loss=fsum(excess_losses) / n,
        max_excess_loss=max(excess_losses),
        excess_loss_days=sum(1 for loss in excess_losses if loss > 0.0),
        mean_utility=fsum(utilities) / n,
        max_drawdown=mdd,
    )


def _build_qlike_diagnostics(
    decisions: Sequence[TrackBDecision], daily: DailyNavSeries
) -> QLikeDiagnostics:
    ret_by_day = {
        day: float(r)
        for day, ok, r in zip(daily.calendar_dates, daily.valid_date, daily.daily_return)
        if ok and r is not None
    }
    scored = [
        d
        for d in decisions
        if d.qlike_l is not None
        and d.qlike_d is not None
        and d.realized_y is not None
        and d.l_var is not None
        and d.d_var is not None
    ]
    n = len(scored)
    if n == 0:
        return QLikeDiagnostics(
            0,
            None,
            None,
            None,
            None,
            None,
            0,
            None,
            None,
            None,
            None,
            None,
            0,
            None,
            None,
            None,
            None,
        )

    ql_l = [d.qlike_l for d in scored]
    ql_d = [d.qlike_d for d in scored]
    cal_l = [d.realized_y / d.l_var for d in scored]
    cal_d = [d.realized_y / d.d_var for d in scored]

    high_vol = [d for d in scored if sqrt(d.realized_y) > TARGET_VOL]
    high_loss = [
        d for d in scored if d.decision_ms in ret_by_day and ret_by_day[d.decision_ms] < -TARGET_VOL
    ]

    def _avg(vals: Sequence[float]) -> float | None:
        return fsum(vals) / len(vals) if vals else None

    return QLikeDiagnostics(
        n_scored=n,
        mean_qlike_l=_avg(ql_l),
        mean_qlike_d=_avg(ql_d),
        mean_qlike_improvement=_avg([qd - ql for qd, ql in zip(ql_d, ql_l, strict=True)]),
        calibration_ratio_l=_avg(cal_l),
        calibration_ratio_d=_avg(cal_d),
        high_vol_days=len(high_vol),
        high_vol_qlike_l=_avg([d.qlike_l for d in high_vol]),
        high_vol_qlike_d=_avg([d.qlike_d for d in high_vol]),
        high_vol_calibration_l=_avg([d.realized_y / d.l_var for d in high_vol]),
        high_vol_mean_w_l=_avg([vol_target_weight(d.l_var) for d in high_vol]),
        high_vol_mean_w_d=_avg([vol_target_weight(d.d_var) for d in high_vol]),
        high_loss_days=len(high_loss),
        high_loss_qlike_l=_avg([d.qlike_l for d in high_loss]),
        high_loss_qlike_d=_avg([d.qlike_d for d in high_loss]),
        high_loss_mean_w_l=_avg([vol_target_weight(d.l_var) for d in high_loss]),
        high_loss_mean_w_d=_avg([vol_target_weight(d.d_var) for d in high_loss]),
    )


def exposure_match_diagnostics(
    candidate: TrackBRunResult,
    scaled_parent: TrackBRunResult,
    *,
    market: TrackBMarket | None = None,
    benchmark_returns: Sequence[tuple[int, float]] | None = None,
) -> ExposureMatchDiagnostics:
    """Report causal exposure mismatch and realized beta mismatch on common valid dates."""
    if candidate.daily.calendar_dates != scaled_parent.daily.calendar_dates:
        raise ResearchError("Unpaired calendars for exposure match")

    bench_map: dict[int, float] = {}
    if benchmark_returns is not None:
        bench_map = {timestamp(d): float(r) for d, r in benchmark_returns if isfinite(r)}
    elif market is not None:
        book = _TrackBBook(market)
        for day in candidate.daily.calendar_dates:
            m0 = book.mark_at(day)
            m1 = book.mark_at(day + DAY)
            if m0 is not None and m1 is not None and m0.price > 0:
                bench_map[day] = float(m1.price / m0.price - D(1))

    cand_exps: list[float] = []
    par_exps: list[float] = []
    cand_rets: list[float] = []
    par_rets: list[float] = []
    bench_rets: list[float] = []

    for i, day in enumerate(candidate.daily.calendar_dates):
        if not (candidate.daily.valid_date[i] and scaled_parent.daily.valid_date[i]):
            continue
        ce = candidate.daily_signed_exposure[i]
        pe = scaled_parent.daily_signed_exposure[i]
        cr = candidate.daily.daily_return[i]
        pr = scaled_parent.daily.daily_return[i]
        if ce is None or pe is None or cr is None or pr is None:
            continue
        cand_exps.append(ce)
        par_exps.append(pe)
        if day in bench_map:
            cand_rets.append(float(cr))
            par_rets.append(float(pr))
            bench_rets.append(bench_map[day])

    n = len(cand_exps)
    if n == 0:
        return ExposureMatchDiagnostics(0, None, None, None, None, None, None, None)

    diffs = [c - p for c, p in zip(cand_exps, par_exps, strict=True)]
    cand_beta = par_beta = beta_mismatch = None
    if len(bench_rets) >= 2:
        b_arr = np.array(bench_rets, dtype=np.float64)
        b_var = float(np.var(b_arr, ddof=0))
        if b_var > 0.0 and isfinite(b_var):
            c_arr = np.array(cand_rets, dtype=np.float64)
            p_arr = np.array(par_rets, dtype=np.float64)
            b_centered = b_arr - b_arr.mean()
            cand_beta = float(np.mean((c_arr - c_arr.mean()) * b_centered) / b_var)
            par_beta = float(np.mean((p_arr - p_arr.mean()) * b_centered) / b_var)
            beta_mismatch = cand_beta - par_beta

    return ExposureMatchDiagnostics(
        n_common_days=n,
        mean_candidate_exposure=fsum(cand_exps) / n,
        mean_scaled_parent_exposure=fsum(par_exps) / n,
        residual_exposure_mismatch=fsum(diffs) / n,
        mean_abs_exposure_mismatch=fsum(abs(x) for x in diffs) / n,
        candidate_beta=cand_beta,
        scaled_parent_beta=par_beta,
        realized_beta_mismatch=beta_mismatch,
    )


def _config_hash(
    book: _TrackBBook,
    policy: PolicyB,
    scenario: ScenarioB,
    band_enabled: bool,
    extra: tuple = (),
) -> str:
    market = book.market
    return domain_digest(
        "R21_TRACK_B_CONFIG_V1",
        (
            policy_rule_hash(policy),
            policy.value,
            scenario.value,
            band_enabled,
            market.start_ms,
            market.end_ms,
            book.price_tick,
            book.profile,
            book.capital,
            FEE_RATE,
            SLIP_RATE,
            scenario.delay_ms,
            scenario.friction_scale,
            scenario.adverse_only_funding,
            TARGET_VOL_DECIMAL,
            extra,
        ),
    )


def _validate_bl_base(
    base: TrackBRunResult | None, book: _TrackBBook, schedule: Sequence[tuple[int, int]]
) -> tuple[BLFoldModel, ...]:
    if (
        base is None
        or base.policy != PolicyB.BL
        or base.scenario != ScenarioB.S1
        or not base.band_enabled
        or base.symbol != BTC
        or base.status != "OK"
        or base.config_hash != _config_hash(book, PolicyB.BL, ScenarioB.S1, True)
        or base.daily.calendar_dates != tuple(range(book.score_start, book.market.end_ms, DAY))
        or len(base.bl_models) != len(schedule)
    ):
        raise ResearchError("Matching S1 BL run required for frozen models")
    for bm, (fit_ms, end_ms) in zip(base.bl_models, schedule, strict=True):
        if (bm.record.fit_ms, bm.record.end_ms) != (fit_ms, end_ms):
            raise ResearchError("Mismatched frozen BL fold schedule")
        expected_hash = bm.model.model_hash if bm.model is not None else None
        if bm.record.model_hash != expected_hash:
            raise ResearchError("Mismatched frozen BL model hash")
    return base.bl_models


def _valid_scaled_target(value: float | None) -> bool:
    return value is not None and isfinite(value) and 0.0 <= value <= 1.0


def _scaled_parent_targets(
    candidate: TrackBRunResult, parent: TrackBRunResult, score_days: Sequence[int]
) -> tuple[dict[int, tuple[float | None, float | None]], tuple[str, str]]:
    """Compute strictly causal 28-decision exposure-scaled parent targets."""
    if candidate.daily.calendar_dates != tuple(score_days) or parent.daily.calendar_dates != tuple(
        score_days
    ):
        raise ResearchError("Candidate and parent must share the exact Track B scoring calendar")
    cand_map = {d.decision_ms: d.target_weight for d in candidate.decisions}
    par_map = {d.decision_ms: d.target_weight for d in parent.decisions}
    out: dict[int, tuple[float | None, float | None]] = {}
    history: list[tuple[float | None, float | None]] = []

    for idx, day in enumerate(score_days):
        p_t = par_map.get(day)
        c_t = cand_map.get(day)
        if not (_valid_scaled_target(p_t) and _valid_scaled_target(c_t)):
            out[day] = (None, None)
        elif idx < SCALED_PARENT_LOOKBACK:
            scale = 1.0
            out[day] = (scale * p_t, scale)
        else:
            prev = history[idx - SCALED_PARENT_LOOKBACK : idx]
            if len(prev) != SCALED_PARENT_LOOKBACK or not all(
                _valid_scaled_target(c) and _valid_scaled_target(p) for c, p in prev
            ):
                out[day] = (None, None)
            else:
                cand_sum = fsum(c for c, _ in prev)
                par_sum = fsum(p for _, p in prev)
                if par_sum <= 0.0:
                    if p_t == 0.0:
                        out[day] = (0.0, 0.0 if cand_sum <= 0.0 else 1.0)
                    else:
                        out[day] = (None, None)
                else:
                    scale = min(1.0, max(0.0, cand_sum / par_sum))
                    out[day] = (scale * p_t, scale)
        # Append AFTER computing today's target so history is strictly < t.
        history.append((c_t, p_t))

    return out, (candidate.config_hash, parent.config_hash)


@exact
def run_track_b(
    market: TrackBMarket,
    policy: PolicyB | str,
    *,
    scenario: ScenarioB | str = ScenarioB.S1,
    band_enabled: bool = True,
    base: TrackBRunResult | None = None,
    candidate: TrackBRunResult | None = None,
    parent: TrackBRunResult | None = None,
) -> TrackBRunResult:
    """Run one Track B policy, control or diagnostic replay through WP1 accounting."""
    policy = PolicyB(policy)
    scenario = ScenarioB(scenario)
    book = _TrackBBook(market)
    score_start = book.score_start
    end_ms = market.end_ms
    score_days = tuple(range(score_start, end_ms, DAY))
    schedule = tuple(
        (s, e) for s, e in quarterly_refit_schedule() if s < end_ms and e > score_start
    )

    uses_bl = policy in (PolicyB.BL, PolicyB.BT_BL)
    train_bl = policy == PolicyB.BL and scenario == ScenarioB.S1 and base is None
    frozen_bl_models: tuple[BLFoldModel, ...] | None = None
    if uses_bl and not train_bl:
        frozen_bl_models = _validate_bl_base(base, book, schedule)

    scaled_targets: dict[int, tuple[float | None, float | None]] | None = None
    extra_hash: tuple = ()
    if policy == PolicyB.SCALED_PARENT:
        if candidate is None or parent is None:
            raise ResearchError("SCALED_PARENT requires candidate and parent TrackBRunResult")
        scaled_targets, extra_hash = _scaled_parent_targets(candidate, parent, score_days)
    elif base is not None and uses_bl:
        extra_hash = (base.config_hash,)

    # Pre-scoring BL training label collection strictly inside [market.start_ms, score_start).
    labels: list[BLLabel] = []
    if train_bl:
        for pre_day in range(market.start_ms, score_start, DAY):
            inp = book.daily_inputs(pre_day)
            if inp.risk_valid and inp.d_var is not None:
                y_rec = book.forward_variance_y(pre_day)
                if y_rec is not None:
                    y_val, avail_ms = y_rec
                    labels.append(
                        BLLabel(
                            decision_ms=pre_day,
                            start_ms=pre_day + STEP,
                            horizon_ms=pre_day + DAY + STEP,
                            available_ms=avail_ms,
                            d_var=inp.d_var,
                            realized_y=y_val,
                            log_ratio_target=log(y_val / inp.d_var),
                            features=(log(inp.v1), log(inp.v7), log(inp.v28)),
                        )
                    )

    # Set up settlement stream over [score_start, end_ms) for exact cash tracking.
    settlements_window = _slice_events(market.settlements, score_start, end_ms)
    settle_idx = 0

    cash = book.capital
    q = ZERO
    rt_friction = ROUND_TRIP_FRICTION * scenario.friction_scale
    lot_step = book.profile.lot_step
    min_notional = book.profile.minimum_notional
    min_qty = max(book.profile.minimum_quantity, lot_step)
    max_qty = book.profile.maximum_quantity
    min_price = book.profile.minimum_price

    fills: list[Fill] = []
    decisions: list[TrackBDecision] = []
    risk_inputs_list: list[DailyRiskInputs] = []
    bl_models: list[BLFoldModel] = []
    folds: list[FoldFitRecord] = []
    holds: list[TrackBHold] = []
    first_hold_day: int | None = None
    bh_entered = False

    def apply_settlements_up_to(limit_ms: int, *, inclusive: bool) -> str | None:
        nonlocal settle_idx, cash
        while settle_idx < len(settlements_window):
            s = settlements_window[settle_idx]
            if s.time_ms > limit_ms or (not inclusive and s.time_ms == limit_ms):
                break
            m = book.mark_at(s.time_ms)
            if m is None:
                return "Missing or stale settlement mark"
            rate = decimal(s.rate)
            if scenario.adverse_only_funding and q * rate < 0:
                rate = ZERO
            cash += -q * m.price * rate
            settle_idx += 1
        return None

    fold_ptr = 0
    current_bl_model: BLFoldModel | None = None

    for day in score_days:
        # Advance quarterly refit if entering a new quarter.
        while fold_ptr < len(schedule) and day >= schedule[fold_ptr][1]:
            fold_ptr += 1
        if uses_bl and fold_ptr < len(schedule) and len(bl_models) == fold_ptr:
            fit_ms, fold_end_ms = schedule[fold_ptr]
            if train_bl:
                fm = _fit_bl_fold(labels, fit_ms, fold_end_ms)
            else:
                assert frozen_bl_models is not None
                fm = frozen_bl_models[fold_ptr]
            bl_models.append(fm)
            folds.append(fm.record)
            current_bl_model = fm
        elif uses_bl and fold_ptr < len(bl_models):
            current_bl_model = bl_models[fold_ptr]

        # Apply settlements <= midnight (WP1: exact 00:00 funding precedes midnight snapshot).
        settle_err = apply_settlements_up_to(day, inclusive=True)
        if settle_err is not None and first_hold_day is None:
            first_hold_day = day
            holds.append(TrackBHold(day, day + DAY, settle_err, tuple(fills)))
            break

        inp = book.daily_inputs(day)
        risk_inputs_list.append(inp)

        # Forward realized variance for diagnostics (and future BL folds if training).
        y_rec = book.forward_variance_y(day)
        y_val = y_rec[0] if y_rec is not None else None
        if train_bl and inp.risk_valid and inp.d_var is not None and y_rec is not None:
            labels.append(
                BLLabel(
                    decision_ms=day,
                    start_ms=day + STEP,
                    horizon_ms=day + DAY + STEP,
                    available_ms=y_rec[1],
                    d_var=inp.d_var,
                    realized_y=y_rec[0],
                    log_ratio_target=log(y_rec[0] / inp.d_var),
                    features=(log(inp.v1), log(inp.v7), log(inp.v28)),
                )
            )

        mark_dec = book.mark_at(day)
        if mark_dec is None and q != ZERO:
            first_hold_day = day
            holds.append(TrackBHold(day, day + DAY, "Missing or stale closed mark", tuple(fills)))
            break
        m_t = mark_dec.price if mark_dec is not None else None
        nav_t = (cash + q * m_t) if (m_t is not None) else (cash if q == ZERO else None)
        marked_weight = (
            (q * m_t / nav_t) if (m_t is not None and nav_t is not None and nav_t > 0) else None
        )

        # Determine target weight & validity per policy.
        target: float | None = None
        l_var: float | None = None
        scale_factor: float | None = None
        input_err = ""
        model_hash = current_bl_model.bl_model_hash if current_bl_model is not None else None

        if policy == PolicyB.CASH:
            target = 0.0
        elif policy == PolicyB.BH:
            target = 1.0
        elif policy == PolicyB.M:
            if inp.v28 is not None and inp.v28 > 0.0:
                target = vol_target_weight(inp.v28)
            else:
                input_err = "MISSING_RISK_INPUT"
        elif policy == PolicyB.BD:
            if inp.risk_valid and inp.d_var is not None:
                target = vol_target_weight(inp.d_var)
            else:
                input_err = "MISSING_RISK_INPUT"
        elif policy == PolicyB.BL:
            l_var, input_err = _predict_bl_variance(current_bl_model, inp)
            if not input_err and l_var is not None:
                target = vol_target_weight(l_var)
        elif policy == PolicyB.BT:
            if inp.trend_valid and inp.d_var is not None and inp.trend_g is not None:
                target = inp.trend_g * vol_target_weight(inp.d_var)
            else:
                input_err = "MISSING_RISK_INPUT" if not inp.risk_valid else "MISSING_TREND_INPUT"
        elif policy == PolicyB.BT_BL:
            l_var, bl_err = _predict_bl_variance(current_bl_model, inp)
            if bl_err:
                input_err = bl_err
            elif not inp.trend_valid or inp.trend_g is None:
                input_err = "MISSING_TREND_INPUT"
            elif l_var is not None:
                target = inp.trend_g * vol_target_weight(l_var)
        elif policy == PolicyB.SCALED_PARENT:
            assert scaled_targets is not None
            st, sf = scaled_targets[day]
            scale_factor = sf
            if st is None:
                input_err = "MISSING_SCALED_PARENT_INPUT"
            elif band_enabled and st > 0.0 and (inp.v28 is None or inp.v28 <= 0.0):
                input_err = "MISSING_RISK_INPUT"
            else:
                target = st

        qlike_l = qlike_d = None
        if l_var is not None and inp.d_var is not None and y_val is not None:
            qlike_l = log(l_var) + y_val / l_var
            qlike_d = log(inp.d_var) + y_val / inp.d_var

        exec_ms = day + scenario.delay_ms
        is_cap_reduction = marked_weight is not None and marked_weight > D(1)

        if nav_t is None or nav_t <= 0 or m_t is None:
            reason = "INSOLVENT" if (nav_t is not None and nav_t <= 0) else "MISSING_DECISION_MARK"
            decisions.append(
                TrackBDecision(
                    decision_ms=day,
                    scheduled_exec_ms=exec_ms,
                    policy=policy,
                    target_weight=target,
                    marked_weight=marked_weight,
                    nav_decision=nav_t,
                    mark_decision=m_t,
                    drift=None,
                    risk_drift=None,
                    band_triggered=False,
                    band_override=False,
                    no_new_risk=True,
                    reason=reason,
                    v28=inp.v28,
                    d_var=inp.d_var,
                    l_var=l_var,
                    trend_g=inp.trend_g,
                    scale_factor=scale_factor,
                    model_hash=model_hash,
                    qlike_l=qlike_l,
                    qlike_d=qlike_d,
                    realized_y=y_val,
                )
            )
            continue

        # Handle missing/stale/unsupported inputs -> NO NEW RISK (preserve cap reductions only).
        if input_err or target is None:
            if is_cap_reduction:
                # Cap reduction back to 1x NAV is a valid reduction and always preserved.
                eff_target = 1.0
                no_new_risk = True
            else:
                decisions.append(
                    TrackBDecision(
                        decision_ms=day,
                        scheduled_exec_ms=exec_ms,
                        policy=policy,
                        target_weight=None,
                        marked_weight=marked_weight,
                        nav_decision=nav_t,
                        mark_decision=m_t,
                        drift=None,
                        risk_drift=None,
                        band_triggered=False,
                        band_override=False,
                        no_new_risk=True,
                        reason=input_err or "NO_NEW_RISK",
                        v28=inp.v28,
                        d_var=inp.d_var,
                        l_var=l_var,
                        trend_g=inp.trend_g,
                        scale_factor=scale_factor,
                        model_hash=model_hash,
                        qlike_l=qlike_l,
                        qlike_d=qlike_d,
                        realized_y=y_val,
                    )
                )
                continue
        else:
            eff_target = target
            no_new_risk = False

        assert marked_weight is not None
        drift = eff_target - float(marked_weight)
        vol_scale = (
            max(sqrt(inp.v28), TARGET_VOL)
            if (inp.v28 is not None and inp.v28 > 0.0)
            else TARGET_VOL
        )
        risk_drift = abs(drift) * vol_scale
        is_full_exit = eff_target == 0.0 and q != ZERO
        override = is_full_exit or is_cap_reduction

        # Determine whether to trade.
        if policy == PolicyB.CASH and q == ZERO:
            should_trade = False
            band_triggered = False
            hold_reason = "FLAT"
        elif policy == PolicyB.BH and bh_entered and not is_cap_reduction:
            should_trade = False
            band_triggered = False
            hold_reason = "HOLD_BH"
        elif override or not band_enabled or (policy == PolicyB.BH and not bh_entered):
            should_trade = True
            band_triggered = True
            hold_reason = ""
        else:
            band_triggered = risk_drift > BAND_RISK_MULTIPLIER * TARGET_VOL
            should_trade = band_triggered
            hold_reason = "" if should_trade else "HOLD_IN_BAND"

        if not should_trade:
            decisions.append(
                TrackBDecision(
                    decision_ms=day,
                    scheduled_exec_ms=exec_ms,
                    policy=policy,
                    target_weight=target,
                    marked_weight=marked_weight,
                    nav_decision=nav_t,
                    mark_decision=m_t,
                    drift=drift,
                    risk_drift=risk_drift,
                    band_triggered=band_triggered,
                    band_override=override,
                    no_new_risk=no_new_risk,
                    reason=hold_reason,
                    v28=inp.v28,
                    d_var=inp.d_var,
                    l_var=l_var,
                    trend_g=inp.trend_g,
                    scale_factor=scale_factor,
                    model_hash=model_hash,
                    qlike_l=qlike_l,
                    qlike_d=qlike_d,
                    realized_y=y_val,
                )
            )
            continue

        # Target quantity rounding toward zero to lot_step.
        target_dec = D(str(eff_target))
        raw_q_target = _floor_to_step((target_dec * nav_t) / m_t, lot_step)
        if raw_q_target > q:
            if no_new_risk:
                decisions.append(
                    TrackBDecision(
                        decision_ms=day,
                        scheduled_exec_ms=exec_ms,
                        policy=policy,
                        target_weight=target,
                        marked_weight=marked_weight,
                        nav_decision=nav_t,
                        mark_decision=m_t,
                        drift=drift,
                        risk_drift=risk_drift,
                        band_triggered=band_triggered,
                        band_override=override,
                        no_new_risk=True,
                        reason=input_err or "NO_NEW_RISK",
                        v28=inp.v28,
                        d_var=inp.d_var,
                        l_var=l_var,
                        trend_g=inp.trend_g,
                        scale_factor=scale_factor,
                        model_hash=model_hash,
                        qlike_l=qlike_l,
                        qlike_d=qlike_d,
                        realized_y=y_val,
                    )
                )
                continue
            max_affordable = _floor_to_step(nav_t / (m_t * (D(1) + rt_friction)), lot_step)
            if max_affordable <= q:
                decisions.append(
                    TrackBDecision(
                        decision_ms=day,
                        scheduled_exec_ms=exec_ms,
                        policy=policy,
                        target_weight=target,
                        marked_weight=marked_weight,
                        nav_decision=nav_t,
                        mark_decision=m_t,
                        drift=drift,
                        risk_drift=risk_drift,
                        band_triggered=band_triggered,
                        band_override=override,
                        no_new_risk=False,
                        reason="RESERVE_CANCELED_DECISION",
                        v28=inp.v28,
                        d_var=inp.d_var,
                        l_var=l_var,
                        trend_g=inp.trend_g,
                        scale_factor=scale_factor,
                        model_hash=model_hash,
                        qlike_l=qlike_l,
                        qlike_d=qlike_d,
                        realized_y=y_val,
                    )
                )
                continue
            q_target = min(raw_q_target, max_affordable)
        else:
            q_target = raw_q_target

        delta_q = q_target - q
        if (
            delta_q == ZERO
            or abs(delta_q) < min_qty
            or (q_target != ZERO and abs(delta_q) * m_t < min_notional)
        ):
            decisions.append(
                TrackBDecision(
                    decision_ms=day,
                    scheduled_exec_ms=exec_ms,
                    policy=policy,
                    target_weight=target,
                    marked_weight=marked_weight,
                    nav_decision=nav_t,
                    mark_decision=m_t,
                    drift=drift,
                    risk_drift=risk_drift,
                    band_triggered=band_triggered,
                    band_override=override,
                    no_new_risk=no_new_risk,
                    reason="DUST",
                    v28=inp.v28,
                    d_var=inp.d_var,
                    l_var=l_var,
                    trend_g=inp.trend_g,
                    scale_factor=scale_factor,
                    model_hash=model_hash,
                    qlike_l=qlike_l,
                    qlike_d=qlike_d,
                    realized_y=y_val,
                )
            )
            continue

        # Advance any off-grid settlements between decision midnight and scheduled open.
        settle_err = apply_settlements_up_to(exec_ms, inclusive=True)
        if settle_err is not None:
            first_hold_day = day
            holds.append(TrackBHold(day, exec_ms + STEP, settle_err, tuple(fills)))
            break

        # Validate execution at scheduled 5m open.
        bar = book.bars_by_open.get(exec_ms)
        exec_err = ""
        if exec_ms >= end_ms - 2 * STEP:
            exec_err = "CUTOFF"
        elif bar is None or not _finite_dec(bar.open) or bar.open <= 0:
            exec_err = "MISSED_OPEN"
        elif (
            bar.valid_open is not True
            or book.mark_at(exec_ms) is None
            or bar.open % book.price_tick != 0
            or bar.open < min_price
        ):
            exec_err = "INVALID_OPEN"
        elif delta_q > 0:
            # Increases require margin safety, size bounds, min_notional and cost reserve at open.
            nav_open = cash + q * bar.open
            if bar.margin_safe is not True:
                exec_err = "MARGIN_CANCELED"
            elif q_target > max_qty:
                exec_err = "MAX_QTY_CANCELED"
            elif abs(delta_q) * bar.open < min_notional:
                exec_err = "DUST_OPEN"
            elif nav_open <= 0 or q_target * bar.open * (D(1) + rt_friction) > nav_open:
                exec_err = "RESERVE_CANCELED"
        else:
            # Reductions are preserved regardless of margin_safe/reserve; only partial dust checked.
            if q_target != ZERO and abs(delta_q) * bar.open < min_notional:
                exec_err = "DUST_OPEN"

        if exec_err:
            decisions.append(
                TrackBDecision(
                    decision_ms=day,
                    scheduled_exec_ms=exec_ms,
                    policy=policy,
                    target_weight=target,
                    marked_weight=marked_weight,
                    nav_decision=nav_t,
                    mark_decision=m_t,
                    drift=drift,
                    risk_drift=risk_drift,
                    band_triggered=band_triggered,
                    band_override=override,
                    no_new_risk=no_new_risk,
                    reason=exec_err,
                    v28=inp.v28,
                    d_var=inp.d_var,
                    l_var=l_var,
                    trend_g=inp.trend_g,
                    scale_factor=scale_factor,
                    model_hash=model_hash,
                    qlike_l=qlike_l,
                    qlike_d=qlike_d,
                    realized_y=y_val,
                )
            )
            continue

        assert bar is not None
        phase = "OPEN" if delta_q > 0 else "EXIT"
        fill = _make_fill(exec_ms, phase, delta_q, bar.open, scenario, policy, day)
        fills.append(fill)
        cash -= fill.delta * fill.price + fill.fee
        q += fill.delta
        if policy == PolicyB.BH and q > ZERO:
            bh_entered = True
        fill_reason = (
            "CAP_REDUCED"
            if is_cap_reduction
            else "EXITED"
            if is_full_exit
            else "FILLED_OPEN"
            if delta_q > 0
            else "FILLED_REDUCE"
        )
        decisions.append(
            TrackBDecision(
                decision_ms=day,
                scheduled_exec_ms=exec_ms,
                policy=policy,
                target_weight=target,
                marked_weight=marked_weight,
                nav_decision=nav_t,
                mark_decision=m_t,
                drift=drift,
                risk_drift=risk_drift,
                band_triggered=band_triggered,
                band_override=override,
                no_new_risk=no_new_risk,
                reason=fill_reason,
                delta_qty=delta_q,
                fill=fill,
                v28=inp.v28,
                d_var=inp.d_var,
                l_var=l_var,
                trend_g=inp.trend_g,
                scale_factor=scale_factor,
                model_hash=model_hash,
                qlike_l=qlike_l,
                qlike_d=qlike_d,
                realized_y=y_val,
            )
        )

    # Terminal flattening at end_ms - 10m with scenario costs, then hold cash through end_ms.
    terminal_ms = end_ms - 2 * STEP
    if not holds:
        settle_err = apply_settlements_up_to(terminal_ms, inclusive=True)
        if settle_err is not None:
            first_hold_day = terminal_ms // DAY * DAY
            holds.append(TrackBHold(first_hold_day, end_ms, settle_err, tuple(fills)))
        elif q != ZERO:
            tbar = book.bars_by_open.get(terminal_ms)
            if (
                tbar is None
                or tbar.valid_open is not True
                or not _finite_dec(tbar.open)
                or tbar.open <= 0
                or tbar.open % book.price_tick != 0
                or book.mark_at(terminal_ms) is None
            ):
                first_hold_day = terminal_ms // DAY * DAY
                holds.append(
                    TrackBHold(first_hold_day, end_ms, "MISSING_TERMINAL_OPEN", tuple(fills))
                )
            else:
                tfill = _make_fill(
                    terminal_ms,
                    "EXIT",
                    -q,
                    tbar.open,
                    scenario,
                    policy,
                    score_days[-1],
                    tag="TERMINAL",
                )
                fills.append(tfill)
                cash -= tfill.delta * tfill.price + tfill.fee
                q = ZERO
        if not holds:
            settle_err = apply_settlements_up_to(end_ms, inclusive=False)
            if settle_err is not None:
                first_hold_day = score_days[-1]
                holds.append(TrackBHold(first_hold_day, end_ms, settle_err, tuple(fills)))

    # Post exclusively through WP1 reduce_events and verify exact NAV conservation.
    postings: tuple[Posting, ...] = ()
    invalid_reason = ""
    if not holds:
        try:
            postings = book.reduce(score_start, end_ms, book.capital, fills, scenario)
        except ResearchError as exc:
            invalid_reason = str(exc)
            holds.append(TrackBHold(score_start, end_ms, invalid_reason, tuple(fills)))
        else:
            if postings[-1].quantity != ZERO or postings[-1].nav != cash:
                raise ResearchError("WP1 Track B accounting conservation divergence")
    else:
        invalid_reason = holds[0].reason
        # Publish only the safe flat midnight prefix strictly before the hold, if any.
        safe_end = score_start
        running_q = ZERO
        fill_iter_idx = 0
        for candidate_end in range(score_start + DAY, first_hold_day + 1, DAY):
            while fill_iter_idx < len(fills) and fills[fill_iter_idx].time_ms < candidate_end:
                running_q += fills[fill_iter_idx].delta
                fill_iter_idx += 1
            if running_q == ZERO:
                last_fill_t = fills[fill_iter_idx - 1].time_ms if fill_iter_idx > 0 else -1
                if last_fill_t <= candidate_end - 2 * STEP:
                    safe_end = candidate_end
        if safe_end > score_start:
            prefix_fills = [f for f in fills if f.time_ms < safe_end]
            try:
                postings = book.reduce(score_start, safe_end, book.capital, prefix_fills, scenario)
            except ResearchError:
                postings = ()

    daily = daily_nav_series(
        postings,
        initial_cash=book.capital,
        start_ms=score_start,
        end_ms=end_ms,
        invalid_reason=invalid_reason,
    )
    if holds:
        # Preserve open_risk_on_day=True for every unresolved day where risk was held.
        held_days: set[int] = set()
        sim_q = ZERO
        f_ptr = 0
        for day in score_days:
            day_end = day + DAY
            day_active = sim_q != ZERO
            while f_ptr < len(fills) and fills[f_ptr].time_ms < day_end:
                sim_q += fills[f_ptr].delta
                day_active |= sim_q != ZERO or fills[f_ptr].delta != ZERO
                f_ptr += 1
            if day_active:
                held_days.add(day)
        daily = replace(
            daily,
            open_risk_on_day=tuple(
                active or (day in held_days)
                for day, active in zip(daily.calendar_dates, daily.open_risk_on_day, strict=True)
            ),
        )

    signed_exp, abs_exp = _time_weighted_exposures(postings, score_start, end_ms, daily.valid_date)
    attribution = _build_attribution(daily, signed_exp, abs_exp, book.capital)
    qlike = _build_qlike_diagnostics(decisions, daily) if uses_bl else None

    selectable = policy in SELECTABLE_POLICIES and band_enabled and scenario == ScenarioB.S1
    control_only = policy in CONTROL_POLICIES
    diagnostic_only = policy == PolicyB.BT_BL or (not band_enabled) or scenario != ScenarioB.S1
    r_hash = policy_rule_hash(policy)
    c_hash = _config_hash(book, policy, scenario, band_enabled, extra=extra_hash)

    result = TrackBRunResult(
        symbol=BTC,
        policy=policy,
        scenario=scenario,
        band_enabled=band_enabled,
        selectable=selectable,
        control_only=control_only,
        diagnostic_only=diagnostic_only,
        rule_hash=r_hash,
        config_hash=c_hash,
        daily=daily,
        daily_signed_exposure=signed_exp,
        daily_abs_exposure=abs_exp,
        postings=postings,
        fills=tuple(fills),
        decisions=tuple(decisions),
        risk_inputs=tuple(risk_inputs_list),
        labels=tuple(labels),
        folds=tuple(folds),
        bl_models=tuple(bl_models),
        holds=tuple(holds),
        attribution=attribution,
        qlike=qlike,
        exposure_match=None,
        candidate_policy=(
            candidate.policy if policy == PolicyB.SCALED_PARENT and candidate is not None else None
        ),
        candidate_config_hash=(
            candidate.config_hash
            if policy == PolicyB.SCALED_PARENT and candidate is not None
            else None
        ),
        parent_policy=(
            parent.policy if policy == PolicyB.SCALED_PARENT and parent is not None else None
        ),
        parent_config_hash=(
            parent.config_hash if policy == PolicyB.SCALED_PARENT and parent is not None else None
        ),
        base_config_hash=(base.config_hash if uses_bl and base is not None else None),
    )
    if policy == PolicyB.SCALED_PARENT and candidate is not None:
        match = exposure_match_diagnostics(candidate, result, market=market)
        result = replace(result, exposure_match=match)
    return result


def run_scaled_parent(
    market: TrackBMarket,
    candidate: TrackBRunResult,
    parent: TrackBRunResult,
    *,
    scenario: ScenarioB | str = ScenarioB.S1,
    band_enabled: bool = True,
) -> TrackBRunResult:
    """Convenience wrapper for causal 28-decision exposure-scaled parent replay."""
    return run_track_b(
        market,
        PolicyB.SCALED_PARENT,
        scenario=scenario,
        band_enabled=band_enabled,
        candidate=candidate,
        parent=parent,
    )
