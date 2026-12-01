"""Preregistered B2 long-horizon ablations on causal development data."""

from dataclasses import dataclass, replace
from functools import lru_cache
from itertools import pairwise

from quant_core import risk_v1, strategy_v1
from quant_core.model import DEFAULT_POLICY, DecisionError

from .._common import FRAMES, FUNDING_GRACE, FUNDING_WIDTH, HOUR, D, funding_slot
from ..baseline_b2 import BaselineB2, to_core_market
from ..causal import atr_series, ema, pivots
from ..interfaces import StrategySpec, TrailingRule
from ..metrics import percentile
from ..records import MarketSlice

WARMUP = {"1d": 45, "4h": 48, "1h": 168, "15m": 32, "5m": 32, "funding": 90, "oi": 0}
CORE_BARS = 32
ALIGN_ID = "B2_REGIME_1D_4H_ALIGNED_V1"
FUNDING_ID = "FUNDING_CROWDING_VETO_V1"
VOL_ID = "VOL_REGIME_1H_GATE_V1"
COST_REASONS = {"FIRST_OBSTACLE_ROOM_INSUFFICIENT", "TP1_AFTER_COST_R_INSUFFICIENT"}


@dataclass(frozen=True, slots=True)
class Calibration:
    hours: int = 6
    trailing: str | None = None
    daily_alignment: bool = False
    funding_veto: bool = False
    vol_gate: bool = False
    ema_periods: tuple[int, int] = (10, 20)
    funding_floor: str = "0.00030"
    vol_band: tuple[str, str] = ("0.85", "2.20")


PRIMARY = {
    "TA-01": Calibration(hours=24),
    "TA-02": Calibration(hours=48),
    "TA-03": Calibration(hours=24, trailing="2.00"),
    "TA-04": Calibration(daily_alignment=True),
    "TA-05": Calibration(funding_veto=True),
    "TA-06": Calibration(vol_gate=True),
}


def neighbors(calibration):
    alternatives = []
    hours = {6: (5, 7), 24: (20, 28), 48: (36, 60)}[calibration.hours]
    alternatives.extend(replace(calibration, hours=value) for value in hours)
    if calibration.trailing:
        alternatives.extend(replace(calibration, trailing=value) for value in ("1.70", "2.30"))
    elif calibration.funding_veto:
        alternatives.extend(
            replace(calibration, funding_floor=value) for value in ("0.00025", "0.00035")
        )
    elif calibration.vol_gate:
        alternatives.extend(
            replace(calibration, vol_band=value) for value in (("1.00", "1.85"), ("0.70", "2.55"))
        )
    elif calibration.daily_alignment:
        alternatives.extend(
            replace(calibration, ema_periods=value) for value in ((8, 17), (12, 24))
        )
    # The preregistration names a second axis only for candidates with an active module.
    return tuple(alternatives)


@lru_cache(maxsize=1024)
def _vol_ratio(bars):
    atr = atr_series(bars)
    median = percentile(sorted(atr[-120:]), D("0.50"))
    return atr[-1] / median if median else None


@lru_cache(maxsize=128)
def _daily_view(bars, fast, slow):
    closes = tuple(row.close for row in bars)
    high = pivots(bars, highs=True)
    low = pivots(bars, highs=False)
    higher = (
        len(high) >= 2 and len(low) >= 2 and high[-1][0] > high[-2][0] and low[-1][0] > low[-2][0]
    )
    lower = (
        len(high) >= 2 and len(low) >= 2 and high[-1][0] < high[-2][0] and low[-1][0] < low[-2][0]
    )
    slow_value = ema(closes, slow)[-1]
    return closes[-1] - slow_value, ema(closes, fast)[-1] - slow_value, higher, lower


@lru_cache(maxsize=1024)
def _crowding(rows, direction, threshold):
    signed_24h = direction * sum(row.rate for row in rows[-3:]) / 3
    extreme = percentile(sorted(direction * row.rate for row in rows), D("0.90"))
    return signed_24h > D(threshold) and signed_24h >= extreme


class CoreProjection:
    """Share one closed-price Core projection among the independent Track A states."""

    def __init__(self):
        self.snapshot = self.market = None
        self._candidates = self._regime = None

    def __call__(self, snapshot, instrument):
        if self.snapshot is not snapshot:
            trimmed = MarketSlice(
                snapshot.symbol,
                snapshot.decision_ms,
                {frame: rows[-CORE_BARS:] for frame, rows in snapshot.bars.items()},
                snapshot.funding[-CORE_BARS:],
            )
            self.market = to_core_market(trimmed, instrument)
            self.snapshot = snapshot
            self._candidates = self._regime = None
        return self.market

    def setup_candidates(self, market, tick):
        if self._candidates is None:
            self._candidates = strategy_v1.setup_candidates(market, tick, DEFAULT_POLICY)
        return self._candidates

    def regime(self, market):
        if self._regime is None:
            self._regime = strategy_v1.regime(market.bars["4h"])
        return self._regime


