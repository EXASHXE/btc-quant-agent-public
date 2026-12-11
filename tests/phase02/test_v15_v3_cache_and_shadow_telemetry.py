"""Offline tests for v1.5 1D=64 rolling cache warmup expansion & DEFAULT_OFF V3 shadow telemetry.

Covers:
1. RollingCache 1D=64 retention, pruning boundary, and count guards (resolving M-02).
2. Cold-start, legacy 45->64 upgrade, and steady-state incremental GET/weight bounds
   for 3-symbol and 5-symbol profiles.
3. Frozen B2 32-bar slice invariance (64-bar vs 45-bar trailing parity).
4. RegimeRouterV3 WARMUP_V3=64 satisfaction on 64-bar cache vs fail-closed
   INSUFFICIENT_WARMUP below 64 bars (45 and 63 bars).
5. Opt-in DEFAULT_OFF passive shadow telemetry determinism, immutability,
   secret-freedom, bounded ring behavior, zero V2/B2 interference, and pure-stdlib AST.
"""

from __future__ import annotations

import ast
import hashlib
import json
import sys
from dataclasses import FrozenInstanceError, replace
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
from quant_core.regime_router_v2 import Direction, RegimeRouterV2
from quant_core.regime_router_v3 import (
    PROVISIONAL_LIQUIDITY_HEURISTIC_LABEL,
    REASON_INSUFFICIENT_1D_WARMUP_LT_64,
    REASON_PROVISIONAL_TOP5_DEPTH_BELOW_THRESHOLD,
    WARMUP_V3,
    LiquidityModeV3,
    RegimeRouterV3,
    RegimeStateV3,
    compare_v2_v3,
)
from quant_core.regime_v3_shadow_telemetry import (
    B2_EXEMPTION_TAG,
    DEFAULT_ENABLED,
    MODE_DISABLED,
    MODE_PASSIVE_SHADOW,
    NON_AUTHORITATIVE_TAG,
    SCHEMA_VERSION,
    SUMMARY_SCHEMA_VERSION,
    RegimeV3ShadowTelemetryRecorder,
    ShadowTelemetryConfig,
    build_v3_shadow_telemetry_record,
)
from quant_core.rolling_cache import (
    FRAMES_MS,
    RETENTION_OPENS,
    CacheError,
    RollingCache,
    WriteBar,
    plan_chunks,
)
from quant_core.strategy_b2_adapter import B2_DATA_REQUIREMENTS, compute_b2_dependency_digests
from quant_core.strategy_contracts import StrategyContractError, StrategyEvaluationInput
from quant_transport.routes import DAILY_USE_SYMBOLS, SYMBOLS

D = Decimal
DEFAULT_BAR_VOLUME = D("100.000")
DEFAULT_BASE_PRICE = D("10000")
DEFAULT_PRICE_STEP = D("40")
DEFAULT_TOP5_SIDE_NOTIONAL = D("500000")
T0 = 1_735_689_600_000  # 2025-01-01 00:00:00 UTC (divisible by 1d, 4h, 1h, 15m, 5m)
REPO_ROOT = Path(__file__).resolve().parents[2]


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


def _make_live_context(
    cycle_ms: int,
    *,
    top5_side_notional: Decimal = DEFAULT_TOP5_SIDE_NOTIONAL,
    extra_secret_blob: dict[str, str] | None = None,
) -> dict[str, object]:
    bid = D("10000")
    ask = D("10001")
    level_qty = (top5_side_notional / D("5") / bid).quantize(D("0.0001"))
    bids = [[format(bid - D(i), "f"), format(level_qty, "f")] for i in range(5)]
    asks = [[format(ask + D(i), "f"), format(level_qty, "f")] for i in range(5)]
    ctx: dict[str, object] = {
        "quote": {
            "source_event_ms": cycle_ms - 1000,
            "received_venue_upper_ms": cycle_ms - 500,
            "values": {
                "bidPrice": format(bid, "f"),
                "askPrice": format(ask, "f"),
                "bidQty": "10",
                "askQty": "10",
            },
        },
        "depth": {
            "source_event_ms": cycle_ms - 1000,
            "received_venue_upper_ms": cycle_ms - 500,
            "values": {
                "event_ms": cycle_ms - 800,
                "bids": bids,
                "asks": asks,
            },
        },
    }
    if extra_secret_blob:
        ctx.update(extra_secret_blob)
    return ctx


