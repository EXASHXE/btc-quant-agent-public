"""Track B multi-day exits using the shared trailing contract."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from quant_research._common import HOUR, D, ResearchError, decimal, exact
from quant_research.interfaces import EntrySignal, ExitPlan, Target, TrailingRule
from quant_research.records import Funding, MarketSlice

from .factors import compute_4h_stop_and_atr
from .primitives import (
    TRACK_B_WARMUP_BARS,
    funding_24h_mean,
    round_grid,
    validate_funding_series,
    validate_kline_series,
)


@dataclass(frozen=True, slots=True)
class MultiDayExitMetrics:
    """Pre-entry multi-settlement funding stress, unit risk, and target geometry."""

    n_fund: int
    r_stress: Decimal
    f_stress: Decimal
    entry_est: Decimal
    stop_est: Decimal
    risk_per_base: Decimal
    r_nom: Decimal
    tp1_price: Decimal
    tp2_price: Decimal


@exact
def compute_multiday_exit_metrics(
    *,
    ref_entry: Decimal,
    hard_stop: Decimal,
    tr4: Decimal,
    sign: int,
    funding: Sequence[Funding],
    max_hold_hours: int,
    tick: Decimal,
    tp1_r: Decimal = D("1.50"),
    tp2_r: Decimal = D("3.00"),
) -> MultiDayExitMetrics:
    """Compute multi-settlement funding stress, unit risk, and TP1/TP2 prices."""
    n_fund = max_hold_hours // 8
    r_0 = funding[-1].rate
    r_bar_24h = funding_24h_mean(funding)
    r_stress = max(sign * r_0, sign * r_bar_24h, D("0.00010"))
    f_stress = ref_entry * r_stress * n_fund
    entry_est = ref_entry * (D(1) + sign * D("0.0002"))
    stop_est = hard_stop - sign * (hard_stop * D("0.0002") + D("0.15") * tr4)
    risk_per_base = (
        sign * (entry_est - stop_est)
        + (entry_est + stop_est) * D("0.0005")
        + f_stress
    )
    r_nom = sign * (ref_entry - hard_stop)
    tp1_price = round_grid(ref_entry + sign * tp1_r * r_nom, tick, up=(sign < 0))
    tp2_price = round_grid(ref_entry + sign * tp2_r * r_nom, tick, up=(sign < 0))
    return MultiDayExitMetrics(
        n_fund=n_fund,
        r_stress=r_stress,
        f_stress=f_stress,
        entry_est=entry_est,
        stop_est=stop_est,
        risk_per_base=risk_per_base,
        r_nom=r_nom,
        tp1_price=tp1_price,
        tp2_price=tp2_price,
    )


@exact
def after_cost_net_r(
    sign: int,
    entry_est: Decimal,
    exit_zone: Decimal,
    risk_per_base: Decimal,
    f_stress: Decimal,
) -> Decimal:
    """Conservative after-cost R-multiple to an exit price level."""
    exit_fill = exit_zone * (D(1) - sign * D("0.0002"))
    net = sign * (exit_fill - entry_est) - (entry_est + exit_fill) * D("0.0005") - f_stress
    return net / risk_per_base


@dataclass(frozen=True, slots=True)
class SlowSwingMultiDayExit:
    """Track B ExitModule emitting partial TPs, multi-settlement risk, and pure causal TrailingRule."""

    max_hold_hours: int = 96
    stop_atr_mult: Decimal = D("0.50")
    trail_atr_mult: Decimal = D("2.00")
    include_confirmed_pivot: bool = False
    pivot_buffer_atr: Decimal = D("0.25")
    tp1_r: Decimal = D("1.50")
    tp1_frac: Decimal = D("0.50")
    tp2_r: Decimal = D("3.00")
    tp2_frac: Decimal = D("0.30")
    tick: Decimal = D("0.01")
    module_id: str = "SLOW_SWING_MULTIDAY_EXIT_V1"

    def __post_init__(self):
        if type(self.max_hold_hours) is not int or self.max_hold_hours <= 0 or self.max_hold_hours % 8:
            raise ResearchError("max_hold_hours must be a positive multiple of 8")
        for attr in (
            "stop_atr_mult",
            "trail_atr_mult",
            "pivot_buffer_atr",
            "tp1_r",
            "tp1_frac",
            "tp2_r",
            "tp2_frac",
            "tick",
        ):
            object.__setattr__(self, attr, decimal(getattr(self, attr)))

    def trailing_rule(self) -> TrailingRule:
        """Return pure causal TrailingRule parameters (P3-F02: never caches entry extrema)."""
        return TrailingRule(
            activate_after_target="TP1",
            breakeven_on_activate=True,
            trail_frame="4h",
            atr_period=14,
            atr_multiplier=self.trail_atr_mult,
            include_confirmed_pivot=self.include_confirmed_pivot,
            pivot_buffer_atr=self.pivot_buffer_atr,
            tick=self.tick,
        )

    @exact
    def evaluate(self, market: MarketSlice, entry: EntrySignal) -> ExitPlan:
        """Build causal multi-day ExitPlan for a confirmed Track B EntrySignal."""
        for frame in ("4h", "1h"):
            issue = validate_kline_series(market, frame, TRACK_B_WARMUP_BARS[frame])
            if issue is not None:
                raise ResearchError(f"{issue[0]}: {issue[1]}")
        funding_issue, _ = validate_funding_series(
            market.funding, market.decision_ms, TRACK_B_WARMUP_BARS["funding"]
        )
        if funding_issue is not None:
            raise ResearchError(funding_issue)

        hard_stop, tr4 = compute_4h_stop_and_atr(
            market,
            entry.sign,
            stop_atr_mult=self.stop_atr_mult,
            tick=self.tick,
        )
        ref_entry = market.bars["1h"][-1].close
        metrics = compute_multiday_exit_metrics(
            ref_entry=ref_entry,
            hard_stop=hard_stop,
            tr4=tr4,
            sign=entry.sign,
            funding=market.funding[-TRACK_B_WARMUP_BARS["funding"] :],
            max_hold_hours=self.max_hold_hours,
            tick=self.tick,
            tp1_r=self.tp1_r,
            tp2_r=self.tp2_r,
        )
        if (
            metrics.stop_est <= 0
            or metrics.risk_per_base <= 0
            or metrics.r_nom <= 0
            or entry.sign * (metrics.tp2_price - metrics.tp1_price) <= 0
        ):
            raise ResearchError("INVALID_STOP_GEOMETRY")

        targets = (
            Target("TP1", metrics.tp1_price, self.tp1_frac),
            Target("TP2", metrics.tp2_price, self.tp2_frac),
        )
        return ExitPlan(
            hard_stop,
            targets,
            metrics.risk_per_base,
            self.max_hold_hours * HOUR,
            trailing=self.trailing_rule(),
        )
