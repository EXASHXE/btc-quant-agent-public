"""Track B 1D directional regime classification module."""

from __future__ import annotations

from dataclasses import dataclass

from quant_research._common import D, exact
from quant_research.records import MarketSlice

from .primitives import (
    TRACK_B_WARMUP_BARS,
    atr14_series,
    ema,
    pivots,
    validate_kline_series,
)


@dataclass(frozen=True, slots=True)
class SlowSwing1dRegime:
    """Stateless 1D RegimeModule for Slow Multi-Day Swing (Track B)."""

    module_id: str = "SLOW_SWING_1D_REGIME_V1"

    @exact
    def evaluate(self, market: MarketSlice) -> str:
        """Classify 1D market regime into UP, DOWN, RANGE, TRANSITION, or warmup/gap error."""
        issue = validate_kline_series(market, "1d", TRACK_B_WARMUP_BARS["1d"])
        if issue is not None:
            return issue[0]

        day = market.bars["1d"]
        closes = [bar.close for bar in day]
        fast = ema(closes, 10)
        slow = ema(closes, 20)
        tr_1d = atr14_series(day)[-1]
        disp_5d = closes[-1] - closes[-6]
        slope_3d = slow[-1] - slow[-4]

        upper = pivots(day, highs=True, lag=2)
        lower = pivots(day, highs=False, lag=2)
        higher_1d = (
            len(upper) >= 2
            and len(lower) >= 2
            and upper[-1].price > upper[-2].price
            and lower[-1].price > lower[-2].price
        )
        lower_1d = (
            len(upper) >= 2
            and len(lower) >= 2
            and upper[-1].price < upper[-2].price
            and lower[-1].price < lower[-2].price
        )

        direction = 0
        for sign in (1, -1):
            opposing = lower_1d if sign > 0 else higher_1d
            if (
                not opposing
                and sign * (fast[-1] - slow[-1]) > D("0.10") * tr_1d
                and sign * slope_3d > 0
                and sign * disp_5d > D("0.50") * tr_1d
                and sign * (closes[-1] - slow[-1]) > 0
            ):
                direction = sign

        if direction > 0:
            return "UP"
        if direction < 0:
            return "DOWN"
        if abs(disp_5d) <= max(D("0.50") * tr_1d, D("0.00000001")):
            return "RANGE"
        return "TRANSITION"
