"""Raw sweep veto, directional admission, net-R, and entry intent."""

from dataclasses import dataclass
from decimal import Decimal

from quant_research._common import FRAMES, D, ResearchError, digest, encode, exact
from quant_research.interfaces import ComposedStrategy, Decision, EntrySignal, TradeIntent
from quant_research.track_b.primitives import (
    axis,
    linear_percentile,
    validate_funding_series,
    validate_kline_series,
)

from .exit import TrackCMicrostructureExit
from .factors import (
    CvdAbsorptionFactor,
    LiquidityPoolMapFactor,
    RollingVolumeProfileFactor,
    sweep_flow_telemetry,
)
from .primitives import TRACK_C_WARMUP_BARS, select_sweep
from .regime import family_for

FLOW_DIAGNOSTIC = "SWEEP_RECOVERY_FLOW_PROXY "


@exact
def raw_sfp(pool_map, bars, tick, min_wick_ratio):
    if pool_map["status"] != "OK":
        return None, pool_map["status"]
    atr = pool_map["atr_trig"]
    pools = pool_map["sell_side_pools"] + pool_map["buy_side_pools"]
    sweeps = [
        (sign, selected)
        for sign in (1, -1)
        if (
            selected := select_sweep(
                pools, bars, sign, atr, tick, min_wick_ratio, close_position=False
            )
        )
    ]
    if len(sweeps) == 2:
        return None, "AMBIGUOUS_OUTSIDE_DOUBLE_SWEEP"
    if not sweeps:
        return None, "NO_RAW_SFP"
    sign, pool = sweeps[0]
    _, high, low, close = axis(bars[-1], sign)
    if close - low < D("0.55") * (high - low):
        return None, "SFP_CLOSE_POSITION_REJECTED"
    return (sign, pool), None


@dataclass(frozen=True, slots=True)
class SfpMicrostructureEntry:
    exit_module: TrackCMicrostructureExit
    regime_policy: str = "DUAL_CONTEXT"
    min_wick_ratio: D = Decimal("0.35")
    cvd_enabled: bool = True
    funding_veto_enabled: bool = False
    module_id = "TRACK_C_SFP_ENTRY_V1"

    @property
    def trigger_frame(self):
        return self.exit_module.trigger_frame

    def accepts_decision_time(self, decision_ms):
        return decision_ms % FRAMES[self.trigger_frame] == 0

    @exact
    def evaluate_with_diagnostics(self, market, regime, factors, *, candidate=None):
        if not self.accepts_decision_time(market.decision_ms):
            return None, "OFF_TRIGGER_CLOCK"
        if candidate is None:
            candidate, issue = raw_sfp(
                factors[LiquidityPoolMapFactor.module_id],
                market.bars.get(self.trigger_frame, ()),
                self.exit_module.profile.tick,
                self.min_wick_ratio,
            )
            if issue:
                return None, issue
        sign, pool = candidate
        if ":" in regime:
            return None, regime
        for frame in ("1d", "4h", "1h"):
            if issue := validate_kline_series(market, frame, TRACK_C_WARMUP_BARS[frame]):
                return None, ":".join(issue)
        funding_issue, _ = validate_funding_series(market.funding, market.decision_ms)
        if funding_issue:
            return None, funding_issue

        family = family_for(regime, sign, self.regime_policy)
        if family is None:
            return None, "REGIME_FAMILY_REJECTED"
        direction = "LONG" if sign > 0 else "SHORT"
        bar = market.bars[self.trigger_frame][-1]
        atr = factors[LiquidityPoolMapFactor.module_id]["atr_trig"]
        vp = factors[RollingVolumeProfileFactor.module_id]
        if vp["status"] != "OK":
            return None, vp["status"]
        edge = vp["val"] if sign > 0 else vp["vah"]
        if axis(bar, sign)[2] > sign * edge + D("0.25") * atr:
            return None, "VP_EDGE_REJECTED"

        if self.cvd_enabled:
            flow = factors[CvdAbsorptionFactor.module_id]
            if flow["status"] != "OK":
                return None, flow["reason"]
            if not flow["sides"][direction]["absorption_ok"]:
                return None, "SWEEP_RECOVERY_FLOW_REJECTED"
        if self.funding_veto_enabled:
            funding = factors["FUNDING_CROWDING_VETO_V1"]
            if not funding["passed"]:
                return None, funding["reason"]

        try:
            _, low, high, _, _, _ = self.exit_module.geometry(market, sign, bar, atr, vp)
        except ResearchError as exc:
            return None, str(exc)
        identity = digest(
            [
                market.symbol,
                "TRACK_C_SFP_V1",
                direction,
                bar.close_ms,
                family,
                pool.frame,
                pool.level_price,
            ]
        )
        return EntrySignal(
            identity,
            market.symbol,
            market.decision_ms,
            direction,
            family,
            regime,
            low,
            high,
            market.decision_ms + FRAMES[self.trigger_frame],
        ), None

    def evaluate(self, market, regime, factors):
        return self.evaluate_with_diagnostics(market, regime, factors)[0]


