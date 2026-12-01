"""F01, F03 & AST Purity tests for quant_core.market_context.

Tests byte-exact canonical parity against the read-only RC2 quant_research.track_c
oracle (test-only import!), RollingVpAccumulator equivalence across all state
transitions, ambient Decimal context isolation, and AST import purity.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, replace
from decimal import (
    ROUND_CEILING,
    ROUND_FLOOR,
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    localcontext,
)
from pathlib import Path

import pytest

from quant_core.market_context import (
    FundingPoint,
    OhlcvBar,
    RollingVpAccumulator,
    VpResult,
    build_market_context,
    compute_rolling_vp,
    vp_bin_width,
)
from quant_core.market_context.contracts import FRAMES_MS, canonical_json

# TEST-ONLY RC2 parity oracle imports (NEVER imported in production quant_core.market_context).
from quant_research._common import DAY, FRAMES, HOUR, D, encode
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

NOW = 1_000 * DAY
SYMBOL = "BTCUSDT"
TICK = Decimal("0.01")
SOURCE_SHA = "a" * 64


@dataclass(frozen=True, slots=True)
class SourceFreeBar:
    """Pure test fixture satisfying OhlcvBar Protocol with zero quant_research coupling."""

    symbol: str
    frame: str
    open_ms: int
    close_ms: int
    available_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    quote_volume: Decimal | None = None
    trade_count: int | None = None
    taker_buy_volume: Decimal | None = None
    taker_buy_quote_volume: Decimal | None = None


def make_bar(
    frame: str,
    end_ms: int,
    low: int | str | Decimal = 98,
    high: int | str | Decimal = 103,
    close: int | str | Decimal = 100,
    *,
    opened: int | str | Decimal | None = None,
    volume: int | str | Decimal = 100,
    taker: int | str | Decimal | None = 70,
    symbol: str = SYMBOL,
    available_ms: int | None = None,
) -> SourceFreeBar:
    width = FRAMES_MS[frame]
    return SourceFreeBar(
        symbol=symbol,
        frame=frame,
        open_ms=end_ms - width,
        close_ms=end_ms,
        available_ms=end_ms if available_ms is None else available_ms,
        open=Decimal(str(close if opened is None else opened)),
        high=Decimal(str(high)),
        low=Decimal(str(low)),
        close=Decimal(str(close)),
        volume=Decimal(str(volume)),
        taker_buy_volume=None if taker is None else Decimal(str(taker)),
    )


def make_series(
    frame: str,
    count: int,
    end_ms: int = NOW,
    **kwargs,
) -> tuple[SourceFreeBar, ...]:
    width = FRAMES_MS[frame]
    return tuple(
        make_bar(frame, end_ms - (count - idx - 1) * width, **kwargs) for idx in range(count)
    )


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


def build_rich_fixture(
    *,
    trend: bool = False,
    sweep: bool = True,
    end_ms: int = NOW,
    symbol: str = SYMBOL,
) -> dict[str, tuple[SourceFreeBar, ...]]:
    day_end = (end_ms // FRAMES_MS["1d"]) * FRAMES_MS["1d"]
    h4_end = (end_ms // FRAMES_MS["4h"]) * FRAMES_MS["4h"]
    h1_end = (end_ms // FRAMES_MS["1h"]) * FRAMES_MS["1h"]
    m15_end = (end_ms // FRAMES_MS["15m"]) * FRAMES_MS["15m"]

    day = make_series("1d", 45, end_ms=day_end, low=105, high=125, close=115, symbol=symbol)
    if trend:
        day = tuple(
            make_bar(
                "1d",
                row.close_ms,
                82 + 3 * idx,
                102 + 3 * idx,
                92 + 3 * idx,
                symbol=symbol,
            )
            for idx, row in enumerate(day)
        )
    h4 = tuple(
        make_bar(
            "4h",
            row.close_ms,
            102 - (4 if idx % 12 == 8 else 0),
            128 + (5 if idx % 12 == 4 else 0),
            112,
            symbol=symbol,
        )
        for idx, row in enumerate(make_series("4h", 90, end_ms=h4_end, symbol=symbol))
    )
    h1 = list(make_series("1h", 168, end_ms=h1_end, low=100, high=118, close=111, symbol=symbol))
    for idx, val in ((-16, "95.5"), (-8, "95")):
        h1[idx] = replace(h1[idx], low=Decimal(val))
    if sweep:
        h1[-1] = make_bar(
            "1h",
            h1_end,
            93,
            117,
            113,
            opened=112,
            volume=140,
            taker=100,
            symbol=symbol,
        )
    m15 = make_series("15m", 96, end_ms=m15_end, low=100, high=118, close=111, symbol=symbol)
    m5 = list(make_series("5m", 4032, end_ms=end_ms, symbol=symbol))
    for idx, row in enumerate(m5):
        if h1_end - FRAMES_MS["1h"] < row.close_ms <= h1_end:
            sub_idx = (row.open_ms - (h1_end - FRAMES_MS["1h"])) // FRAMES_MS["5m"]
            m5[idx] = make_bar(
                "5m",
                row.close_ms,
                93 if sub_idx == 2 else 99,
                117,
                113,
                volume=110,
                taker=80 if sub_idx % 2 == 0 else 65,
                symbol=symbol,
            )
        else:
            # Varying taker volume for non-flat compression baseline
            m5[idx] = replace(row, taker_buy_volume=Decimal(40 + (idx % 37)))
    return {
        "1d": day,
        "4h": h4,
        "1h": tuple(h1),
        "15m": m15,
        "5m": tuple(m5),
    }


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


def test_f01_invalid_atr_insufficient_pivots_and_vp_precision_errors():
    bars_map = build_rich_fixture()

    # 1. Flat 4h bars -> INVALID_ATR:4h -> INVALID_INPUT on regime, vp7, vp14, pools
    flat_h4 = make_series("4h", 90, end_ms=NOW, low=100, high=100, close=100)
    ctx_flat = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars={**bars_map, "4h": flat_h4},
        issues={},
        tick=TICK,
    )
    assert ctx_flat["features"]["regime"]["status"] == "INVALID_INPUT"
    assert ctx_flat["features"]["regime"]["reason"] == "INVALID_ATR:4h"
    assert ctx_flat["features"]["vp7"]["status"] == "INVALID_INPUT"
    assert ctx_flat["features"]["vp7"]["reason"] == "INVALID_ATR:4h"
    assert ctx_flat["features"]["vp14"]["status"] == "INVALID_INPUT"
    assert ctx_flat["features"]["pools"]["status"] == "INVALID_INPUT"
    assert ctx_flat["features"]["pools"]["reason"] == "INVALID_ATR:4h"
    # Unrelated blocks survive
    assert ctx_flat["features"]["activity"]["status"] == "OK"
    assert ctx_flat["features"]["compression"]["status"] == "OK"
    assert ctx_flat["features"]["flow"]["status"] == "OK"
    assert ctx_flat["features"]["flow"]["values"]["latest_1h_sfp_status"] == "INVALID_ATR:4h"

    # 2. Constant non-flat 4h bars -> PIVOT_INSUFFICIENT:4h -> DATA_UNAVAILABLE on regime
    no_piv_h4 = make_series("4h", 90, end_ms=NOW, low=98, high=103, close=100)
    ctx_nopiv = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars={**bars_map, "4h": no_piv_h4},
        issues={},
        tick=TICK,
    )
    assert ctx_nopiv["features"]["regime"]["status"] == "DATA_UNAVAILABLE"
    assert ctx_nopiv["features"]["regime"]["reason"] == "PIVOT_INSUFFICIENT:4h"
    assert ctx_nopiv["features"]["vp7"]["status"] == "OK"

    # 3. Unsupported >40 fractional digits in VP precision -> INVALID_INPUT
    bad_vol = Decimal("10." + "0" * 44 + "1")
    bad_m5 = (*bars_map["5m"][:-1], replace(bars_map["5m"][-1], volume=bad_vol))
    with pytest.raises(ValueError, match="^INVALID_INPUT$"):
        compute_rolling_vp(bad_m5[-2016:], Decimal(5), TICK)

    ctx_prec = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars={**bars_map, "5m": bad_m5},
        issues={},
        tick=TICK,
    )
    assert ctx_prec["features"]["vp7"]["status"] == "INVALID_INPUT"
    assert ctx_prec["features"]["vp7"]["reason"] == "VP_INPUT_PRECISION_UNSUPPORTED"
    assert ctx_prec["features"]["regime"]["status"] == "OK"


@pytest.mark.parametrize(
    ("prec", "rounding"),
    [
        (6, ROUND_FLOOR),
        (28, ROUND_CEILING),
        (80, ROUND_HALF_EVEN),
    ],
)
def test_f01_ambient_decimal_context_perturbation_byte_identical(prec, rounding):
    bars_map = build_rich_fixture(trend=True, sweep=True)
    funding = (FundingPoint(SYMBOL, NOW - HOUR, NOW - HOUR, None, Decimal("0.000123456789")),)

    baseline = canonical_json(
        build_market_context(
            symbol=SYMBOL,
            namespace="RESEARCH_OFFLINE",
            basis="ARCHIVE_FINAL_BAR",
            as_of_ms=NOW,
            end_ms=NOW,
            source_sha=SOURCE_SHA,
            generation=1,
            bars=bars_map,
            issues={},
            tick=TICK,
            funding=funding,
        )
    )
    with localcontext(Context(prec=prec, rounding=rounding)):
        perturbed = canonical_json(
            build_market_context(
                symbol=SYMBOL,
                namespace="RESEARCH_OFFLINE",
                basis="ARCHIVE_FINAL_BAR",
                as_of_ms=NOW,
                end_ms=NOW,
                source_sha=SOURCE_SHA,
                generation=1,
                bars=bars_map,
                issues={},
                tick=TICK,
                funding=funding,
            )
        )
    assert perturbed == baseline


def test_f03_accumulator_vs_stateless_all_transitions():
    bars = tuple(
        make_bar(
            "5m",
            NOW - (120 - idx - 1) * FRAMES_MS["5m"],
            91 + idx % 4,
            117 + idx % 7,
            100 + idx % 3,
            volume=idx + 5,
            taker=idx + 2,
        )
        for idx in range(120)
    )
    acc = RollingVpAccumulator(chunk_bars=4)
    win = 24
    delta = Decimal("2.5")

    # 1. Every forward step (1-bar and 4-bar chunk-aligned)
    for start in range(60):
        window = bars[start : start + win]
        t_ms = window[-1].close_ms
        got = acc.compute(
            window, delta, TICK, namespace="RESEARCH_OFFLINE", generation=1, as_of_ms=t_ms
        )
        exp = compute_rolling_vp(window, delta, TICK)
        assert encode(got) == encode(exp)
        # Idempotent identical repeat
        got2 = acc.compute(
            window, delta, TICK, namespace="RESEARCH_OFFLINE", generation=1, as_of_ms=t_ms
        )
        assert encode(got2) == encode(exp)

    # 2. Chunk-aligned fast path increments without rebuild
    rebuilds_before = acc._rebuild_count
    w0 = bars[60 : 60 + win]
    w1 = bars[64 : 64 + win]
    assert encode(
        acc.compute(
            w0, delta, TICK, namespace="RESEARCH_OFFLINE", generation=1, as_of_ms=w0[-1].close_ms
        )
    ) == encode(compute_rolling_vp(w0, delta, TICK))
    rebuilds_after_w0 = acc._rebuild_count
    assert encode(
        acc.compute(
            w1, delta, TICK, namespace="RESEARCH_OFFLINE", generation=1, as_of_ms=w1[-1].close_ms
        )
    ) == encode(compute_rolling_vp(w1, delta, TICK))
    assert acc._rebuild_count == rebuilds_after_w0  # incremental hit, zero rebuild!
    assert rebuilds_after_w0 >= rebuilds_before

    # 3. Tick change (even with unchanged max(delta, tick)) forces rebuild
    rebuilds_before = acc._rebuild_count
    got_tick = acc.compute(
        w1,
        delta,
        Decimal("0.10"),
        namespace="RESEARCH_OFFLINE",
        generation=1,
        as_of_ms=w1[-1].close_ms,
    )
    assert encode(got_tick) == encode(compute_rolling_vp(w1, delta, Decimal("0.10")))
    assert acc._rebuild_count == rebuilds_before + 1

    # 4. Overlap mutation (including available_ms mutation) forces rebuild
    rebuilds_before = acc._rebuild_count
    mutated = (*w1[:5], replace(w1[5], volume=Decimal(9999)), *w1[6:])
    got_mut = acc.compute(
        mutated,
        delta,
        Decimal("0.10"),
        namespace="RESEARCH_OFFLINE",
        generation=1,
        as_of_ms=w1[-1].close_ms,
    )
    assert encode(got_mut) == encode(compute_rolling_vp(mutated, delta, Decimal("0.10")))
    assert acc._rebuild_count == rebuilds_before + 1

    # 5. Audited correction / generation increment with identical OHLCV forces rebuild
    rebuilds_before = acc._rebuild_count
    got_gen = acc.compute(
        mutated,
        delta,
        Decimal("0.10"),
        namespace="RESEARCH_OFFLINE",
        generation=2,
        as_of_ms=w1[-1].close_ms,
    )
    assert encode(got_gen) == encode(compute_rolling_vp(mutated, delta, Decimal("0.10")))
    assert acc._rebuild_count == rebuilds_before + 1

    # 6. Rewind (earlier start_ms) and backwards knowledge clock force rebuild
    rebuilds_before = acc._rebuild_count
    got_rewind = acc.compute(
        w0,
        delta,
        Decimal("0.10"),
        namespace="RESEARCH_OFFLINE",
        generation=2,
        as_of_ms=w0[-1].close_ms,
    )
    assert encode(got_rewind) == encode(compute_rolling_vp(w0, delta, Decimal("0.10")))
    assert acc._rebuild_count == rebuilds_before + 1

    # 7. Namespace switch resets accumulator
    rebuilds_before = acc._rebuild_count
    got_ns = acc.compute(
        w0,
        delta,
        Decimal("0.10"),
        namespace="LIVE_PUBLIC",
        generation=2,
        as_of_ms=w0[-1].close_ms,
    )
    assert encode(got_ns) == encode(compute_rolling_vp(w0, delta, Decimal("0.10")))
    assert acc._rebuild_count == rebuilds_before + 1

    # 8. Gap returns DATA_GAP:5m (clears state) then restore matches stateless
    gapped = (*w0[:10], *w0[11:])
    gap_res = acc.compute(
        gapped,
        delta,
        Decimal("0.10"),
        namespace="LIVE_PUBLIC",
        generation=2,
        as_of_ms=w0[-1].close_ms,
    )
    assert gap_res.status == "DATA_GAP:5m"
    assert gap_res.poc is None
    restored = acc.compute(
        w0,
        delta,
        Decimal("0.10"),
        namespace="LIVE_PUBLIC",
        generation=2,
        as_of_ms=w0[-1].close_ms,
    )
    assert encode(restored) == encode(compute_rolling_vp(w0, delta, Decimal("0.10")))

    # 9. Inside build_market_context: accumulator matches stateless byte-for-byte
    bars_map = build_rich_fixture()
    full_acc = RollingVpAccumulator()
    ctx_stateless = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=bars_map,
        issues={},
        tick=TICK,
    )
    ctx_acc = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=bars_map,
        issues={},
        tick=TICK,
        accumulator=full_acc,
    )
    assert canonical_json(ctx_acc) == canonical_json(ctx_stateless)


def test_f01_ast_purity_zero_forbidden_imports():
    pkg_dir = (
        Path(__file__).resolve().parents[2]
        / "packages"
        / "quant_core"
        / "src"
        / "quant_core"
        / "market_context"
    )
    allowed_stdlib = {
        "__future__",
        "bisect",
        "collections",
        "collections.abc",
        "dataclasses",
        "decimal",
        "functools",
        "hashlib",
        "itertools",
        "json",
        "math",
        "operator",
        "re",
        "types",
        "typing",
    }
    forbidden_roots = {
        "quant_research",
        "quant_transport",
        "quant_agent_bridge",
        "sqlite3",
        "os",
        "pathlib",
        "time",
        "datetime",
        "socket",
        "sys",
        "subprocess",
        "io",
        "urllib",
        "http",
        "shutil",
        "tempfile",
    }
    py_files = sorted(pkg_dir.glob("*.py"))
    assert len(py_files) == 7

    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    assert root not in forbidden_roots, f"Forbidden import {alias.name} in {path.name}"
                    assert alias.name in allowed_stdlib, f"Unexpected import {alias.name} in {path.name}"
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    # Relative import within quant_core.market_context only (level == 1)
                    assert node.level == 1, f"Upward relative import in {path.name}"
                    continue
                mod = node.module or ""
                root = mod.split(".")[0]
                assert root not in forbidden_roots, f"Forbidden import {mod} in {path.name}"
                assert not mod.startswith("quant_core.") or mod.startswith(
                    "quant_core.market_context"
                ), f"Forbidden quant_core import {mod} in {path.name}"
                assert mod in allowed_stdlib or mod.startswith(
                    "quant_core.market_context"
                ), f"Unexpected import {mod} in {path.name}"
