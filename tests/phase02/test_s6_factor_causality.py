"""F02 Causality, warm-up boundaries, EMA/ATR suffix drift, and mirror symmetry tests."""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext

import pytest

from quant_core.market_context import (
    FundingPoint,
    OiPoint,
    build_market_context,
    compute_rolling_vp,
    vp_bin_width,
)
from quant_core.market_context.contracts import DAY_MS, FRAMES_MS, HOUR_MS, canonical_json
from quant_core.market_context.primitives import atr14_series, ema
from quant_core.market_context.structure import classify_4h_regime

NOW = 1_000 * DAY_MS
SYMBOL = "BTCUSDT"
TICK = Decimal("0.01")
SOURCE_SHA = "b" * 64
CERT_SHA = "c" * 64
MIRROR_2M = Decimal(1000)


@dataclass(frozen=True, slots=True)
class Bar:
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
) -> Bar:
    width = FRAMES_MS[frame]
    return Bar(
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


def make_series(frame: str, count: int, end_ms: int = NOW, **kwargs) -> tuple[Bar, ...]:
    width = FRAMES_MS[frame]
    return tuple(
        make_bar(frame, end_ms - (count - idx - 1) * width, **kwargs) for idx in range(count)
    )


def make_full_fixture(end_ms: int = NOW, *, trend: bool = True) -> dict[str, tuple[Bar, ...]]:
    day_end = (end_ms // FRAMES_MS["1d"]) * FRAMES_MS["1d"]
    h4_end = (end_ms // FRAMES_MS["4h"]) * FRAMES_MS["4h"]
    h1_end = (end_ms // FRAMES_MS["1h"]) * FRAMES_MS["1h"]
    m15_end = (end_ms // FRAMES_MS["15m"]) * FRAMES_MS["15m"]

    day = make_series("1d", 45, end_ms=day_end, low=105, high=125, close=115)
    if trend:
        day = tuple(
            make_bar("1d", b.close_ms, 82 + 3 * i, 102 + 3 * i, 92 + 3 * i)
            for i, b in enumerate(day)
        )
    h4 = tuple(
        make_bar(
            "4h",
            b.close_ms,
            102 - (4 if i % 12 == 8 else 0),
            128 + (5 if i % 12 == 4 else 0),
            112,
        )
        for i, b in enumerate(make_series("4h", 90, end_ms=h4_end))
    )
    h1 = list(make_series("1h", 168, end_ms=h1_end, low=100, high=118, close=111))
    for idx, val in ((-16, "95.5"), (-8, "95")):
        h1[idx] = replace(h1[idx], low=Decimal(val))
    h1[-1] = make_bar("1h", h1_end, 93, 117, 113, opened=112, volume=140, taker=100)
    m15 = make_series("15m", 96, end_ms=m15_end, low=100, high=118, close=111)
    m5 = list(make_series("5m", 4032, end_ms=end_ms))
    for i, b in enumerate(m5):
        if h1_end - HOUR_MS < b.close_ms <= h1_end:
            sub_idx = (b.open_ms - (h1_end - HOUR_MS)) // FRAMES_MS["5m"]
            m5[i] = make_bar(
                "5m",
                b.close_ms,
                93 if sub_idx == 2 else 99,
                117,
                113,
                volume=100,
                taker=80 if sub_idx % 2 == 0 else 60,
            )
        else:
            # Exact rational ratios (terminating base-10 decimals) for mirror equality
            m5[i] = replace(b, volume=Decimal(100), taker_buy_volume=Decimal(25 + (i % 5) * 10))
    return {"1d": day, "4h": h4, "1h": tuple(h1), "15m": m15, "5m": tuple(m5)}


def make_oi_series(hour_ms: int, lag_ms: int, *, avail_offset: int = 0) -> tuple[OiPoint, ...]:
    step = FRAMES_MS["5m"]
    end_ms = hour_ms - lag_ms
    start_ms = end_ms - HOUR_MS
    return tuple(
        OiPoint(
            symbol=SYMBOL,
            event_ms=start_ms + k * step,
            available_ms=start_ms + k * step + lag_ms + avail_offset,
            receipt_ms=start_ms + k * step + lag_ms + avail_offset,
            quantity=Decimal(1000) + Decimal(k * 5),
            notional=Decimal(100_000),
            unit="BASE",
            base_asset="BTC",
            base_per_contract=None,
            unit_evidence_sha=CERT_SHA,
            unit_available_ms=start_ms,
        )
        for k in range(13)
    )


def mirror_bar(bar: Bar) -> Bar:
    return replace(
        bar,
        open=MIRROR_2M - bar.open,
        close=MIRROR_2M - bar.close,
        low=MIRROR_2M - bar.high,
        high=MIRROR_2M - bar.low,
        taker_buy_volume=None
        if bar.taker_buy_volume is None
        else bar.volume - bar.taker_buy_volume,
    )


def test_f02_prefix_truncation_future_mutation_and_late_receipt_invariance():
    base_bars = make_full_fixture(end_ms=NOW)
    oi_valid = make_oi_series(NOW, 300_000)
    funding_valid = (
        FundingPoint(SYMBOL, NOW - 8 * HOUR_MS, NOW - 8 * HOUR_MS, NOW - 8 * HOUR_MS, Decimal("0.0001")),
        FundingPoint(SYMBOL, NOW, NOW, NOW, Decimal("0.0002")),
    )

    # Prefix strictly truncated at T = NOW
    prefix_ctx = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=base_bars,
        issues={},
        tick=TICK,
        oi=oi_valid,
        funding=funding_valid,
    )

    # Append future bars (close_ms and available_ms > NOW), future OI, future funding
    future_bars = {
        frame: (
            *rows,
            make_bar(
                frame,
                rows[-1].close_ms + FRAMES_MS[frame],
                low=50,
                high=500,
                close=400,
                volume=99999,
                taker=99999,
                available_ms=rows[-1].close_ms + FRAMES_MS[frame],
            ),
        )
        for frame, rows in base_bars.items()
    }
    future_oi = (
        *oi_valid,
        OiPoint(
            symbol=SYMBOL,
            event_ms=NOW,
            available_ms=NOW + 1,
            receipt_ms=NOW + 1,
            quantity=Decimal(999_999),
            unit="BASE",
            base_asset="BTC",
            unit_evidence_sha=CERT_SHA,
            unit_available_ms=NOW,
        ),
    )
    future_funding = (
        *funding_valid,
        FundingPoint(SYMBOL, NOW + 8 * HOUR_MS, NOW + 8 * HOUR_MS, NOW + 8 * HOUR_MS, Decimal("0.99")),
    )

    full_ctx = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=future_bars,
        issues={},
        tick=TICK,
        oi=future_oi,
        funding=future_funding,
    )
    assert canonical_json(full_ctx) == canonical_json(prefix_ctx)

    # Mutate future observations wildly -> still byte-identical!
    mutated_future_bars = {
        frame: (
            *rows[:-1],
            replace(rows[-1], high=Decimal(900), close=Decimal(850), volume=Decimal(1)),
        )
        for frame, rows in future_bars.items()
    }
    mutated_funding = (
        *funding_valid,
        FundingPoint(SYMBOL, NOW + 8 * HOUR_MS, NOW + 8 * HOUR_MS, NOW + 8 * HOUR_MS, Decimal("-0.5")),
    )
    mutated_ctx = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=mutated_future_bars,
        issues={},
        tick=TICK,
        oi=future_oi,
        funding=mutated_funding,
    )
    assert canonical_json(mutated_ctx) == canonical_json(prefix_ctx)

    # Exact availability boundary: available_ms == T included, available_ms == T + 1 excluded
    late_m5 = (*base_bars["5m"][:-1], replace(base_bars["5m"][-1], available_ms=NOW + 1))
    ctx_late = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars={**base_bars, "5m": late_m5},
        issues={},
        tick=TICK,
    )
    assert ctx_late["candle_completeness"]["5m"]["observed"] == 0
    assert ctx_late["features"]["vp7"]["status"] == "DATA_GAP"
    assert ctx_late["features"]["compression"]["status"] == "DATA_GAP"

    # Delayed older event (backfill): older bar has available_ms == NOW + 5000, T = NOW + 5000
    # Proves non-monotonic available_ms works without bisect bug and propagates available_ms = T
    t_backfill = NOW + 5000
    backfilled_m5 = (
        *base_bars["5m"][:100],
        replace(base_bars["5m"][100], available_ms=t_backfill),
        *base_bars["5m"][101:],
    )
    ctx_bf = build_market_context(
        symbol=SYMBOL,
        namespace="LIVE_PUBLIC",
        basis="DURABLE_PUBLICATION",
        as_of_ms=t_backfill,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=2,
        bars={**base_bars, "5m": backfilled_m5},
        issues={},
        tick=TICK,
    )
    assert ctx_bf["candle_completeness"]["5m"]["observed"] == 4032
    assert ctx_bf["features"]["vp14"]["status"] == "OK"
    assert ctx_bf["features"]["vp14"]["available_ms"] == t_backfill
    assert ctx_bf["available_at_ms"] == t_backfill
    # vp7 (trailing 2016 bars) does NOT contain index 100, so its available_ms stays NOW!
    assert ctx_bf["features"]["vp7"]["available_ms"] == NOW

    # Late funding receipt at T + 1 is excluded at T
    late_receipt_funding = (
        FundingPoint(SYMBOL, NOW - 8 * HOUR_MS, NOW - 8 * HOUR_MS, NOW - 8 * HOUR_MS, Decimal("0.0001")),
        FundingPoint(SYMBOL, NOW, NOW, NOW + 1, Decimal("0.0009")),
    )
    ctx_late_fund = build_market_context(
        symbol=SYMBOL,
        namespace="LIVE_PUBLIC",
        basis="DURABLE_PUBLICATION",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=base_bars,
        issues={},
        tick=TICK,
        funding=late_receipt_funding,
    )
    assert ctx_late_fund["features"]["funding"]["status"] == "OK"
    assert ctx_late_fund["features"]["funding"]["values"]["rate"] == "0.0001"
    assert ctx_late_fund["features"]["funding"]["event_ms"] == NOW - 8 * HOUR_MS


@pytest.mark.parametrize(
    ("frame", "feature", "n"),
    [
        ("1d", "regime", 45),
        ("4h", "regime", 90),
        ("1h", "pools", 168),
        ("5m", "activity", 12),
        ("5m", "compression", 336),
        ("5m", "vp7", 2016),
        ("5m", "vp14", 4032),
    ],
)
def test_f02_warmup_boundaries_n_minus_1_n_n_plus_1(frame, feature, n):
    base_bars = make_full_fixture(end_ms=NOW)
    # Prepend one extra older bar for N+1
    oldest = base_bars[frame][0]
    older_bar = make_bar(frame, oldest.open_ms, low=98, high=103, close=100, volume=100, taker=50)
    extended = (older_bar, *base_bars[frame])

    # N-1 -> FEATURE_WARMUP
    bars_nm1 = {**base_bars, frame: base_bars[frame][-(n - 1) :]}
    ctx_nm1 = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=bars_nm1,
        issues={},
        tick=TICK,
    )
    assert ctx_nm1["features"][feature]["status"] == "FEATURE_WARMUP"
    assert ctx_nm1["features"][feature]["reason"] == f"FEATURE_WARMUP:{frame}"

    # N -> OK
    bars_n = {**base_bars, frame: base_bars[frame][-n:]}
    ctx_n = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=bars_n,
        issues={},
        tick=TICK,
    )
    assert ctx_n["features"][feature]["status"] == "OK"

    # N+1 -> OK and byte-identical feature output to N (bounded suffix!)
    bars_np1 = {**base_bars, frame: extended[-(n + 1) :]}
    ctx_np1 = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=bars_np1,
        issues={},
        tick=TICK,
    )
    assert ctx_np1["features"][feature]["status"] == "OK"
    assert canonical_json(ctx_np1["features"][feature]) == canonical_json(
        ctx_n["features"][feature]
    )