class TrackCStrategy(ComposedStrategy):
    """Apply raw sweep qualification before directional factors and preserve the sweep extreme."""

    __slots__ = ()

    def reset(self, symbol):
        if self.exit.profile.cache is not None:
            self.exit.profile.cache.reset()

    @exact
    def evaluate(self, market):
        if not self.accepts_decision_time(market.decision_ms):
            return ()

        def rejected(issue):
            return (Decision(market.symbol, market.decision_ms, "FILTER_REJECTED", (issue,)),)

        for frame, width in FRAMES.items():
            count = self.spec.warmup_bars[frame]
            if not count:
                continue
            rows = market.bars.get(frame, ())
            if len(rows) < count:
                return rejected(f"FEATURE_WARMUP:{frame}")
            expected_end = market.decision_ms // width * width
            # MarketSlice already proves strictly increasing, aligned, closed bars.
            if (
                rows[-1].close_ms != expected_end
                or rows[-count].open_ms != expected_end - count * width
            ):
                return rejected(f"DATA_GAP:{frame}")
        funding_issue, _ = validate_funding_series(market.funding, market.decision_ms)
        if funding_issue:
            return rejected(funding_issue)

        bars = market.bars[self.entry.trigger_frame]
        bar = bars[-1]
        span = bar.high - bar.low
        largest_wick = max(min(bar.open, bar.close) - bar.low, bar.high - max(bar.open, bar.close))
        typical = linear_percentile(sorted(row.volume for row in bars[-21:-1]), D("0.50"))
        if (
            span <= 0
            or largest_wick < self.entry.min_wick_ratio * span
            or typical <= 0
            or bar.volume < D("1.20") * typical
        ):
            return rejected("NO_RAW_SFP")

        pool_factor = self.factors[0]
        pool_map = pool_factor.evaluate(market, "")
        candidate, issue = raw_sfp(
            pool_map,
            bars,
            self.exit.profile.tick,
            self.entry.min_wick_ratio,
        )
        if issue:
            return rejected(issue)
        regime = self.regime.evaluate(market)
        if ":" in regime:
            return rejected(regime)
        sign, pool = candidate
        if family_for(regime, sign, self.entry.regime_policy) is None:
            return rejected("REGIME_FAMILY_REJECTED")
        factors = {pool_factor.module_id: pool_map}
        for factor in self.factors[1:]:
            factors[factor.module_id] = factor.evaluate(market, "UP" if sign > 0 else "DOWN")
        entry, issue = self.entry.evaluate_with_diagnostics(
            market, regime, factors, candidate=candidate
        )
        if issue:
            return rejected(issue)
        invalidation = bars[-1].low if sign > 0 else bars[-1].high
        intent = TradeIntent(entry, self.exit.evaluate(market, entry), invalidation)
        reasons = ()
        if self.entry.cvd_enabled:
            flow = sweep_flow_telemetry(
                factors[CvdAbsorptionFactor.module_id], sign, pool.latest_pivot_ms
            )
            reasons = (FLOW_DIAGNOSTIC + encode(flow),)
        return (
            Decision(
                market.symbol,
                market.decision_ms,
                "EXECUTABLE",
                reasons,
                episode_id=entry.signal_id,
                intent=intent,
            ),
        )
