"""Offline cross-branch byte parity against the locked Track C factor oracle."""

from __future__ import annotations

from dataclasses import replace
from decimal import (
    Decimal,
)

import pytest
from quant_research._common import FRAMES, HOUR, D, encode
from quant_research.records import Funding, Kline, MarketSlice
from quant_research.track_c.factors import RollingVolumeProfileFactor
from quant_research.track_c.primitives import (
    PRICE_SCALE,
    VOLUME_SCALE,
    compute_rolling_vp_stateless,
)
from quant_research.track_c.primitives import (
    vp_bin_width as rc2_vp_bin_width,
)
from quant_research.track_c.radar import build_market_structure_radar_context
from quant_research.track_c.regime import Microstructure1d4hRegime
from test_s6_factor_parity import (
    NOW,
    SOURCE_SHA,
    SYMBOL,
    TICK,
    SourceFreeBar,
    build_rich_fixture,
    make_bar,
)

from quant_core.market_context import (
    OhlcvBar,
    VpResult,
    build_market_context,
    compute_rolling_vp,
    vp_bin_width,
)
from quant_core.market_context.contracts import canonical_json


def to_rc2_kline(bar: SourceFreeBar) -> Kline:
    return Kline(
        bar.symbol,
        bar.frame,
        bar.open_ms,
        bar.close_ms,
        bar.available_ms,
        bar.open,
        bar.high,
        bar.low,
        bar.close,
        bar.volume,
        quote_volume=bar.quote_volume,
        trade_count=bar.trade_count,
        taker_buy_volume=bar.taker_buy_volume,
        taker_buy_quote_volume=bar.taker_buy_quote_volume,
    )


def to_rc2_market(
    bars_map: dict[str, tuple[SourceFreeBar, ...]],
    decision_ms: int = NOW,
    symbol: str = SYMBOL,
) -> MarketSlice:
    rc2_bars = {
        frame: tuple(to_rc2_kline(b) for b in rows if b.available_ms <= decision_ms)
        for frame, rows in bars_map.items()
    }
    funding = tuple(
        Funding(symbol, ms, ms, D(0), interval_hours=8)
        for ms in range(decision_ms - 89 * 8 * HOUR, decision_ms + 1, 8 * HOUR)
    )
    return MarketSlice(symbol, decision_ms, rc2_bars, funding)


def _assert_track_c_parity(bars_map: dict[str, tuple[SourceFreeBar, ...]], end_ms: int) -> None:
    ctx = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=end_ms,
        end_ms=end_ms,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=bars_map,
        issues={},
        tick=TICK,
    )
    market = to_rc2_market(bars_map, decision_ms=end_ms)
    rc2_radar = build_market_structure_radar_context(market, tick=TICK)
    rc2_regime = Microstructure1d4hRegime().evaluate(market)
    rc2_vp7 = RollingVolumeProfileFactor(window_bars=2016, tick=TICK).evaluate(market, rc2_regime)
    rc2_vp14 = RollingVolumeProfileFactor(window_bars=4032, tick=TICK).evaluate(market, rc2_regime)

    # 1. Regime byte-exact parity
    assert ctx["features"]["regime"]["status"] == "OK"
    assert canonical_json(ctx["features"]["regime"]["values"]["regime_1d_4h"]) == encode(rc2_regime)

    # 2. VP7 & VP14 byte-exact parity (excluding status which lives on block)
    for name, rc2_vp in (("vp7", rc2_vp7), ("vp14", rc2_vp14)):
        block = ctx["features"][name]
        assert block["status"] == "OK"
        rc2_proj = {k: v for k, v in rc2_vp.items() if k != "status"}
        assert canonical_json(block["values"]) == encode(rc2_proj)

    # 3. Pools byte-exact parity (nearest_buy_side & nearest_sell_side)
    assert ctx["features"]["pools"]["status"] == "OK"
    rc2_pools_proj = {
        "nearest_buy_side": rc2_radar["liquidity_pools"]["nearest_buy_side"],
        "nearest_sell_side": rc2_radar["liquidity_pools"]["nearest_sell_side"],
    }
    assert canonical_json(ctx["features"]["pools"]["values"]) == encode(rc2_pools_proj)

    # 4. Orderflow byte-exact parity (excluding status and as_of_ms)
    assert ctx["features"]["flow"]["status"] == "OK"
    rc2_flow_proj = {
        k: v
        for k, v in rc2_radar["orderflow"].items()
        if k not in ("status", "as_of_ms")
    }
    assert canonical_json(ctx["features"]["flow"]["values"]) == encode(rc2_flow_proj)


