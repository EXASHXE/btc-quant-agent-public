"""Read-only Track C factor modules."""

from dataclasses import dataclass
from decimal import Decimal

from quant_research._common import FRAMES, ZERO, D, ResearchError, exact
from quant_research.track_b.primitives import atr14_series, axis, validate_kline_series

from .primitives import (
    TRACK_C_WARMUP_BARS,
    RollingVpCache,
    RollingVpResult,
    _contiguous,
    bar_delta,
    compute_rolling_vp_stateless,
    liquidity_pools,
    validate_taker_volume_series,
    vp_bin_width,
)


@dataclass(slots=True)
class RollingVolumeProfileFactor:
    window_bars: int = 2016
    tick: D = Decimal("0.01")
    cache: RollingVpCache | None = None
    module_id = "ROLLING_VP_POC_V1"

    @exact
    def profile(self, market):
        if issue := validate_kline_series(market, "4h", 90):
            return RollingVpResult(":".join(issue))
        bars = market.bars.get("5m", ())[-self.window_bars :]
        if len(bars) < self.window_bars:
            return RollingVpResult("FEATURE_WARMUP:5m")
        if bars[-1].close_ms != market.decision_ms // FRAMES["5m"] * FRAMES["5m"]:
            return RollingVpResult("DATA_GAP:5m")
        atr = atr14_series(market.bars["4h"][-90:])[-1]
        if atr <= 0:
            return RollingVpResult("INVALID_ATR:4h")
        delta = vp_bin_width(atr, self.tick)
        compute = compute_rolling_vp_stateless if self.cache is None else self.cache.compute
        return compute(bars, delta, self.tick)

    def evaluate(self, market, regime):
        result = self.profile(market)
        return {
            "status": result.status,
            "window_bars_5m": self.window_bars,
            "bin_width": result.bin_width,
            "poc": result.poc,
            "val": result.val,
            "vah": result.vah,
            "vwap": result.vwap,
            "total_volume": result.total_volume,
            "bin_count": result.bin_count,
            "vp_position": result.vp_position,
        }


def nearest(pools, side, close):
    sign = 1 if side == "BUY_SIDE" else -1
    return sorted(
        (pool for pool in pools if pool.side == side and sign * (pool.level_price - close) >= 0),
        key=lambda pool: (
            abs(pool.level_price - close),
            pool.frame != "4h",
            -pool.touch_count,
            pool.first_pivot_ms,
        ),
    )


@dataclass(frozen=True, slots=True)
class LiquidityPoolMapFactor:
    trigger_frame: str = "1h"
    module_id = "LIQUIDITY_POOL_MAP_V1"

    @exact
    def evaluate(self, market, regime):
        frames = (("4h", 90), ("1h", 168))
        if self.trigger_frame == "15m":
            frames += (("15m", 96),)
        for frame, count in frames:
            if issue := validate_kline_series(market, frame, count):
                return {"status": ":".join(issue)}
        trigger = market.bars[self.trigger_frame][-1]
        if trigger.close_ms != market.decision_ms:
            return {"status": "OFF_TRIGGER_CLOCK"}
        atr = atr14_series(market.bars[self.trigger_frame])[-1]
        if atr <= 0:
            return {"status": f"INVALID_ATR:{self.trigger_frame}"}
        try:
            pools = liquidity_pools(market, self.trigger_frame, trigger.open_ms)
        except ResearchError as exc:
            return {"status": str(exc)}
        buys, sells = (nearest(pools, side, trigger.close) for side in ("BUY_SIDE", "SELL_SIDE"))
        return {
            "status": "OK",
            "trigger_frame": self.trigger_frame,
            "atr_trig": atr,
            "sell_side_pools": tuple(pool for pool in pools if pool.side == "SELL_SIDE"),
            "buy_side_pools": tuple(pool for pool in pools if pool.side == "BUY_SIDE"),
            "nearest_sell_pool": sells[0] if sells else None,
            "nearest_buy_pool": buys[0] if buys else None,
        }


def _ratio(amount, volume):
    return amount / volume if volume else ZERO


@exact
def sweep_flow_telemetry(flow, sign, pivot_ms):
    by_close = dict(flow["cvd_by_close"])
    direction = "LONG" if sign > 0 else "SHORT"
    return {
        **flow["sides"][direction],
        "cvd_24h_ratio": flow["cvd_24h_ratio"],
        "cvd_divergence_D": (
            sign * (next(reversed(by_close.values())) - by_close[pivot_ms])
            if pivot_ms in by_close
            else None
        ),
    }


@dataclass(frozen=True, slots=True)
class CvdAbsorptionFactor:
    trigger_frame: str = "1h"
    module_id = "CVD_ABSORPTION_V1"

    @exact
    def evaluate(self, market, regime):
        def unavailable(reason):
            return {"status": "DATA_UNAVAILABLE", "passed": False, "reason": reason}

        for frame in dict.fromkeys(("1h", self.trigger_frame)):
            count = 96 if frame == "15m" else TRACK_C_WARMUP_BARS[frame]
            if issue := validate_kline_series(market, frame, count):
                return unavailable(":".join(issue))
        h1 = market.bars["1h"][-168:]
        bars = market.bars[self.trigger_frame]
        trigger = bars[-1]
        count = FRAMES[self.trigger_frame] // FRAMES["5m"]
        sub = market.bars.get("5m", ())[-count:]
        if (
            trigger.close_ms != market.decision_ms
            or len(sub) != count
            or not _contiguous(sub, market.symbol, trigger.open_ms, "5m")
        ):
            return unavailable("DATA_GAP:5m")
        if issue := validate_taker_volume_series(
            h1 + sub + (bars[-96:] if self.trigger_frame == "15m" else ())
        ):
            return unavailable(issue)

        cvd = []
        total = ZERO
        for bar in h1:
            total += bar_delta(bar)
            cvd.append(total)
        sides = {}
        raw_ratio = _ratio(bar_delta(trigger), trigger.volume)
        for sign, direction in ((1, "LONG"), (-1, "SHORT")):
            start = min(range(count), key=lambda idx: axis(sub[idx], sign)[2])
            recovery = sub[start:]
            recovered = _ratio(
                sum(bar_delta(bar) for bar in recovery), sum(bar.volume for bar in recovery)
            )
            directional_delta, directional_recovery = sign * raw_ratio, sign * recovered
            sides[direction] = {
                "bar_delta_ratio_D": directional_delta,
                "absorption_ratio_D": directional_recovery,
                "absorption_ok": directional_delta >= D("-0.05")
                and directional_recovery >= D("0.08"),
            }
        return {
            "status": "OK",
            "sides": sides,
            "trigger_bar_delta_ratio": raw_ratio,
            "cvd_24h_ratio": _ratio(cvd[-1] - cvd[-25], sum(bar.volume for bar in h1[-24:])),
            "cvd_by_close": tuple(zip((bar.close_ms for bar in h1), cvd, strict=True)),
        }