def _eval_input_from_cache(
    cache: RollingCache,
    *,
    symbol: str = "BTCUSDT",
    end_ms: int,
    count_1d: int,
    count_4h: int = 90,
    top5_side_notional: Decimal = DEFAULT_TOP5_SIDE_NOTIONAL,
    extra_secret_blob: dict[str, str] | None = None,
) -> StrategyEvaluationInput:
    win_1d = cache.window(symbol, "1d", end_ms=end_ms, count=count_1d, as_of_ms=end_ms)
    win_4h = cache.window(symbol, "4h", end_ms=end_ms, count=count_4h, as_of_ms=end_ms)
    assert win_1d.status == "OK" and len(win_1d.bars) == count_1d
    assert win_4h.status == "OK" and len(win_4h.bars) == count_4h
    return StrategyEvaluationInput(
        generation_id=_sha("gen-v15-cache-telemetry-1"),
        cycle_ms=end_ms,
        bar_cutoff_ms=end_ms,
        symbol=symbol,
        bars={"1d": win_1d.bars, "4h": win_4h.bars},
        funding=(),
        oi=(),
        context=_make_live_context(
            end_ms,
            top5_side_notional=top5_side_notional,
            extra_secret_blob=extra_secret_blob,
        ),
        evidence_lane="SYNTHETIC_QA_ONLY",
        source_origin="OFFLINE_FIXTURE_V2",
        source_publication_sha256="a" * 64,
    )


# ---------------------------------------------------------------------------
# 1. 1D=64 Rolling Cache Retention & Pruning Bounds
# ---------------------------------------------------------------------------


def test_1d_retention_expanded_to_64_and_pruning_boundary(tmp_path: Path) -> None:
    """RETENTION_OPENS['1d'] is expanded to 64 (= WARMUP_V3) while other frames remain unchanged."""
    assert dict(RETENTION_OPENS) == {
        "5m": 4032,
        "15m": 96,
        "1h": 168,
        "4h": 90,
        "1d": 64,
    }
    assert RETENTION_OPENS["1d"] == WARMUP_V3 == RESEARCH_WARMUP_BARS["1d"] == 64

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

    # Frozen B2 dependency digests are completely unaffected by rolling_cache expansion.
    b2_digests = compute_b2_dependency_digests()
    assert b2_digests["model.py"] == "715852ceb94ff4e1fd3ee0b5537ded4eb530f21f55167f188e8e4e6039657c24"
    assert b2_digests["engine_v1.py"] == "0ccc53ccf59ded97f22f971ead5e9261b36ca500f2b7898c712fc199b5ad9d65"
    assert b2_digests["strategy_v1.py"] == "03c8d10aef11661d486433cff151de58b8a85bfd3e088bc23b0fc53c319238ae"
    assert b2_digests["risk_v1.py"] == "dbc95782cff5b8cdcd3cea95c7c20c968e68e12d0293c7579ccde9a1560456e2"


# ---------------------------------------------------------------------------
# 4. WARMUP_V3=64 Satisfaction on 64-Bar Cache vs INSUFFICIENT_WARMUP Below 64
# ---------------------------------------------------------------------------