def test_f02_internal_gap_precedes_warmup_and_short_lookback_survives():
    base_bars = make_full_fixture(end_ms=NOW)
    # Adapter passes 500 contiguous suffix bars with long-window DATA_GAP:5m issue
    short_m5 = base_bars["5m"][-500:]
    ctx = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars={**base_bars, "5m": short_m5},
        issues={"5m": "DATA_GAP:5m"},
        tick=TICK,
    )
    assert ctx["candle_completeness"]["5m"]["observed"] == 500
    assert ctx["candle_completeness"]["5m"]["reason"] == "DATA_GAP:5m"
    # Shorter windows survive!
    assert ctx["features"]["activity"]["status"] == "OK"
    assert ctx["features"]["flow"]["status"] == "OK"
    assert ctx["features"]["compression"]["status"] == "OK"
    # Longer windows touching the hole report DATA_GAP (NOT FEATURE_WARMUP)!
    assert ctx["features"]["vp7"]["status"] == "DATA_GAP"
    assert ctx["features"]["vp7"]["reason"] == "DATA_GAP:5m"
    assert ctx["features"]["vp14"]["status"] == "DATA_GAP"
    assert ctx["features"]["vp14"]["reason"] == "DATA_GAP:5m"


def test_f02_ema_atr_warmup_suffix_drift_report():
    # Deterministic 600-bar 4h series with regime-like trend + oscillation
    total_bars = 600
    bars_600 = tuple(
        make_bar(
            "4h",
            NOW - (total_bars - idx - 1) * FRAMES_MS["4h"],
            low=Decimal(100) + Decimal(idx) / Decimal(4) - Decimal(3 + (idx % 5)),
            high=Decimal(100) + Decimal(idx) / Decimal(4) + Decimal(4 + (idx % 7)),
            close=Decimal(100) + Decimal(idx) / Decimal(4) + Decimal((idx % 5) - 2),
        )
        for idx in range(total_bars)
    )
    full_closes = [b.close for b in bars_600]
    full_ema10 = ema(full_closes, 10)[-1]
    full_ema20 = ema(full_closes, 20)[-1]
    full_atr14 = atr14_series(bars_600)[-1]
    full_reg = classify_4h_regime(bars_600)

    drift_rows: list[dict[str, object]] = []
    for suffix_len in (32, 90, 168, 336):
        sub = bars_600[-suffix_len:]
        closes = [b.close for b in sub]
        e10 = ema(closes, 10)[-1]
        e20 = ema(closes, 20)[-1]
        a14 = atr14_series(sub)[-1]
        reg = classify_4h_regime(sub) if suffix_len >= 90 else "BELOW_90_WARMUP"

        def rel(val: Decimal, ref: Decimal) -> Decimal | None:
            return None if ref == 0 else abs(val - ref) / abs(ref)

        drift_rows.append(
            {
                "suffix": suffix_len,
                "ema10_abs": abs(e10 - full_ema10),
                "ema10_rel": rel(e10, full_ema10),
                "ema20_abs": abs(e20 - full_ema20),
                "ema20_rel": rel(e20, full_ema20),
                "atr14_abs": abs(a14 - full_atr14),
                "atr14_rel": rel(a14, full_atr14),
                "regime_flip": (reg != full_reg) if suffix_len >= 90 else None,
            }
        )

    # Drift strictly decreases as suffix grows from 32 -> 90 -> 168 -> 336
    assert drift_rows[0]["ema20_abs"] > drift_rows[1]["ema20_abs"] > drift_rows[2]["ema20_abs"]
    assert drift_rows[2]["ema20_abs"] >= drift_rows[3]["ema20_abs"]
    assert drift_rows[0]["atr14_abs"] > drift_rows[1]["atr14_abs"] > drift_rows[2]["atr14_abs"]
    # Identical canonical suffix ALWAYS yields bit-identical outputs
    assert ema([b.close for b in bars_600[-90:]], 20)[-1] == ema(
        [b.close for b in bars_600[-90:]], 20
    )[-1]


