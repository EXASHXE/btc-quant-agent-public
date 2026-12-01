"""Read-only historical/synthetic Market Structure Radar context."""

from quant_research._common import FRAMES, D, ResearchError, exact, jsonable
from quant_research.records import MarketSlice

from .entry import raw_sfp
from .factors import (
    CvdAbsorptionFactor,
    LiquidityPoolMapFactor,
    RollingVolumeProfileFactor,
    nearest,
    sweep_flow_telemetry,
)
from .primitives import PROVENANCE, _visible_at, liquidity_pools
from .regime import Microstructure1d4hRegime

RADAR_TICK = D("0.01")


@exact
def build_market_structure_radar_context(market, *, tick=RADAR_TICK, vp_cache=None):
    regime = Microstructure1d4hRegime().evaluate(market)
    vp = RollingVolumeProfileFactor(tick=tick, cache=vp_cache).evaluate(market, regime)
    pool_view = {
        "status": "UNAVAILABLE",
        "reason": "FEATURE_WARMUP:1h",
        "nearest_buy_side": [],
        "nearest_sell_side": [],
    }
    orderflow = {
        "status": "UNAVAILABLE",
        "reason": "FEATURE_WARMUP:1h",
        "cvd_24h_ratio": None,
        "latest_1h_delta_ratio": None,
        "latest_1h_sfp_side": None,
        "latest_1h_absorption_ratio": None,
        "latest_1h_cvd_divergence_D": None,
    }
    hours = market.bars.get("1h", ())
    expected_hour = market.decision_ms // FRAMES["1h"] * FRAMES["1h"]
    if hours and hours[-1].close_ms == expected_hour:
        hour = hours[-1]
        hourly = MarketSlice(
            market.symbol,
            hour.close_ms,
            {frame: _visible_at(rows, hour.close_ms) for frame, rows in market.bars.items()},
        )
        pools = LiquidityPoolMapFactor().evaluate(hourly, regime)
        if pools["status"] == "OK":
            try:
                active = liquidity_pools(hourly, "1h", hour.close_ms)
            except ResearchError as exc:
                pool_view["reason"] = str(exc)
            else:
                pool_view = {"status": "OK", "as_of_ms": hour.close_ms}
                for side, key in (
                    ("BUY_SIDE", "nearest_buy_side"),
                    ("SELL_SIDE", "nearest_sell_side"),
                ):
                    pool_view[key] = [
                        {
                            "frame": pool.frame,
                            "pool_kind": pool.pool_kind,
                            "level_price": pool.level_price,
                            "touch_count": pool.touch_count,
                            "distance_bps": abs(pool.level_price - hour.close)
                            * 10_000
                            / hour.close,
                            "distance_atr": abs(pool.level_price - hour.close) / pools["atr_trig"],
                        }
                        for pool in nearest(active, side, hour.close)[:2]
                    ]
        else:
            pool_view["reason"] = pools["status"]
        flow = CvdAbsorptionFactor().evaluate(hourly, regime)
        if flow["status"] == "OK":
            candidate, reason = raw_sfp(pools, hours, tick, D("0.35"))
            direction = None if candidate is None else ("LONG" if candidate[0] > 0 else "SHORT")
            telemetry = (
                {}
                if candidate is None
                else sweep_flow_telemetry(
                    flow,
                    candidate[0],
                    candidate[1].latest_pivot_ms,
                )
            )
            orderflow = {
                "status": "OK",
                "as_of_ms": hour.close_ms,
                "cvd_24h_ratio": flow["cvd_24h_ratio"],
                "latest_1h_delta_ratio": flow["trigger_bar_delta_ratio"],
                "latest_1h_sfp_side": direction,
                "latest_1h_sfp_status": reason or "SFP_CONFIRMED",
                "latest_1h_absorption_ratio": telemetry.get("absorption_ratio_D"),
                "latest_1h_cvd_divergence_D": telemetry.get("cvd_divergence_D"),
            }
        else:
            orderflow["reason"] = flow["reason"]

    return jsonable(
        {
            "schema": "MICROSTRUCTURE_RADAR_CONTEXT_V1",
            "evidence_class": "LOCAL_ARCHIVE_OR_SYNTHETIC_DIAGNOSTIC",
            "decision_ms": market.decision_ms,
            "provenance": PROVENANCE,
            "regime_1d_4h": regime,
            "volume_profile_7d": vp,
            "liquidity_pools": pool_view,
            "orderflow": orderflow,
        }
    )