def test_v3_warmup_satisfied_on_64_bar_cache_and_fails_closed_below_64(tmp_path: Path) -> None:
    """64-bar 1D cache satisfies WARMUP_V3=64; 63-bar and 45-bar caches fail closed cleanly."""
    w_1d = FRAMES_MS["1d"]
    end_ms = T0 + 100 * w_1d
    cache = RollingCache(_private_root(tmp_path), "RESEARCH_OFFLINE", create=True)
    cache.ingest(_trend_write_bars(frame="1d", count=64, end_ms=end_ms, direction=1))
    cache.ingest(_trend_write_bars(frame="4h", count=90, end_ms=end_ms, direction=1))

    router_v3 = RegimeRouterV3(liquidity_mode=LiquidityModeV3.LIVE_L2_STRICT)

    # Full 64-bar 1D window satisfies WARMUP_V3=64 -> primary state (ALIGNED_TREND UP).
    inp_64 = _eval_input_from_cache(cache, end_ms=end_ms, count_1d=64, count_4h=90)
    snap_64 = router_v3.route(inp_64)
    assert snap_64.warmup_ok is True
    assert snap_64.state == RegimeStateV3.ALIGNED_TREND
    assert snap_64.direction == Direction.UP
    assert snap_64.er_1d is not None and snap_64.er_4h is not None and snap_64.vol_ratio_4h is not None
    assert REASON_INSUFFICIENT_1D_WARMUP_LT_64 not in snap_64.reason_codes

    # 63-bar and 45-bar windows still fail closed to INSUFFICIENT_WARMUP without extrapolation.
    for short_n in (63, 45):
        inp_short = _eval_input_from_cache(cache, end_ms=end_ms, count_1d=short_n, count_4h=90)
        snap_short = router_v3.route(inp_short)
        assert snap_short.warmup_ok is False
        assert snap_short.state == RegimeStateV3.INSUFFICIENT_WARMUP
        assert REASON_INSUFFICIENT_1D_WARMUP_LT_64 in snap_short.reason_codes
        assert snap_short.er_1d is None
        assert snap_short.eligible_strategy_ids == ()


# ---------------------------------------------------------------------------
# 5. DEFAULT_OFF Passive V3-Core Shadow Telemetry Determinism & Immutability
# ---------------------------------------------------------------------------