def test_f02_exact_price_flow_mirror_symmetry_harness():
    base_bars = make_full_fixture(end_ms=NOW, trend=True)
    # Check 2M is divisible by VP bin width
    atr4 = atr14_series(base_bars["4h"])[-1]
    width_dec = vp_bin_width(atr4, TICK)
    assert MIRROR_2M % width_dec == 0

    mirrored_bars = {
        frame: tuple(mirror_bar(b) for b in rows) for frame, rows in base_bars.items()
    }
    oi_lag5 = make_oi_series(NOW, 300_000)
    oi_lag15 = make_oi_series(NOW, 900_000)
    # Combine unique timestamps in increasing event order
    oi_by_ts = {pt.event_ms: pt for pt in (*oi_lag15, *oi_lag5)}
    oi_combined = tuple(oi_by_ts[k] for k in sorted(oi_by_ts))
    funding = (FundingPoint(SYMBOL, NOW - HOUR_MS, NOW - HOUR_MS, NOW - HOUR_MS, Decimal("0.0001")),)

    ctx = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=base_bars,
        issues={},
        tick=TICK,
        oi=oi_combined,
        funding=funding,
    )
    mir = build_market_context(
        symbol=SYMBOL,
        namespace="RESEARCH_OFFLINE",
        basis="ARCHIVE_FINAL_BAR",
        as_of_ms=NOW,
        end_ms=NOW,
        source_sha=SOURCE_SHA,
        generation=1,
        bars=mirrored_bars,
        issues={},
        tick=TICK,
        oi=oi_combined,
        funding=funding,
    )

    assert ctx["context_status"] == mir["context_status"] == "OK"

    # 1. Regime swaps UP <-> DOWN
    swap_state = {"UP": "DOWN", "DOWN": "UP", "RANGE": "RANGE", "TRANSITION": "TRANSITION"}
    d1, h4 = (part.split("_", 1)[1] for part in ctx["features"]["regime"]["values"]["regime_1d_4h"].split("|"))
    assert mir["features"]["regime"]["values"]["regime_1d_4h"] == f"1D_{swap_state[d1]}|4H_{swap_state[h4]}"

    # 2. VP7 & VP14 mirror symmetry
    pos_swap = {
        "ABOVE_VAH": "BELOW_VAL",
        "BELOW_VAL": "ABOVE_VAH",
        "UPPER_VA": "LOWER_VA",
        "LOWER_VA": "UPPER_VA",
        "AT_POC": "AT_POC",
    }
    for vp_key in ("vp7", "vp14"):
        v0 = ctx["features"][vp_key]["values"]
        v1 = mir["features"][vp_key]["values"]
        with localcontext(Context(prec=40, rounding=ROUND_HALF_EVEN)):
            assert Decimal(v1["poc"]) == MIRROR_2M - Decimal(v0["poc"])
            assert Decimal(v1["val"]) == MIRROR_2M - Decimal(v0["vah"])
            assert Decimal(v1["vah"]) == MIRROR_2M - Decimal(v0["val"])
            assert Decimal(v1["vwap"]) == MIRROR_2M - Decimal(v0["vwap"])
        assert v1["total_volume"] == v0["total_volume"]
        assert v1["bin_count"] == v0["bin_count"]
        assert v1["vp_position"] == pos_swap[v0["vp_position"]]

    # 3. Pools swap BUY_SIDE <-> SELL_SIDE and EQH <-> EQL, preserve distance_atr
    kind_swap = {"EQH": "EQL", "EQL": "EQH", "SWING_PIVOT": "SWING_PIVOT"}
    p0 = ctx["features"]["pools"]["values"]
    p1 = mir["features"]["pools"]["values"]
    assert len(p0["nearest_buy_side"]) == len(p1["nearest_sell_side"])
    assert len(p0["nearest_sell_side"]) == len(p1["nearest_buy_side"])
    mir_close = mirrored_bars["1h"][-1].close
    for orig_list, mir_list in (
        (p0["nearest_buy_side"], p1["nearest_sell_side"]),
        (p0["nearest_sell_side"], p1["nearest_buy_side"]),
    ):
        for item0, item1 in zip(orig_list, mir_list, strict=True):
            assert item1["frame"] == item0["frame"]
            assert item1["pool_kind"] == kind_swap[item0["pool_kind"]]
            assert Decimal(item1["level_price"]) == MIRROR_2M - Decimal(item0["level_price"])
            assert item1["touch_count"] == item0["touch_count"]
            assert Decimal(item1["distance_atr"]) == Decimal(item0["distance_atr"])
            with localcontext(Context(prec=40, rounding=ROUND_HALF_EVEN)):
                expected_bps = (
                    abs(Decimal(item1["level_price"]) - mir_close) * Decimal(10_000) / mir_close
                )
            assert Decimal(item1["distance_bps"]) == expected_bps

    # 4. Flow swaps LONG <-> SHORT, negates signed ratios, preserves absorption & divergence
    f0 = ctx["features"]["flow"]["values"]
    f1 = mir["features"]["flow"]["values"]
    with localcontext(Context(prec=40, rounding=ROUND_HALF_EVEN)):
        assert Decimal(f1["cvd_24h_ratio"]) == -Decimal(f0["cvd_24h_ratio"])
        assert Decimal(f1["latest_1h_delta_ratio"]) == -Decimal(f0["latest_1h_delta_ratio"])
    assert (f0["latest_1h_sfp_side"], f1["latest_1h_sfp_side"]) == ("LONG", "SHORT")
    assert f0["latest_1h_sfp_status"] == f1["latest_1h_sfp_status"] == "SFP_CONFIRMED"
    assert Decimal(f1["latest_1h_absorption_ratio"]) == Decimal(f0["latest_1h_absorption_ratio"])
    assert Decimal(f1["latest_1h_cvd_divergence_D"]) == Decimal(f0["latest_1h_cvd_divergence_D"])

    # 5. Activity: signed opposite, absolute identical
    a0 = ctx["features"]["activity"]["values"]
    a1 = mir["features"]["activity"]["values"]
    with localcontext(Context(prec=40, rounding=ROUND_HALF_EVEN)):
        assert Decimal(a1["signed"]) == -Decimal(a0["signed"])
    assert Decimal(a1["absolute"]) == Decimal(a0["absolute"])

    # 6. Compression: variance & z invariant
    c0 = ctx["features"]["compression"]["values"]
    c1 = mir["features"]["compression"]["values"]
    assert Decimal(c1["variance"]) == Decimal(c0["variance"])
    assert Decimal(c1["z"]) == Decimal(c0["z"])

    # 7. OI masks: completely invariant
    assert canonical_json(ctx["features"]["oi"]) == canonical_json(mir["features"]["oi"])

    # 8. Raw VP mirror on exact bin-edge ambiguous fixture
    edge_bar = make_bar("5m", NOW, 100, 100, 100, volume=10, taker=5)
    r0 = compute_rolling_vp((edge_bar,), Decimal(5), TICK)
    r1 = compute_rolling_vp((mirror_bar(edge_bar),), Decimal(5), TICK)
    assert r0.status == r1.status == "POC_AMBIGUOUS"
    with localcontext(Context(prec=40, rounding=ROUND_HALF_EVEN)):
        assert r1.vwap == MIRROR_2M - r0.vwap
