"""Track B stateless 1H trigger and path-integrity EntryModule (P3-F01 fixed)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal

from quant_research._common import FRAMES, HOUR, D, ResearchError, decimal, digest, exact
from quant_research.interfaces import EntrySignal
from quant_research.records import Kline, MarketSlice

from .exit import after_cost_net_r, compute_multiday_exit_metrics
from .primitives import (
    TRACK_B_WARMUP_BARS,
    axis,
    validate_funding_series,
    validate_kline_series,
)


@exact
def _triggers_1h(bar: Kline, hurdle: Decimal, sign: int) -> bool:
    """Confirm directional 1H breakout bar close and body/wick quality."""
    opened, hi, lo, close = axis(bar, sign)
    if hi <= lo:
        return False
    return (
        close >= hurdle
        and close > opened
        and (close - opened) / (hi - lo) >= D("0.40")
        and (hi - close) / (hi - lo) <= D("0.35")
    )


@dataclass(frozen=True, slots=True)
class SlowSwing1hTrigger:
    """Stateless 1H EntryModule with first-trigger deduplication and P3-F01 path checks."""

    max_hold_hours: int = 96
    tick: Decimal = D("0.01")
    module_id: str = "SLOW_SWING_1H_TRIGGER_V1"

    def __post_init__(self):
        if type(self.max_hold_hours) is not int or self.max_hold_hours <= 0 or self.max_hold_hours % 8:
            raise ResearchError("max_hold_hours must be a positive multiple of 8")
        object.__setattr__(self, "tick", decimal(self.tick))

    @staticmethod
    def accepts_decision_time(decision_ms):
        return decision_ms % HOUR == 0

    @exact
    def evaluate_with_diagnostics(
        self,
        market: MarketSlice,
        regime: str,
        factors: Mapping[str, Mapping],
    ) -> tuple[EntrySignal | None, str]:
        """Evaluate entry trigger and return ``(EntrySignal | None, reason_code)``."""
        if not self.accepts_decision_time(market.decision_ms):
            return None, "NOT_1H_BOUNDARY"

        for frame in ("1d", "4h", "1h", "5m"):
            issue = validate_kline_series(market, frame, TRACK_B_WARMUP_BARS[frame])
            if issue is not None:
                return None, f"{issue[0]}:{issue[1]}"

        funding_issue, _ = validate_funding_series(
            market.funding, market.decision_ms, TRACK_B_WARMUP_BARS["funding"]
        )
        if funding_issue is not None:
            return None, funding_issue

        structure = factors.get("SLOW_SWING_4H_STRUCTURE_V1")
        if not structure or structure.get("status") != "SETUP_FOUND":
            status = structure.get("status") if structure else "MISSING_4H_STRUCTURE"
            return None, str(status)

        for factor_id in ("FUNDING_CROWDING_VETO_V1", "VOL_REGIME_4H_GATE_V1"):
            factor = factors.get(factor_id)
            if factor is not None and not factor.get("passed"):
                return None, str(factor.get("reason") or factor.get("status") or factor_id)

        sign = structure["sign"]
        direction = structure["direction"]
        family = structure["family"]
        k4h_open_ms = structure["k4h_open_ms"]
        k4h_close_ms = structure["k4h_close_ms"]
        tr4 = structure["atr14_4h"]
        hard_stop = structure["hard_stop"]
        entry_low = structure["entry_low"]
        entry_high = structure["entry_high"]

        hurdle = sign * structure["confirmation_line"] + structure["confirmation_buffer"]
        h1 = market.bars["1h"]
        t1h = h1[-1]
        if t1h.close_ms != market.decision_ms or not (
            k4h_close_ms < t1h.close_ms <= k4h_close_ms + FRAMES["4h"]
        ):
            return None, "TRIGGER_WINDOW_MISMATCH"

        for earlier in h1[:-1]:
            if (
                k4h_close_ms < earlier.close_ms < t1h.close_ms
                and _triggers_1h(earlier, hurdle, sign)
                and entry_low <= earlier.close <= entry_high
            ):
                return None, "ALREADY_TRIGGERED"

        if not _triggers_1h(t1h, hurdle, sign):
            return None, "TRIGGER_NOT_CONFIRMED"
        if not entry_low <= t1h.close <= entry_high:
            return None, "OUTSIDE_ENTRY_ZONE"

        stop_width = sign * (t1h.close - hard_stop)
        if not D("0.75") * tr4 <= stop_width <= D("3.00") * tr4:
            return None, "STOP_WIDTH_OUT_OF_BOUNDS"

        metrics = compute_multiday_exit_metrics(
            ref_entry=t1h.close,
            hard_stop=hard_stop,
            tr4=tr4,
            sign=sign,
            funding=market.funding[-TRACK_B_WARMUP_BARS["funding"] :],
            max_hold_hours=self.max_hold_hours,
            tick=self.tick,
        )
        if metrics.stop_est <= 0 or metrics.risk_per_base <= 0 or metrics.r_nom <= 0:
            return None, "INVALID_STOP_GEOMETRY"

        # P3-F01 coordinate-consistent 5m path-integrity check:
        # axis(bar, sign) already transforms highs/lows into directional coordinates (D-space).
        invalidation_dir = max(sign * structure["structural_invalidation"], sign * hard_stop)
        tp1_dir = sign * metrics.tp1_price
        for bar_5m in market.bars["5m"]:
            if k4h_close_ms <= bar_5m.open_ms and bar_5m.close_ms <= market.decision_ms:
                _, fav_dir, adv_dir, _ = axis(bar_5m, sign)
                if adv_dir <= invalidation_dir:
                    return None, "STRUCTURAL_INVALIDATION"
                if fav_dir >= tp1_dir:
                    return None, "MISSED_NO_CHASE"

        obstacle_price = structure["obstacle_price"]
        if obstacle_price is not None:
            obstacle_exit_zone = obstacle_price - sign * self.tick
            obstacle_net_r = after_cost_net_r(
                sign,
                metrics.entry_est,
                obstacle_exit_zone,
                metrics.risk_per_base,
                metrics.f_stress,
            )
            if obstacle_net_r < D("1.00"):
                return None, "DAILY_OBSTACLE_ROOM_INSUFFICIENT"

        tp1_net_r = after_cost_net_r(
            sign,
            metrics.entry_est,
            metrics.tp1_price,
            metrics.risk_per_base,
            metrics.f_stress,
        )
        if tp1_net_r < D("0.80"):
            return None, "TP1_AFTER_COST_R_INSUFFICIENT"

        signal = EntrySignal(
            signal_id=digest([market.symbol, "SLOW_SWING_V1", direction, k4h_open_ms, family]),
            symbol=market.symbol,
            decision_ms=market.decision_ms,
            direction=direction,
            family=family,
            regime=regime,
            entry_low=entry_low,
            entry_high=entry_high,
            expires_ms=market.decision_ms + HOUR,
        )
        return signal, "EXECUTABLE"

    def evaluate(
        self,
        market: MarketSlice,
        regime: str,
        factors: Mapping[str, Mapping],
    ) -> EntrySignal | None:
        """Return confirmed EntrySignal or None."""
        signal, _ = self.evaluate_with_diagnostics(market, regime, factors)
        return signal
