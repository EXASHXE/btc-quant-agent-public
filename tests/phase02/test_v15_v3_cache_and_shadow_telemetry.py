"""Production rolling-cache, market-context, and frozen B2 invariance."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from pathlib import Path

import pytest

from quant_core.collection_planner import FULL_FALLBACK, INCREMENTAL, CollectionPlanner
from quant_core.market_context.context import build_market_context
from quant_core.plan_manifest import (
    NOMINAL_CUTOFF_MS,
    RESEARCH_WARMUP_BARS,
    WARM_BARS,
    NominalPlanManifestV1,
    completed_end,
)
from quant_core.rolling_cache import (
    FRAMES_MS,
    RETENTION_OPENS,
    CacheError,
    RollingCache,
    WriteBar,
    plan_chunks,
)
from quant_core.strategy_b2_adapter import B2_DATA_REQUIREMENTS
from quant_transport.routes import DAILY_USE_SYMBOLS, SYMBOLS

D = Decimal
DEFAULT_BAR_VOLUME = D("100.000")
DEFAULT_BASE_PRICE = D("10000")
DEFAULT_PRICE_STEP = D("40")
T0 = 1_735_689_600_000  # 2025-01-01 00:00:00 UTC (divisible by 1d, 4h, 1h, 15m, 5m)
def _sha(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _private_root(tmp_path: Path, name: str = "state") -> Path:
    root = tmp_path / name
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def _make_write_bar(
    *,
    symbol: str = "BTCUSDT",
    frame: str = "1d",
    open_ms: int,
    open_: Decimal,
    high: Decimal,
    low: Decimal,
    close: Decimal,
    volume: Decimal = DEFAULT_BAR_VOLUME,
    basis: str = "ARCHIVE_FINAL_BAR",
) -> WriteBar:
    width = FRAMES_MS[frame]
    close_ms = open_ms + width
    arr = [
        format(open_, "f"),
        format(high, "f"),
        format(low, "f"),
        format(close, "f"),
        format(volume, "f"),
        format((volume * close).quantize(D("0.001")), "f"),
        100,
        format((volume * D("0.5")).quantize(D("0.001")), "f"),
        format((volume * close * D("0.5")).quantize(D("0.001")), "f"),
    ]
    rsha = hashlib.sha256(
        json.dumps(arr, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    ).hexdigest()
    ssha = _sha(f"src:{symbol}:{frame}:{open_ms}:{rsha}")
    return WriteBar(
        symbol=symbol,
        frame=frame,
        open_ms=open_ms,
        close_ms=close_ms,
        available_ms=close_ms,
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=volume,
        quote_volume=D(arr[5]),
        trade_count=100,
        taker_buy_volume=D(arr[7]),
        taker_buy_quote_volume=D(arr[8]),
        basis=basis,
        receipt_ms=None,
        source_sha=ssha,
        row_sha=rsha,
    )


def _trend_write_bars(
    *,
    symbol: str = "BTCUSDT",
    frame: str,
    count: int,
    end_ms: int,
    direction: int = 1,
    base_price: Decimal = DEFAULT_BASE_PRICE,
    step: Decimal = DEFAULT_PRICE_STEP,
) -> tuple[WriteBar, ...]:
    width = FRAMES_MS[frame]
    start_ms = end_ms - count * width
    out: list[WriteBar] = []
    for idx in range(count):
        open_ms = start_ms + idx * width
        o = base_price + step * D(idx * direction)
        c = o + step * D(direction)
        hi = max(o, c) + D("15")
        lo = min(o, c) - D("15")
        out.append(
            _make_write_bar(
                symbol=symbol,
                frame=frame,
                open_ms=open_ms,
                open_=o,
                high=hi,
                low=lo,
                close=c,
            )
        )
    return tuple(out)


# ---------------------------------------------------------------------------
# 1. 1D=64 Rolling Cache Retention & Pruning Bounds
# ---------------------------------------------------------------------------


def test_1d_retention_expanded_to_64_and_pruning_boundary(tmp_path: Path) -> None:
    """RETENTION_OPENS['1d'] is expanded to 64 while other frames remain unchanged."""
    assert dict(RETENTION_OPENS) == {
        "5m": 4032,
        "15m": 96,
        "1h": 168,
        "4h": 90,
        "1d": 64,
    }
    assert RETENTION_OPENS["1d"] == RESEARCH_WARMUP_BARS["1d"] == 64

    cache = RollingCache(_private_root(tmp_path), "RESEARCH_OFFLINE", create=True)
    w_1d = FRAMES_MS["1d"]
    end_64 = T0 + 64 * w_1d
    bars_64 = _trend_write_bars(frame="1d", count=64, end_ms=end_64)
    cache.ingest(bars_64)

    win_64 = cache.window("BTCUSDT", "1d", end_ms=end_64, count=64, as_of_ms=end_64)
    assert win_64.status == "OK"
    assert win_64.observed == 64
    assert win_64.expected == 64
    assert len(win_64.bars) == 64
    assert win_64.bars[0].open_ms == T0
    assert win_64.bars[-1].close_ms == end_64

    # Requesting 65 (> retention) fails closed with INVALID_COUNT.
    with pytest.raises(CacheError, match="INVALID_COUNT"):
        cache.window("BTCUSDT", "1d", end_ms=end_64, count=65, as_of_ms=end_64)

    # Ingesting the 65th bar prunes T0 and shifts the inclusive floor to T0 + 1d.
    bar_65 = _make_write_bar(
        frame="1d",
        open_ms=end_64,
        open_=D("12560"),
        high=D("12615"),
        low=D("12545"),
        close=D("12600"),
    )
    cache.ingest((bar_65,))

    win_shifted = cache.window("BTCUSDT", "1d", end_ms=end_64 + w_1d, count=64, as_of_ms=end_64 + w_1d)
    assert win_shifted.status == "OK"
    assert win_shifted.bars[0].open_ms == T0 + w_1d
    assert win_shifted.bars[-1].open_ms == end_64

    # Querying or writing predating the 64-bar floor raises exact ValueError("OUT_OF_RETENTION").
    with pytest.raises(ValueError, match="^OUT_OF_RETENTION$"):
        cache.window("BTCUSDT", "1d", end_ms=end_64, count=64, as_of_ms=end_64)
    with pytest.raises(ValueError, match="^OUT_OF_RETENTION$"):
        cache.ingest((bars_64[0],))


# ---------------------------------------------------------------------------
# 2. Cold-Start, Legacy 45->64 Warm-Start & Steady-State GET/Weight Bounds
# ---------------------------------------------------------------------------


def test_cold_start_legacy_upgrade_and_steady_state_get_weight_bounds(tmp_path: Path) -> None:
    """Verify exact GET/weight impact for 3-symbol and 5-symbol profiles across cold/warm/steady states."""
    w_1d = FRAMES_MS["1d"]
    end_ms = T0 + 100 * w_1d
    start_64 = end_ms - 64 * w_1d

    # Cold-start: empty cache -> single chunk GET (limit=64, weight=1, identical weight tier to limit=45).
    cold_cache = RollingCache(_private_root(tmp_path, "cold"), "RESEARCH_OFFLINE", create=True)
    cold_win = cold_cache.window("BTCUSDT", "1d", end_ms=end_ms, count=64, as_of_ms=end_ms)
    assert cold_win.status == "WARMUP"
    assert cold_win.observed == 0
    missing_cold = cold_cache.missing("BTCUSDT", "1d", end_ms=end_ms, count=64, as_of_ms=end_ms)
    assert missing_cold == ((start_64, end_ms),)

    chunks_64 = plan_chunks("BTCUSDT", "1d", missing_cold, max_requests=2, max_weight=10)
    chunks_45 = plan_chunks(
        "BTCUSDT", "1d", ((end_ms - 45 * w_1d, end_ms),), max_requests=2, max_weight=10
    )
    assert len(chunks_64) == 1 and len(chunks_45) == 1
    assert chunks_64[0].params["limit"] == 64
    assert chunks_45[0].params["limit"] == 45
    w_64, _ = chunks_64[0].validate(5, SYMBOLS)
    w_45, _ = chunks_45[0].validate(5, SYMBOLS)
    assert w_64 == 1 and w_45 == 1  # Both stay in Binance <100 kline weight=1 tier.

    # Legacy 45-bar cache upgraded to 64-bar retention -> one-time FULL_FALLBACK (19 missing > MAX_REPAIR_BARS=4).
    upgrade_cache = RollingCache(_private_root(tmp_path, "upgrade"), "RESEARCH_OFFLINE", create=True)
    upgrade_cache.ingest(_trend_write_bars(frame="1d", count=45, end_ms=end_ms))
    with upgrade_cache.snapshot() as snap:
        planner = CollectionPlanner(snap)
        up_plan = planner.frame("BTCUSDT", "1d", start_64, end_ms, end_ms)
    assert up_plan.mode == FULL_FALLBACK
    assert len(up_plan.requests) == 1
    assert up_plan.requests[0].params["limit"] == 64
    assert up_plan.requests[0].validate(5, SYMBOLS)[0] == 1

    # Steady-state warm 64-bar cache -> 0 GETs intra-day, 1 GET (limit=1, weight=1) on 1D rollover.
    warm_cache = RollingCache(_private_root(tmp_path, "warm"), "RESEARCH_OFFLINE", create=True)
    warm_cache.ingest(_trend_write_bars(frame="1d", count=64, end_ms=end_ms))
    with warm_cache.snapshot() as snap:
        planner = CollectionPlanner(snap)
        intraday_plan = planner.frame("BTCUSDT", "1d", start_64, end_ms, end_ms)
        rollover_plan = planner.frame(
            "BTCUSDT", "1d", start_64 + w_1d, end_ms + w_1d, end_ms + w_1d
        )
    assert intraday_plan.mode == INCREMENTAL
    assert intraday_plan.requests == ()
    assert rollover_plan.mode == INCREMENTAL
    assert len(rollover_plan.requests) == 1
    assert rollover_plan.requests[0].params["limit"] == 1
    assert rollover_plan.requests[0].validate(5, SYMBOLS)[0] == 1

    # Nominal full-plan caps for 3-symbol (SYMBOLS) and 5-symbol (DAILY_USE_SYMBOLS) profiles.
    manifest_3 = NominalPlanManifestV1.for_plan("S3_PLAN_A", NOMINAL_CUTOFF_MS, SYMBOLS, 5)
    manifest_5 = NominalPlanManifestV1.for_plan("S3_PLAN_A", NOMINAL_CUTOFF_MS, DAILY_USE_SYMBOLS, 5)
    assert len(manifest_3.requests) == 39 and manifest_3.total_weight == 57
    assert len(manifest_5.requests) == 63 and manifest_5.total_weight == 93
    # Verify 1d requests in nominal plan request exactly 64 bars at weight=1 each.
    d1_reqs_5 = [
        (req, wt)
        for req, wt in zip(manifest_5.requests, manifest_5.weights, strict=True)
        if req.params.get("interval") == "1d"
    ]
    assert len(d1_reqs_5) == 5
    assert all(req.params["limit"] == 64 and wt == 1 for req, wt in d1_reqs_5)
    assert completed_end("1d", NOMINAL_CUTOFF_MS) % w_1d == 0


# ---------------------------------------------------------------------------
# 3. Frozen B2 32-Bar Slice Invariance (64-bar vs 45-bar cache)
# ---------------------------------------------------------------------------


def test_b2_32_bar_slice_and_market_context_parity_invariant_to_1d_64_expansion(tmp_path: Path) -> None:
    """Expanding 1D cache retention 45->64 preserves exact 32-bar B2 slice and 45-bar context parity."""
    w_1d = FRAMES_MS["1d"]
    end_ms = T0 + 100 * w_1d
    full_64 = _trend_write_bars(frame="1d", count=64, end_ms=end_ms)
    suffix_45 = full_64[-45:]

    cache_64 = RollingCache(_private_root(tmp_path, "c64"), "RESEARCH_OFFLINE", create=True)
    cache_45 = RollingCache(_private_root(tmp_path, "c45"), "RESEARCH_OFFLINE", create=True)
    cache_64.ingest(full_64)
    cache_45.ingest(suffix_45)

    # Exact B2 32-bar window parity (WARM_BARS == 32 == B2_DATA_REQUIREMENTS.warmup_bars['1d']).
    assert WARM_BARS == 32 == B2_DATA_REQUIREMENTS.warmup_bars["1d"]
    b2_from_64 = cache_64.window("BTCUSDT", "1d", end_ms=end_ms, count=WARM_BARS, as_of_ms=end_ms)
    b2_from_45 = cache_45.window("BTCUSDT", "1d", end_ms=end_ms, count=WARM_BARS, as_of_ms=end_ms)
    assert b2_from_64.status == "OK" and b2_from_45.status == "OK"
    assert b2_from_64.bars == b2_from_45.bars
    assert len(b2_from_64.bars) == 32

    # Market context 1D regime evaluation remains bit-for-bit identical whether given 45 or 64 1D bars.
    h4_90 = _trend_write_bars(frame="4h", count=90, end_ms=end_ms)
    h1_168 = _trend_write_bars(frame="1h", count=168, end_ms=end_ms)
    m15_96 = _trend_write_bars(frame="15m", count=96, end_ms=end_ms)
    m5_288 = _trend_write_bars(frame="5m", count=288, end_ms=end_ms)
    bars_64_win = cache_64.window("BTCUSDT", "1d", end_ms=end_ms, count=64, as_of_ms=end_ms).bars
    bars_45_win = cache_45.window("BTCUSDT", "1d", end_ms=end_ms, count=45, as_of_ms=end_ms).bars
    assert bars_64_win[-32:] == bars_45_win[-32:] == b2_from_64.bars

    src_sha = _sha("b2-parity-ctx")
    ctx_64 = build_market_context(
        symbol="BTCUSDT",
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=end_ms,
        end_ms=end_ms,
        source_sha=src_sha,
        generation=1,
        bars={"1d": bars_64_win, "4h": h4_90, "1h": h1_168, "15m": m15_96, "5m": m5_288},
        issues={},
        tick=D("0.1"),
    )
    ctx_45 = build_market_context(
        symbol="BTCUSDT",
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=end_ms,
        end_ms=end_ms,
        source_sha=src_sha,
        generation=1,
        bars={"1d": bars_45_win, "4h": h4_90, "1h": h1_168, "15m": m15_96, "5m": m5_288},
        issues={},
        tick=D("0.1"),
    )
    assert ctx_64["features"]["regime"] == ctx_45["features"]["regime"]
    assert ctx_64["candle_completeness"]["1d"] == ctx_45["candle_completeness"]["1d"]
