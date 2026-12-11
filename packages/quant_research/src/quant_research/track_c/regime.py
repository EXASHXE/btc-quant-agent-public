"""One-day and four-hour market regime classification for Track C."""

from quant_research._common import D, exact
from quant_research.track_b.primitives import atr14_series, ema, pivots, validate_kline_series
from quant_research.track_b.regime import SlowSwing1dRegime

from .primitives import TRACK_C_WARMUP_BARS


@exact
def directional_4h(sign, spread, slope, displacement, close_gap, atr, upper, lower):
    """The five locked Track B criteria applied to the 4h inputs."""
    opposing = sign * (upper[-1].price - upper[-2].price) < 0 and (
        sign * (lower[-1].price - lower[-2].price) < 0
    )
    return (
        not opposing
        and sign * spread > D("0.10") * atr
        and sign * slope > 0
        and sign * displacement > D("0.50") * atr
        and sign * close_gap > 0
    )


@exact
def classify_4h(bars):
    atr = atr14_series(bars)[-1]
    if atr <= 0:
        return "INVALID_ATR:4h"
    upper, lower = (pivots(bars, highs=highs) for highs in (True, False))
    if min(len(upper), len(lower)) < 2:
        return "PIVOT_INSUFFICIENT:4h"
    closes = tuple(bar.close for bar in bars)
    fast, slow = ema(closes, 10), ema(closes, 20)
    displacement = closes[-1] - closes[-7]
    for sign, direction in ((1, "UP"), (-1, "DOWN")):
        if directional_4h(
            sign,
            fast[-1] - slow[-1],
            slow[-1] - slow[-4],
            displacement,
            closes[-1] - slow[-1],
            atr,
            upper,
            lower,
        ):
            return direction
    return "RANGE" if abs(displacement) <= max(D("0.50") * atr, D("0.00000001")) else "TRANSITION"


class Microstructure1d4hRegime:
    module_id = "MICROSTRUCTURE_1D_4H_REGIME_V1"

    def evaluate(self, market):
        for frame in ("1d", "4h"):
            if issue := validate_kline_series(market, frame, TRACK_C_WARMUP_BARS[frame]):
                return ":".join(issue)
        d1 = SlowSwing1dRegime().evaluate(market)
        h4 = classify_4h(market.bars["4h"][-90:])
        return h4 if ":" in h4 else f"1D_{d1}|4H_{h4}"


def family_for(regime, sign, policy):
    if "|" not in regime:
        return None
    d1, h4 = (state[3:] for state in regime.split("|"))
    if policy != "RANGE_EDGE_ONLY" and d1 == ("UP" if sign > 0 else "DOWN"):
        return "TREND_PULLBACK_SFP"
    if (
        policy != "TREND_ALIGNED_ONLY"
        and d1 in {"RANGE", "TRANSITION"}
        and h4 in {"RANGE", "TRANSITION"}
    ):
        return "RANGE_EDGE_SFP"
    return None