@pytest.mark.parametrize(
    ("trend", "sweep", "offset_ms"),
    [
        (False, True, 0),
        (True, True, 0),
        (False, False, 0),
        (True, True, HOUR),  # non-4h-aligned hour
        (False, True, 15 * 60_000),  # mid-hour E != H
    ],
)
def test_f01_canonical_byte_parity_against_rc2_track_c(trend, sweep, offset_ms):
    bars_map = build_rich_fixture(trend=trend, sweep=sweep, end_ms=NOW + offset_ms)
    assert isinstance(bars_map["5m"][0], OhlcvBar)
    _assert_track_c_parity(bars_map, NOW + offset_ms)


def test_f01_double_sweep_and_close_position_rejected_parity():
    bars_map = build_rich_fixture(trend=True, sweep=False)
    # Construct double-sweep trigger candle
    h1 = list(bars_map["1h"])
    h1[-12] = replace(h1[-12], high=Decimal(122))
    h1[-6] = replace(h1[-6], high=Decimal(122))
    h1[-1] = make_bar("1h", NOW, 90, 126, 108, opened=106, volume=200, taker=110)
    bars_map = {**bars_map, "1h": tuple(h1)}
    _assert_track_c_parity(bars_map, NOW)


def test_f01_missing_pool_eligibility_suppresses_sweep_using_rc2_reason():
    bars_map = build_rich_fixture(trend=False, sweep=True)
    # Drop 4h bars so pools fails FEATURE_WARMUP:4h while flow still succeeds
    no_4h = {k: v for k, v in bars_map.items() if k != "4h"}
    ctx = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=no_4h,
        issues={},
        tick=TICK,
    )
    market = to_rc2_market(no_4h, decision_ms=NOW)
    rc2_radar = build_market_structure_radar_context(market, tick=TICK)
    assert ctx["features"]["pools"]["status"] == "FEATURE_WARMUP"
    assert ctx["features"]["pools"]["reason"] == "FEATURE_WARMUP:4h"
    assert ctx["features"]["flow"]["status"] == "OK"
    assert ctx["features"]["flow"]["values"]["latest_1h_sfp_status"] == "FEATURE_WARMUP:4h"
    assert ctx["features"]["flow"]["values"]["latest_1h_sfp_side"] is None
    rc2_flow_proj = {
        k: v for k, v in rc2_radar["orderflow"].items() if k not in ("status", "as_of_ms")
    }
    assert canonical_json(ctx["features"]["flow"]["values"]) == encode(rc2_flow_proj)