class TrackACalibratedB2(BaselineB2):
    def __init__(self, calibration, *, projection=None):
        super().__init__()
        self.calibration = calibration
        self.projection = projection if projection is not None else CoreProjection()
        self._checked_funding = None
        anchor = self.spec
        factors = list(anchor.factors)
        if calibration.funding_veto:
            factors.append(FUNDING_ID)
        if calibration.vol_gate:
            factors.append(VOL_ID)
        exit_id = f"B2_EXIT_{calibration.hours}H_" + (
            "BE_1H_TRAIL_V1" if calibration.trailing else "STATIC_V1"
        )
        self.spec = StrategySpec(
            "TRACK_A_CALIBRATED_B2_V1",
            "1",
            ALIGN_ID if calibration.daily_alignment else anchor.regime,
            tuple(factors),
            "quant_core.strategy_v1.trigger+quant_research.track_a_plan",
            exit_id,
            {**anchor.parameters, "calibration": calibration, "warmup_bars": WARMUP},
            warmup_bars=WARMUP,
        )

    def _project(self, snapshot):
        return self.projection(snapshot, self.instrument)

    def _setup_candidates(self, market):
        return self.projection.setup_candidates(market, self.instrument.tick)

    def _regime(self, market):
        return self.projection.regime(market)

    def _history_gap(self, snapshot):
        for frame, width in FRAMES.items():
            rows = snapshot.bars.get(frame, ())
            count = WARMUP[frame]
            if len(rows) < count:
                return "FEATURE_WARMUP", frame
            end = snapshot.decision_ms // width * width
            # Aligned rows are strictly increasing, so the two endpoints and
            # the count prove interior continuity.
            if rows[-1].close_ms != end or rows[-count].close_ms != end - (count - 1) * width:
                return "DATA_GAP", frame
        rows = snapshot.funding
        if len(rows) < WARMUP["funding"]:
            return "FILTER_REJECTED", "FUNDING_WARMUP_INSUFFICIENT"
        if (
            funding_slot(rows[-1].event_ms)
            < (snapshot.decision_ms - FUNDING_GRACE) // FUNDING_WIDTH
        ):
            return "FILTER_REJECTED", "FUNDING_SERIES_GAP"
        history = rows[-WARMUP["funding"] :]
        if self._checked_funding is None or self._checked_funding[0] != history:
            slots = [funding_slot(row.event_ms) for row in history]
            self._checked_funding = history, all(a + 1 == b for a, b in pairwise(slots))
        if not self._checked_funding[1]:
            return "FILTER_REJECTED", "FUNDING_SERIES_GAP"
        return None

    def _setup_filter(self, snapshot, selected):
        if not self.calibration.daily_alignment:
            return None
        distance, spread, higher, lower = _daily_view(
            snapshot.bars["1d"][-WARMUP["1d"] :], *self.calibration.ema_periods
        )
        sign = selected["sign"]
        opposing = lower if sign > 0 else higher
        if sign * distance <= 0 or sign * spread <= 0 or opposing:
            return "DAILY_REGIME_MISALIGNED"
        return None

    def _risk(self, market, snapshot, episode):
        config = self.calibration
        sign = episode.core["sign"]
        if config.funding_veto and _crowding(snapshot.funding[-90:], sign, config.funding_floor):
            return None, ("EXTREME_CROWDING_FUNDING_VETO",)
        if config.vol_gate:
            ratio = _vol_ratio(snapshot.bars["1h"][-WARMUP["1h"] :])
            low, high = map(D, config.vol_band)
            if ratio is None or ratio < low:
                return None, ("VOL_REGIME_COMPRESSED",)
            if ratio > high:
                return None, ("VOL_REGIME_CLIMACTIC_SPIKE",)
        policy = DEFAULT_POLICY
        if config.hours <= 12 and config.hours != policy.holding_hours:
            policy = replace(policy, holding_hours=config.hours)
        pinned = {**episode.core, "hard_stop_unrounded": episode.hard_stop}
        try:
            plan, reasons = risk_v1.market_plan(market, pinned, policy, episode.first_targets)
        except DecisionError as exc:
            return None, (exc.code,)
        if episode.first_targets is None:
            episode.first_targets = [
                {name: row[name] for name in ("label", "price", "status", "reason")}
                for row in plan["targets"]
            ]
        if config.hours > 12:
            reasons = self._horizon_costs(plan, sign, reasons)
        return plan, tuple(reasons)

    def _horizon_costs(self, plan, sign, reasons):
        funding = plan["funding"]
        prior = funding["stress_cost_usdt_per_base"]
        modeled = (
            funding["basis_usdt_per_base"]
            * funding["adverse_rate_used"]
            * (self.calibration.hours // 8)
        )
        unit = plan["unit_stop_loss_usdt"] + modeled - prior
        plan["unit_stop_loss_usdt"] = unit
        plan["funding"] = {
            **funding,
            "modeled_crossings": self.calibration.hours // 8,
            "stress_cost_usdt_per_base": modeled,
            "holding_horizon_hours": self.calibration.hours,
        }
        reasons = [reason for reason in reasons if reason not in COST_REASONS]
        first = plan["obstacles"]["first"]
        if first:
            zone = D(first["price"]) - sign * plan["tick"]
            slip = DEFAULT_POLICY.slippage_bps / 10_000
            exit_price = risk_v1.round_grid(
                zone - sign * (plan["spread_usdt"] / 2 + zone * slip),
                plan["tick"],
                up=sign < 0,
            )
            obstacle_r = (
                risk_v1.path_net(
                    sign, plan["entry_fill"], exit_price, DEFAULT_POLICY.fee_rate, modeled
                )
                / unit
            )
            if obstacle_r < D("0.85"):
                reasons.append("FIRST_OBSTACLE_ROOM_INSUFFICIENT")
        tp1_net = plan["targets"][0]["net_usdt_per_base"]
        if tp1_net is None or (tp1_net + prior - modeled) / unit < D("0.80"):
            reasons.append("TP1_AFTER_COST_R_INSUFFICIENT")
        return reasons

    def _exit_plan(self, plan):
        base = super()._exit_plan(plan)
        trailing = None
        targets = base.targets
        if self.calibration.trailing:
            targets = tuple(row for row in targets if row.label != "TP3")
            trailing = TrailingRule(
                "TP1", True, "1h", 14, D(self.calibration.trailing), tick=self.instrument.tick
            )
        return replace(
            base, max_hold_ms=self.calibration.hours * HOUR, targets=targets, trailing=trailing
        )