def test_shadow_telemetry_is_strictly_default_off_and_zero_interference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default configuration is strictly DEFAULT_OFF: zero V3 execution, zero records, zero V2 impact."""
    w_1d = FRAMES_MS["1d"]
    end_ms = T0 + 100 * w_1d
    cache = RollingCache(_private_root(tmp_path), "RESEARCH_OFFLINE", create=True)
    cache.ingest(_trend_write_bars(frame="1d", count=64, end_ms=end_ms, direction=1))
    cache.ingest(_trend_write_bars(frame="4h", count=90, end_ms=end_ms, direction=1))
    inp = _eval_input_from_cache(cache, end_ms=end_ms, count_1d=64, count_4h=90)

    assert DEFAULT_ENABLED is False
    cfg_default = ShadowTelemetryConfig()
    assert cfg_default.enabled is False
    assert cfg_default.telemetry_mode == MODE_DISABLED

    # Reject non-bool enabled values (e.g. truthy int 1).
    with pytest.raises(StrategyContractError, match="INVALID_BOOLEAN"):
        ShadowTelemetryConfig(enabled=1)  # type: ignore[arg-type]

    recorder_off = RegimeV3ShadowTelemetryRecorder()
    assert recorder_off.enabled is False

    # Prove V3 router is never even invoked when DEFAULT_OFF.
    def _must_not_run_v3(*args: object, **kwargs: object) -> object:
        raise AssertionError("V3_EVALUATED_WHILE_DEFAULT_OFF")

    monkeypatch.setattr(RegimeRouterV3, "route", _must_not_run_v3)
    assert recorder_off.record_cycle(inp) is None
    v2_direct = RegimeRouterV2().route(inp)
    v2_via_off, rec_off = recorder_off.observe_with_v2_passthrough(inp)
    assert rec_off is None
    assert v2_via_off == v2_direct
    assert recorder_off.records == ()
    assert recorder_off.total_recorded == 0
    assert recorder_off.summary()["enabled"] is False
    assert recorder_off.summary()["telemetry_mode"] == MODE_DISABLED


def test_shadow_telemetry_opt_in_determinism_immutability_and_secret_freedom(tmp_path: Path) -> None:
    """Opt-in recorder emits deterministic, immutable, secret-free JSON without altering V2."""
    w_1d = FRAMES_MS["1d"]
    end_ms = T0 + 100 * w_1d
    cache = RollingCache(_private_root(tmp_path), "RESEARCH_OFFLINE", create=True)
    cache.ingest(_trend_write_bars(frame="1d", count=64, end_ms=end_ms, direction=1))
    cache.ingest(_trend_write_bars(frame="4h", count=90, end_ms=end_ms, direction=1))

    secret_sentinels = {
        "api_secret": "SECRET_TOKEN_XYZ_9999",
        "chat_id": "oc_raw_private_chat_12345",
        "open_id": "ou_raw_owner_uid_67890",
    }
    # Use top5_side_notional=150000 (> MIN_DEPTH_SIDE_NOTIONAL=100000) with ref_notional=100000
    # so provisional threshold = max(1000, 2*100000) = 200000 triggers provisional telemetry tag only!
    inp_64 = _eval_input_from_cache(
        cache,
        end_ms=end_ms,
        count_1d=64,
        count_4h=90,
        top5_side_notional=D("150000"),
        extra_secret_blob=secret_sentinels,
    )
    inp_45 = _eval_input_from_cache(
        cache,
        end_ms=end_ms,
        count_1d=45,
        count_4h=90,
        top5_side_notional=D("150000"),
        extra_secret_blob=secret_sentinels,
    )

    cfg_on = ShadowTelemetryConfig(
        enabled=True,
        liquidity_mode=LiquidityModeV3.LIVE_L2_STRICT,
        ref_notional_usdt=D("100000"),
        max_records=2,
    )
    assert cfg_on.telemetry_mode == MODE_PASSIVE_SHADOW

    rec_a = RegimeV3ShadowTelemetryRecorder(cfg_on)
    rec_b = RegimeV3ShadowTelemetryRecorder(cfg_on)

    v2_direct = RegimeRouterV2().route(inp_64)
    v2_pass, r1 = rec_a.observe_with_v2_passthrough(inp_64)
    r1_repeat = rec_b.record_cycle(inp_64)

    # Zero V2 routing or eligibility interference.
    assert v2_pass == v2_direct
    assert r1 is not None and r1_repeat is not None
    assert r1 == r1_repeat
    assert r1.to_canonical_json() == r1_repeat.to_canonical_json()
    assert r1.record_sha256 == r1_repeat.record_sha256

    # Verify required semantic fields, warmup state, provisional liquidity tag, and JSON validity.
    assert r1.schema_version == SCHEMA_VERSION
    assert r1.telemetry_mode == MODE_PASSIVE_SHADOW
    assert r1.authority_tag == NON_AUTHORITATIVE_TAG
    assert r1.b2_exemption_tag == B2_EXEMPTION_TAG
    assert r1.warmup_required_bars == 64
    assert r1.observed_1d_bars == 64 and r1.observed_4h_bars == 90
    assert r1.v3_warmup_ok is True
    assert r1.v3_state == RegimeStateV3.ALIGNED_TREND.value
    assert r1.direction_match is True and r1.direction_diff == "MATCH"
    assert r1.provisional_liquidity_tag == PROVISIONAL_LIQUIDITY_HEURISTIC_LABEL
    assert r1.provisional_liquidity_heuristic_ok is False
    assert REASON_PROVISIONAL_TOP5_DEPTH_BELOW_THRESHOLD in r1.v3_reason_codes
    assert "PROVISIONAL_DEPTH_HEURISTIC_FLAGGED" in r1.divergence_codes

    raw_json = r1.to_canonical_json()
    parsed = json.loads(raw_json)
    assert parsed["record_sha256"] == r1.record_sha256
    assert parsed["warmup"]["v3_warmup_ok"] is True
    assert parsed["liquidity_telemetry"]["provisional_liquidity_tag"] == PROVISIONAL_LIQUIDITY_HEURISTIC_LABEL

    # Float-free verification across full JSON tree.
    def _assert_no_floats(node: object) -> None:
        assert type(node) is not float
        if isinstance(node, dict):
            for v in node.values():
                _assert_no_floats(v)
        elif isinstance(node, list):
            for v in node:
                _assert_no_floats(v)

    _assert_no_floats(parsed)

    # Secret-freedom verification: none of the injected context secrets appear anywhere.
    for secret_val in secret_sentinels.values():
        assert secret_val not in raw_json

    # Immutability verification: frozen dataclass, read-only summary, isolated dict copy, tamper rejection.
    with pytest.raises(FrozenInstanceError):
        cfg_on.enabled = False  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        r1.v3_state = "PURE_RANGE"  # type: ignore[misc]
    d_copy = r1.to_canonical_dict()
    d_copy["symbol"] = "TAMPERED"
    assert r1.symbol == "BTCUSDT"
    with pytest.raises(StrategyContractError, match="RECORD_DIGEST_MISMATCH"):
        replace(r1, record_sha256="0" * 64)
    with pytest.raises(StrategyContractError, match="INCONSISTENT_DIRECTION_MATCH"):
        replace(r1, direction_match=False, record_sha256="")

    # Bounded ring behavior (max_records=2) + insufficient-warmup record + summary immutability.
    r2 = rec_a.record_cycle(inp_45)
    assert r2 is not None
    assert r2.v3_warmup_ok is False
    assert r2.observed_1d_bars == 45
    assert r2.v3_state == RegimeStateV3.INSUFFICIENT_WARMUP.value
    assert r2.v2_direction == Direction.UNKNOWN.value
    assert r2.v3_direction == Direction.UNKNOWN.value
    assert r2.direction_match is True
    assert r2.direction_diff == "MATCH"
    assert REASON_INSUFFICIENT_1D_WARMUP_LT_64 in r2.v3_reason_codes
    assert "V3_INSUFFICIENT_WARMUP" in r2.divergence_codes

    # Passing a mismatched pre-computed v2_route fails closed with V2_PASSTHROUGH_DRIFT_DETECTED.
    v2_64_mismatch = replace(v2_direct, reason="FORCED_DRIFT")
    with pytest.raises(StrategyContractError, match="V2_PASSTHROUGH_DRIFT_DETECTED"):
        rec_a.record_cycle(inp_64, v2_route=v2_64_mismatch)

    # Direction & state diff verification: 1D UP trend + 4H shock bar -> V3 State F (UNKNOWN) vs V2 UP/UNKNOWN.
    shock_cache = RollingCache(_private_root(tmp_path, "shock"), "RESEARCH_OFFLINE", create=True)
    shock_cache.ingest(_trend_write_bars(frame="1d", count=64, end_ms=end_ms, direction=1))
    h4_trend = list(_trend_write_bars(frame="4h", count=90, end_ms=end_ms, direction=1))
    last_bar = h4_trend[-1]
    h4_trend[-1] = _make_write_bar(
        frame="4h",
        open_ms=last_bar.open_ms,
        open_=last_bar.open,
        high=last_bar.open + D("600"),
        low=last_bar.low,
        close=last_bar.open + D("500"),
    )
    shock_cache.ingest(tuple(h4_trend))
    inp_shock = _eval_input_from_cache(shock_cache, end_ms=end_ms, count_1d=64, count_4h=90)
    r_shock = build_v3_shadow_telemetry_record(inp_shock)
    assert r_shock.v3_state == RegimeStateV3.SHOCK_DISLOCATION.value
    assert r_shock.v3_shock_active is True
    assert r_shock.v3_direction == Direction.UNKNOWN.value
    assert r_shock.state_diff.endswith("->F:SHOCK_DISLOCATION")
    if r_shock.v2_direction != Direction.UNKNOWN.value:
        assert r_shock.direction_match is False
        assert r_shock.direction_diff == f"{r_shock.v2_direction}->UNKNOWN"

    r3 = rec_a.record_cycle(inp_64)
    assert r3 is not None and r3 == r1
    assert len(rec_a.records) == 2
    assert rec_a.records == (r2, r3)
    assert rec_a.total_recorded == 3
    assert rec_a.dropped_records == 1
    assert len(rec_a.export_canonical_json_lines()) == 2

    summary = rec_a.summary()
    assert summary["schema_version"] == SUMMARY_SCHEMA_VERSION
    assert summary["total_recorded"] == 3
    assert summary["stored_records"] == 2
    assert summary["dropped_records"] == 1
    assert summary["warmup_ok_count"] == 1
    assert summary["insufficient_warmup_count"] == 1
    assert summary["provisional_depth_flagged_count"] == 2
    assert summary["symbols"] == ("BTCUSDT",)
    with pytest.raises(TypeError):
        summary["enabled"] = False  # type: ignore[index]

    # Standalone builder matches recorder output bit-for-bit.
    built = build_v3_shadow_telemetry_record(
        inp_64,
        liquidity_mode=LiquidityModeV3.LIVE_L2_STRICT,
        ref_notional_usdt=D("100000"),
    )
    assert built == r1

    # Stage 2A historical no-L2 mode tags BYPASSED_NO_HISTORICAL_L2 and provisional_liquidity_heuristic_ok=None.
    cfg_stage2a = ShadowTelemetryConfig(
        enabled=True,
        liquidity_mode=LiquidityModeV3.STAGE2A_HISTORICAL_NO_L2,
    )
    rec_stage2a = RegimeV3ShadowTelemetryRecorder(cfg_stage2a).record_cycle(inp_64)
    assert rec_stage2a is not None
    assert rec_stage2a.liquidity_mode == LiquidityModeV3.STAGE2A_HISTORICAL_NO_L2.value
    assert rec_stage2a.liquidity_status == "BYPASSED_NO_HISTORICAL_L2"
    assert rec_stage2a.provisional_liquidity_heuristic_ok is None
    assert rec_stage2a.provisional_liquidity_tag == PROVISIONAL_LIQUIDITY_HEURISTIC_LABEL
    assert "V3_STAGE2A_L2_BYPASS" in rec_stage2a.divergence_codes


def test_l3_f01_external_comparison_counterexamples_and_record_invariants(tmp_path: Path) -> None:
    """Reproduce and fail-closed reject all three Sol WEB L3-F01 counterexamples plus bypass probes."""
    w_1d = FRAMES_MS["1d"]
    end_ms = T0 + 100 * w_1d
    cache = RollingCache(_private_root(tmp_path, "l3f01"), "RESEARCH_OFFLINE", create=True)
    cache.ingest(_trend_write_bars(symbol="BTCUSDT", frame="1d", count=64, end_ms=end_ms, direction=1))
    cache.ingest(_trend_write_bars(symbol="BTCUSDT", frame="4h", count=90, end_ms=end_ms, direction=1))
    cache.ingest(_trend_write_bars(symbol="ETHUSDT", frame="1d", count=64, end_ms=end_ms, direction=1))
    cache.ingest(_trend_write_bars(symbol="ETHUSDT", frame="4h", count=90, end_ms=end_ms, direction=1))

    inp_btc = _eval_input_from_cache(cache, symbol="BTCUSDT", end_ms=end_ms, count_1d=64, count_4h=90)
    inp_eth = _eval_input_from_cache(cache, symbol="ETHUSDT", end_ms=end_ms, count_1d=64, count_4h=90)

    comp_btc = compare_v2_v3(inp_btc)
    comp_eth = compare_v2_v3(inp_eth)

    # Certified canonical comparison succeeds and matches direct build bit-for-bit.
    rec_direct = build_v3_shadow_telemetry_record(inp_btc)
    rec_from_comp = build_v3_shadow_telemetry_record(inp_btc, comparison=comp_btc)
    assert rec_from_comp == rec_direct

    # Counterexample 1: BTCUSDT outer comparison containing an ETHUSDT nested V3 snapshot.
    nested_eth_comp = replace(comp_btc, v3_snapshot=comp_eth.v3_snapshot)
    with pytest.raises(ValueError, match="NESTED_V3_IDENTITY_MISMATCH"):
        build_v3_shadow_telemetry_record(inp_btc, comparison=nested_eth_comp)

    # Related nested cycle_ms identity mismatches across V3 and V2.
    nested_v3_bad_cycle = replace(comp_btc, v3_snapshot=replace(comp_btc.v3_snapshot, cycle_ms=end_ms + 1))
    with pytest.raises(ValueError, match="NESTED_V3_IDENTITY_MISMATCH"):
        build_v3_shadow_telemetry_record(inp_btc, comparison=nested_v3_bad_cycle)

    nested_v2_bad_cycle = replace(comp_btc, v2_route=replace(comp_btc.v2_route, cycle_ms=end_ms + 1))
    with pytest.raises(ValueError, match="NESTED_V2_CYCLE_MISMATCH"):
        build_v3_shadow_telemetry_record(inp_btc, comparison=nested_v2_bad_cycle)

    # Counterexample 2: Replaced V2 route reason containing arbitrary untrusted marker.
    untrusted_v2_reason = replace(
        comp_btc,
        v2_route=replace(comp_btc.v2_route, reason="QA_SYNTHETIC_UNTRUSTED_MARKER"),
    )
    with pytest.raises(ValueError, match="UNTRUSTED_V2_REASON_CODE"):
        build_v3_shadow_telemetry_record(inp_btc, comparison=untrusted_v2_reason)

    # Also reject untrusted V3 reason_codes and untrusted divergence_codes.
    untrusted_v3_reason = replace(
        comp_btc,
        v3_snapshot=replace(comp_btc.v3_snapshot, reason_codes=("QA_SYNTHETIC_UNTRUSTED_MARKER",)),
    )
    with pytest.raises(ValueError, match="UNTRUSTED_V3_REASON_CODE"):
        build_v3_shadow_telemetry_record(inp_btc, comparison=untrusted_v3_reason)

    untrusted_div = replace(comp_btc, divergence_codes=("QA_SYNTHETIC_UNTRUSTED_MARKER",))
    with pytest.raises(ValueError, match="UNTRUSTED_DIVERGENCE_CODE"):
        build_v3_shadow_telemetry_record(inp_btc, comparison=untrusted_div)

    # Counterexample 3: Flipped admission_parity flag inconsistent with compared admission sets.
    flipped_parity = replace(comp_btc, admission_parity=not comp_btc.admission_parity)
    with pytest.raises(ValueError, match="INCONSISTENT_ADMISSION_PARITY"):
        build_v3_shadow_telemetry_record(inp_btc, comparison=flipped_parity)

    # Also reject tampered v2_only / v3_only / eligible strategy tuples on comparison.
    tampered_v2_only = replace(comp_btc, v2_only_strategy_ids=("SWEEP_RECLAIM_SHADOW_V1",))
    with pytest.raises(ValueError, match="INCONSISTENT_V2_ONLY_STRATEGIES"):
        build_v3_shadow_telemetry_record(inp_btc, comparison=tampered_v2_only)

    tampered_v3_elig = replace(comp_btc, v3_eligible_strategy_ids=())
    with pytest.raises(ValueError, match="COMPARISON_V3_ELIGIBLE_MISMATCH"):
        build_v3_shadow_telemetry_record(inp_btc, comparison=tampered_v3_elig)

    # Canonical router certification: structurally valid comparison from different market data
    # (or different liquidity_mode) for the same (BTCUSDT, cycle_ms) is rejected fail-closed.
    down_cache = RollingCache(_private_root(tmp_path, "l3f01_down"), "RESEARCH_OFFLINE", create=True)
    down_cache.ingest(_trend_write_bars(symbol="BTCUSDT", frame="1d", count=64, end_ms=end_ms, direction=-1))
    down_cache.ingest(_trend_write_bars(symbol="BTCUSDT", frame="4h", count=90, end_ms=end_ms, direction=-1))
    inp_btc_down = _eval_input_from_cache(down_cache, symbol="BTCUSDT", end_ms=end_ms, count_1d=64, count_4h=90)
    comp_btc_down = compare_v2_v3(inp_btc_down)
    with pytest.raises(ValueError, match="COMPARISON_NOT_CERTIFIED_FOR_INPUTS"):
        build_v3_shadow_telemetry_record(inp_btc, comparison=comp_btc_down)

    comp_btc_stage2a = compare_v2_v3(inp_btc, liquidity_mode=LiquidityModeV3.STAGE2A_HISTORICAL_NO_L2)
    with pytest.raises(ValueError, match="COMPARISON_NOT_CERTIFIED_FOR_INPUTS"):
        build_v3_shadow_telemetry_record(
            inp_btc,
            comparison=comp_btc_stage2a,
            liquidity_mode=LiquidityModeV3.LIVE_L2_STRICT,
        )
    rec_stage2a_cert = build_v3_shadow_telemetry_record(
        inp_btc,
        comparison=comp_btc_stage2a,
        liquidity_mode=LiquidityModeV3.STAGE2A_HISTORICAL_NO_L2,
    )
    assert rec_stage2a_cert.liquidity_mode == LiquidityModeV3.STAGE2A_HISTORICAL_NO_L2.value

    # Direct V3ShadowTelemetryRecord constructor / replace() cannot bypass allowlists or derived invariants.
    with pytest.raises(ValueError, match="UNTRUSTED_V2_REASON_CODE"):
        replace(rec_direct, v2_reason="QA_SYNTHETIC_UNTRUSTED_MARKER", record_sha256="")
    with pytest.raises(ValueError, match="INCONSISTENT_ADMISSION_PARITY"):
        replace(rec_direct, admission_parity=not rec_direct.admission_parity, record_sha256="")
    with pytest.raises(ValueError, match="INCONSISTENT_STATE_DIFF"):
        replace(rec_direct, state_diff="TAMPERED_STATE_DIFF", record_sha256="")
    with pytest.raises(ValueError, match="UNTRUSTED_V3_REASON_CODE"):
        replace(rec_direct, v3_reason_codes=("QA_SYNTHETIC_UNTRUSTED_MARKER",), record_sha256="")


def test_shadow_telemetry_module_pure_stdlib_and_zero_io_ast() -> None:
    """Verify regime_v3_shadow_telemetry.py is pure stdlib + internal quant_core with zero I/O or floats."""
    mod_path = REPO_ROOT / "packages/quant_core/src/quant_core/regime_v3_shadow_telemetry.py"
    tree = ast.parse(mod_path.read_text(encoding="utf-8"), filename=str(mod_path))
    stdlib = frozenset(sys.stdlib_module_names) | {"__future__"}
    forbidden_io = {
        "os",
        "sys",
        "pathlib",
        "sqlite3",
        "time",
        "datetime",
        "socket",
        "http",
        "urllib",
        "subprocess",
        "shutil",
        "tempfile",
        "io",
        "logging",
    }
    forbidden_internal = {"engine_v1", "strategy_v1", "risk_v1", "model", "quant_agent_bridge", "quant_research", "quant_transport"}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top in stdlib
                assert top not in forbidden_io
                assert top not in forbidden_internal
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                top = node.module.split(".")[0]
                assert top in stdlib
                assert top not in forbidden_io
                assert top not in forbidden_internal
            else:
                assert node.level == 1
                assert node.module is not None
                assert node.module not in forbidden_internal
        assert not (isinstance(node, ast.Constant) and isinstance(node.value, float)), (
            f"Binary float literal forbidden in regime_v3_shadow_telemetry.py: {node.value!r}"
        )