def test_f01_vp_fixed_point_ties_zero_volume_poc_ambiguous_and_wire_suppression():
    assert PRICE_SCALE == 10**40
    assert VOLUME_SCALE == 10**48
    step = Decimal(5)

    # 1. Symmetric zero-span bin-edge split -> POC_AMBIGUOUS raw parity
    edge_bar = make_bar("5m", NOW, 100, 100, 100, volume=10, taker=5)
    raw = compute_rolling_vp((edge_bar,), step, TICK)
    oracle = compute_rolling_vp_stateless((to_rc2_kline(edge_bar),), step, TICK)
    assert isinstance(raw, VpResult)
    assert raw.status == oracle.status == "POC_AMBIGUOUS"
    assert encode(raw) == encode(oracle)
    assert raw.poc is None and raw.val is None and raw.vah is None
    assert raw.vwap == Decimal(100) and raw.total_volume == Decimal(10) and raw.bin_count == 2

    # 2. Greedy 70% VA simultaneous equal neighbors tie
    tie_bars = (
        make_bar("5m", NOW - 2 * FRAMES["5m"], 97, 97, 97, volume=30, taker=15),
        make_bar("5m", NOW - FRAMES["5m"], 102, 102, 102, volume=40, taker=20),
        make_bar("5m", NOW, 107, 107, 107, volume=30, taker=15),
    )
    assert encode(compute_rolling_vp(tie_bars, step, TICK)) == encode(
        compute_rolling_vp_stateless(tuple(to_rc2_kline(b) for b in tie_bars), step, TICK)
    )

    # 3. Wire suppression on POC_AMBIGUOUS in build_market_context
    bars_map = build_rich_fixture()
    # Set all 5m bars to exact bin edge (multiple of vp_bin_width) so POC is ambiguous!
    from quant_core.market_context.primitives import atr14_series

    atr4 = atr14_series(bars_map["4h"])[-1]
    width_dec = vp_bin_width(atr4, TICK)
    assert width_dec == rc2_vp_bin_width(atr4, TICK)
    edge_price = width_dec * 20
    ambig_m5 = tuple(
        make_bar(
            "5m",
            b.close_ms,
            edge_price,
            edge_price,
            edge_price,
            opened=edge_price,
            volume=10,
            taker=5,
        )
        for b in bars_map["5m"]
    )
    ambig_ctx = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars={**bars_map, "5m": ambig_m5},
        issues={},
        tick=TICK,
    )
    for vp_name in ("vp7", "vp14"):
        assert ambig_ctx["features"][vp_name]["status"] == "POC_AMBIGUOUS"
        assert ambig_ctx["features"][vp_name]["reason"] == "POC_AMBIGUOUS"
        assert ambig_ctx["features"][vp_name]["values"] is None
        assert ambig_ctx["features"][vp_name]["available_ms"] is None

    # 4. ZERO_VOLUME_WINDOW in VP and zero-denominator override in flow
    zero_m5 = tuple(replace(b, volume=Decimal(0), taker_buy_volume=Decimal(0)) for b in bars_map["5m"])
    raw_zero = compute_rolling_vp(zero_m5[-2016:], width_dec, TICK)
    oracle_zero = compute_rolling_vp_stateless(
        tuple(to_rc2_kline(b) for b in zero_m5[-2016:]), width_dec, TICK
    )
    assert encode(raw_zero) == encode(oracle_zero)
    assert raw_zero.status == "ZERO_VOLUME_WINDOW"

    zero_h1 = list(bars_map["1h"])
    zero_h1[-1] = replace(zero_h1[-1], volume=Decimal(0), taker_buy_volume=Decimal(0))
    zero_ctx = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars={**bars_map, "5m": zero_m5, "1h": tuple(zero_h1)},
        issues={},
        tick=TICK,
    )
    assert zero_ctx["features"]["vp7"]["status"] == "ZERO_VOLUME_WINDOW"
    assert zero_ctx["features"]["vp14"]["status"] == "ZERO_VOLUME_WINDOW"
    assert zero_ctx["features"]["flow"]["status"] == "ZERO_VOLUME_WINDOW"
    assert zero_ctx["features"]["flow"]["reason"] == "ZERO_VOLUME_WINDOW"
    assert zero_ctx["features"]["flow"]["values"] is None
    assert zero_ctx["features"]["activity"]["status"] == "ZERO_VOLUME_WINDOW"
    assert zero_ctx["features"]["compression"]["status"] == "ZERO_VOLUME_WINDOW"
    # Regime still survives!
    assert zero_ctx["features"]["regime"]["status"] == "OK"
