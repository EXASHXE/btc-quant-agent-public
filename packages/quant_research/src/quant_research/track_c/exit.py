"""Locked Track C target, risk, and post-fill trailing contracts."""

from dataclasses import dataclass
from decimal import Decimal

from quant_research._common import HOUR, D, ResearchError, exact
from quant_research.interfaces import ExitPlan, Target, TrailingRule
from quant_research.track_b.exit import after_cost_net_r, compute_multiday_exit_metrics
from quant_research.track_b.primitives import atr14_series, round_grid, validate_funding_series

from .factors import RollingVolumeProfileFactor
from .primitives import sweep_geometry


@exact
def compute_track_c_exit_geometry(
    market, sign, bar, atr, tick, stop_atr_mult, hold_hours, mode, vp
):
    issue, _ = validate_funding_series(market.funding, market.decision_ms)
    if issue:
        raise ResearchError(issue)
    stop, low, high = sweep_geometry(bar, sign, atr, tick, stop_atr_mult)
    metrics = compute_multiday_exit_metrics(
        ref_entry=bar.close,
        hard_stop=stop,
        tr4=atr,
        sign=sign,
        funding=market.funding[-90:],
        max_hold_hours=hold_hours,
        tick=tick,
    )
    tp1, tp2 = metrics.tp1_price, metrics.tp2_price
    if mode == "VP_STRUCTURAL_HYBRID":
        if vp["status"] != "OK":
            raise ResearchError(vp["status"])
        poc, far = vp["poc"], vp["vah"] if sign > 0 else vp["val"]
        poc_r = sign * (poc - bar.close) / metrics.r_nom
        if D("1.10") <= poc_r <= D("2.25"):
            tp1 = round_grid(poc, tick, up=sign < 0)
        far_r = sign * (far - bar.close) / metrics.r_nom
        actual_r = sign * (tp1 - bar.close) / metrics.r_nom
        if max(actual_r + D("0.75"), D("2.25")) <= far_r <= D("4.00"):
            tp2 = round_grid(far, tick, up=sign < 0)
    band_far = high if sign > 0 else low
    if (
        min(tp1, tp2, metrics.stop_est, metrics.risk_per_base) <= 0
        or sign * (tp1 - band_far) <= 0
        or sign * (tp2 - tp1) <= 0
    ):
        raise ResearchError("INVALID_ROUNDED_TARGET_GEOMETRY")
    net_r = after_cost_net_r(sign, metrics.entry_est, tp1, metrics.risk_per_base, metrics.f_stress)
    if net_r < D("0.80"):
        raise ResearchError("TP1_NET_R_BELOW_MINIMUM")
    return stop, low, high, metrics.risk_per_base, tp1, tp2


@dataclass(frozen=True, slots=True)
class TrackCMicrostructureExit:
    profile: RollingVolumeProfileFactor
    trigger_frame: str = "1h"
    max_hold_hours: int = 72
    stop_atr_mult: D = Decimal("0.25")
    trail_atr_mult: D = Decimal("2.00")
    target_mode: str = "VP_STRUCTURAL_HYBRID"
    module_id = "TRACK_C_MICROSTRUCTURE_EXIT_V1"

    def geometry(self, market, sign, bar, atr, vp):
        return compute_track_c_exit_geometry(
            market,
            sign,
            bar,
            atr,
            self.profile.tick,
            self.stop_atr_mult,
            self.max_hold_hours,
            self.target_mode,
            vp,
        )

    @exact
    def evaluate(self, market, entry):
        issue, _ = validate_funding_series(market.funding, market.decision_ms)
        if issue:
            raise ResearchError(issue)
        bars = market.bars[self.trigger_frame]
        vp = (
            self.profile.evaluate(market, entry.regime)
            if self.target_mode == "VP_STRUCTURAL_HYBRID"
            else None
        )
        stop, low, high, risk, tp1, tp2 = self.geometry(
            market, entry.sign, bars[-1], atr14_series(bars)[-1], vp
        )
        if (low, high) != (entry.entry_low, entry.entry_high):
            raise ResearchError("ENTRY_EXIT_GEOMETRY_DIVERGENCE")
        trailing = TrailingRule(
            activate_after_target="TP1",
            breakeven_on_activate=True,
            trail_frame="4h" if self.trigger_frame == "1h" else "1h",
            atr_period=14,
            atr_multiplier=self.trail_atr_mult,
            include_confirmed_pivot=False,
            pivot_buffer_atr=D("0.25"),
            tick=self.profile.tick,
        )
        return ExitPlan(
            stop,
            (Target("TP1", tp1, D("0.50")), Target("TP2", tp2, D("0.30"))),
            risk,
            self.max_hold_hours * HOUR,
            trailing,
        )
