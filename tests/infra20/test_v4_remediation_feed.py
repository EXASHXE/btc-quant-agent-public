"""QA Remediation Regression Suite for Feed Parity Findings F6, F10, and F11.

Strictly offline (zero external network requests, zero sealed data reads):
  - F6 (P1): Causal replay acquisition cutoff (fetched_ms <= as_of_ms) + P1-R1 legacy drop intact.
  - F10 (P2): Reject impossible taker volume identities (INVALID_TAKER_VOLUME_IDENTITY) before
    cache write or evaluation, allowing only documented venue rounding tolerance.
  - F11 (P2): Exact 0.0 float64 parity for 5m->1h gk_5m / rv_5m / up_rv_5m / dn_rv_5m against
    the studio/panel float64 formula, lossless ABI-V4 fixed-point formatting, and SQLite round-trip.
"""

from __future__ import annotations

import json
import math
import random
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from quant_api.exogenous_feed import (
    DEFILLAMA_STABLECOIN_URL,
    EXOGENOUS_SCHEMA_VERSION,
    FARSIDE_BTC_ETF_URL,
    YAHOO_CHART_BASE_URL,
    _empty_cache_doc,
)
from quant_api.market_feed_v2 import (
    FIVE_MIN_MS,
    ONE_HOUR_MS,
    TAKER_VOLUME_REL_TOL,
    HourlyFeatureCacheV2,
    MarketFeedV2,
    S2UnavailableError,
    _float_to_abi_decimal,
    build_s2_snapshot_from_cache,
    compute_hourly_gk_variance,
    compute_hourly_rv_semivariance,
    parse_binance_kline_row,
    validate_taker_volume_identity,
)

from quant_core.execution_kernel.filters import build_offline_exchange_info_fixtures
from quant_core.plugins.sp2_portfolio_core import EPS, compute_gk_from_ohlc
from quant_core.plugins.sp2_portfolio_plugin import _extract_bar_features
from quant_core.portfolio_v2 import HourlyFeatureBarV2, S2SnapshotV2
from quant_core.strategy_v2 import (
    DECIMAL_STR_RE,
    format_canonical_decimal,
    parse_strict_decimal,
)
from quant_transport.clock import Sample
from quant_transport.routes import INSTRUMENTS, INTERVALS, KLINES, PREMIUM_KLINES, TIME

DEV_ANCHOR_MS = 1_767_225_600_000  # 2026-01-01T00:00:00Z (strictly inside DEV)
DEV_SLOT_MS = DEV_ANCHOR_MS + 1600 * ONE_HOUR_MS  # 2026-03-08T16:00:00Z


@dataclass
class _FakeClock:
    wall_ms: int
    mono_ms: int = 20_000_000

    def now(self) -> int:
        return self.wall_ms

    def sample(self) -> Sample:
        s = Sample(self.wall_ms, self.mono_ms)
        self.wall_ms += 2
        self.mono_ms += 2
        return s


def _kahan_sum_ref(xs: list[float]) -> float:
    """Reference Kahan summation matching pandas groupby().sum() in build_ref_panel_v2.py."""
    total = 0.0
    comp = 0.0
    for x in xs:
        y = x - comp
        t = total + y
        comp = (t - total) - y
        total = t
    return total


def _panel_float64_reference(
    bars_13: list[dict[str, Decimal | int]],
) -> tuple[float, float, float, float]:
    """Independent reference implementation of studio_ref_panel_v2 (build_ref_panel_v2.py)."""
    gk_co = 2.0 * math.log(2.0) - 1.0
    prev_c = float(bars_13[0]["close"])
    rv_xs: list[float] = []
    up_xs: list[float] = []
    dn_xs: list[float] = []
    gk_xs: list[float] = []
    for bar in bars_13[1:]:
        o5 = float(bar["open"])
        h5 = float(bar["high"])
        l5 = float(bar["low"])
        c5 = float(bar["close"])
        r5 = math.log(max(c5, EPS)) - math.log(max(prev_c, EPS))
        rv5 = r5 * r5
        rv_xs.append(rv5)
        up_xs.append(rv5 if r5 > 0.0 else 0.0)
        dn_xs.append(rv5 if r5 < 0.0 else 0.0)
        hl5 = math.log(max(h5, EPS) / max(l5, EPS))
        co5 = math.log(max(c5, EPS) / max(o5, EPS))
        gk_xs.append(max(0.5 * hl5 * hl5 - gk_co * co5 * co5, 0.0))
        prev_c = c5
    return (
        _kahan_sum_ref(gk_xs),
        _kahan_sum_ref(rv_xs),
        _kahan_sum_ref(up_xs),
        _kahan_sum_ref(dn_xs),
    )


# ----------------------------------------------------------------------
# F6 (P1): Causal Replay Acquisition Cutoff (fetched_ms <= as_of_ms)
# ----------------------------------------------------------------------


def test_f6_late_acquired_s2_point_excluded_at_cutoff_and_admitted_at_fetched_ms() -> None:
    """Exact Astra F6 witness: available_ms < cutoff < fetched_ms excluded at cutoff, admitted at fetched_ms."""
    cutoff = DEV_SLOT_MS
    late_fetch = cutoff + ONE_HOUR_MS
    pt = {
        "observation_date": "2026-03-07",
        "value": "512.75",
        "available_ms": cutoff - 1,
        "fetched_ms": late_fetch,
    }
    doc = _empty_cache_doc()
    doc["updated_ms"] = late_fetch
    doc["series"]["qqq"] = [pt]

    # At cutoff (< fetched_ms): MUST NOT expose the late-acquired point!
    snap_at_cutoff, st_at_cutoff = build_s2_snapshot_from_cache(doc, as_of_ms=cutoff)
    assert snap_at_cutoff.latest_fresh("qqq", cutoff) is None
    assert snap_at_cutoff.series["qqq"] == ()
    assert st_at_cutoff["series_status"]["qqq"] == "UNAVAILABLE"
    assert st_at_cutoff["dropped_future_counts"]["qqq"] == 1
    assert st_at_cutoff["dropped_future_acquisition_counts"]["qqq"] == 1
    assert st_at_cutoff["dropped_unverified_counts"]["qqq"] == 0

    # 1ms before fetched_ms: still strictly excluded!
    snap_before, st_before = build_s2_snapshot_from_cache(doc, as_of_ms=late_fetch - 1)
    assert snap_before.latest_fresh("qqq", late_fetch - 1) is None
    assert st_before["dropped_future_acquisition_counts"]["qqq"] == 1

    # Exactly at as_of_ms == fetched_ms: admitted cleanly and valid under S2SnapshotV2!
    snap_at_fetch, st_at_fetch = build_s2_snapshot_from_cache(doc, as_of_ms=late_fetch)
    admitted = snap_at_fetch.latest_fresh("qqq", late_fetch)
    assert admitted is not None
    assert admitted.value == Decimal("512.75")
    assert admitted.available_ms == cutoff - 1
    assert admitted.fetched_ms == late_fetch
    assert st_at_fetch["series_status"]["qqq"] == "AVAILABLE"
    assert st_at_fetch["dropped_future_acquisition_counts"]["qqq"] == 0
    # Payload round-trip passes S2SnapshotV2 contract cleanly.
    restored = S2SnapshotV2.from_context_payload(snap_at_fetch.to_context_payload())
    assert restored == snap_at_fetch


def test_f6_prior_acquired_point_preserved_while_late_acquired_point_filtered_and_p1_r1_intact(
    tmp_path: Path,
) -> None:
    cutoff = DEV_SLOT_MS
    late_fetch = cutoff + ONE_HOUR_MS

    doc = {
        "schema_version": EXOGENOUS_SCHEMA_VERSION,
        "updated_ms": late_fetch,
        "series": {
            "qqq": [
                # Acquired BEFORE cutoff -> visible at cutoff
                {
                    "observation_date": "2026-03-06",
                    "value": "500.00",
                    "available_ms": cutoff - 24 * ONE_HOUR_MS,
                    "fetched_ms": cutoff - 23 * ONE_HOUR_MS,
                },
                # Available BEFORE cutoff, acquired 1h AFTER cutoff -> hidden at cutoff, visible at late_fetch
                {
                    "observation_date": "2026-03-07",
                    "value": "520.00",
                    "available_ms": cutoff - 1,
                    "fetched_ms": late_fetch,
                },
            ],
            "stablecoin_supply": [
                # Legacy missing fetched_ms (P1-R1 must stay fail-closed!)
                {
                    "observation_date": "2026-03-07",
                    "value": "210000000000",
                    "available_ms": cutoff - 2 * ONE_HOUR_MS,
                }
            ],
            "btc_etf_net_flow_musd": [
                # Valid pre-cutoff acquisition
                {
                    "observation_date": "2026-03-06",
                    "value": "115.2",
                    "available_ms": cutoff - 12 * ONE_HOUR_MS,
                    "fetched_ms": cutoff - 10 * ONE_HOUR_MS,
                }
            ],
        },
        "source_status": {},
    }

    snap_cutoff, st_cutoff = build_s2_snapshot_from_cache(doc, as_of_ms=cutoff)
    qqq_pt = snap_cutoff.latest_fresh("qqq", cutoff)
    assert qqq_pt is not None and qqq_pt.value == Decimal("500.00")
    assert st_cutoff["dropped_future_acquisition_counts"]["qqq"] == 1
    assert snap_cutoff.latest_fresh("stablecoin_supply", cutoff) is None
    assert st_cutoff["dropped_unverified_counts"]["stablecoin_supply"] == 1
    assert snap_cutoff.latest_fresh("btc_etf_net_flow_musd", cutoff) is not None

    snap_after, st_after = build_s2_snapshot_from_cache(doc, as_of_ms=late_fetch)
    qqq_after = snap_after.latest_fresh("qqq", late_fetch)
    assert qqq_after is not None and qqq_after.value == Decimal("520.00")
    assert st_after["dropped_future_acquisition_counts"]["qqq"] == 0
    assert st_after["dropped_unverified_counts"]["stablecoin_supply"] == 1

    # Also verify end-to-end through MarketFeedV2.load_s2_snapshot with strict_s2=True
    cache_path = tmp_path / "exogenous" / "s2_cache.json"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    only_late_doc = _empty_cache_doc()
    only_late_doc["updated_ms"] = late_fetch
    for key in ("qqq", "stablecoin_supply", "btc_etf_net_flow_musd"):
        only_late_doc["series"][key] = [
            {
                "observation_date": "2026-03-07",
                "value": "100",
                "available_ms": cutoff - 1,
                "fetched_ms": late_fetch,
            }
        ]
    cache_path.write_text(json.dumps(only_late_doc), encoding="utf-8")

    clock = _FakeClock(wall_ms=late_fetch)
    feed = MarketFeedV2(
        state_root=tmp_path,
        symbols=("BTCUSDT",),
        warmup_hours=2,
        strict_s2=True,
        exogenous_cache_path=cache_path,
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={})),
        clock=clock.now,
        sampler=clock.sample,
        sleep=lambda _: None,
    )
    with feed.client:
        with pytest.raises(S2UnavailableError, match="S2_REQUIRED_SERIES_UNAVAILABLE"):
            feed.load_s2_snapshot(cutoff, refresh_if_due=False)
        snap_ok, st_ok = feed.load_s2_snapshot(late_fetch, refresh_if_due=False)
        assert st_ok["all_required_fresh"] is True
        assert snap_ok.latest_fresh("qqq", late_fetch) is not None


def test_f6_inline_refresh_at_late_replay_clock_does_not_backdate_fetched_ms(tmp_path: Path) -> None:
    """When wall clock is 1h past as_of_ms, inline collect_once stamps true wall time and fails closed at as_of_ms."""
    cutoff = DEV_SLOT_MS
    late_wall = cutoff + ONE_HOUR_MS
    ts_nyse_close = int(datetime(2026, 3, 6, 21, 0, tzinfo=UTC).timestamp())
    ts_llama_day = int(datetime(2026, 3, 7, 0, 0, tzinfo=UTC).timestamp())

    def exog_handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url.startswith(YAHOO_CHART_BASE_URL):
            return httpx.Response(
                200,
                text=json.dumps(
                    {
                        "chart": {
                            "result": [{"timestamp": [ts_nyse_close], "indicators": {"quote": [{"close": [510.0]}]}}],
                            "error": None,
                        }
                    }
                ),
            )
        if url == DEFILLAMA_STABLECOIN_URL:
            return httpx.Response(
                200,
                text=json.dumps([{"date": str(ts_llama_day), "totalCirculatingUSD": {"peggedUSD": 215000000000}}]),
            )
        if url == FARSIDE_BTC_ETF_URL:
            return httpx.Response(
                200,
                text="<table><thead><tr><th>Date</th><th>Total</th></tr></thead>"
                "<tbody><tr><td>06 Mar 2026</td><td>100.5</td></tr></tbody></table>",
            )
        return httpx.Response(404)

    clock = _FakeClock(wall_ms=late_wall)
    feed = MarketFeedV2(
        state_root=tmp_path,
        symbols=("BTCUSDT",),
        warmup_hours=2,
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={})),
        exogenous_transport=httpx.MockTransport(exog_handler),
        clock=clock.now,
        sampler=clock.sample,
        sleep=lambda _: None,
    )
    with feed.client:
        snap_past, st_past = feed.load_s2_snapshot(cutoff, refresh_if_due=True)
        assert st_past["all_required_fresh"] is False
        for key in ("qqq", "stablecoin_supply", "btc_etf_net_flow_musd"):
            assert snap_past.latest_fresh(key, cutoff) is None
            assert st_past["dropped_future_acquisition_counts"][key] == 1

        # Once decision advances to late_wall (>= fetched_ms), the cached observations are admitted!
        snap_now, st_now = feed.load_s2_snapshot(late_wall, refresh_if_due=False)
        assert st_now["all_required_fresh"] is True
        for key in ("qqq", "stablecoin_supply", "btc_etf_net_flow_musd"):
            assert snap_now.latest_fresh(key, late_wall) is not None


# ----------------------------------------------------------------------
# F10 (P2): Reject Impossible Taker Volume Identities
# ----------------------------------------------------------------------


def test_f10_reject_impossible_taker_volume_identities_and_tolerance_boundaries() -> None:
    """Exact Astra witness (volume=22, taker_buy=23) fails closed; within tol succeeds."""
    h_open = DEV_SLOT_MS - ONE_HOUR_MS
    h_end = DEV_SLOT_MS

    # Exact Astra witness: volume=22, taker_buy=23 -> MUST raise INVALID_TAKER_VOLUME_IDENTITY!
    bad_row = [h_open, "10", "11", "8", "9", "22", h_end - 1, "222", 100, "23", "207", "0"]
    with pytest.raises(ValueError, match="INVALID_TAKER_VOLUME_IDENTITY"):
        parse_binance_kline_row(bad_row, width_ms=ONE_HOUR_MS, cutoff_ms=h_end)

    # Exact valid row: volume=22, taker_buy=12 -> taker_sell=10
    good_row = [h_open, "10", "11", "8", "9", "22", h_end - 1, "222", 100, "12", "108", "0"]
    parsed_good = parse_binance_kline_row(good_row, width_ms=ONE_HOUR_MS, cutoff_ms=h_end)
    assert parsed_good is not None
    assert parsed_good["quote_volume"] == Decimal("222")
    assert parsed_good["taker_buy_volume"] == Decimal("12")
    assert parsed_good["taker_sell_volume"] == Decimal("10")

    # Boundary within documented venue rounding tolerance: tol = 1e-8 * max(1, 22) = 2.2e-7
    tol_22 = TAKER_VOLUME_REL_TOL * Decimal("22")
    assert tol_22 == Decimal("0.00000022")
    at_tol_row = [
        h_open,
        "10",
        "11",
        "8",
        "9",
        "22",
        h_end - 1,
        "222",
        100,
        str(Decimal("22") + tol_22),
        "222",
        "0",
    ]
    parsed_tol = parse_binance_kline_row(at_tol_row, width_ms=ONE_HOUR_MS, cutoff_ms=h_end)
    assert parsed_tol is not None
    assert parsed_tol["taker_sell_volume"] == Decimal("0")
    # Also passes HourlyFeatureBarV2 contract cleanly!
    bar_tol = HourlyFeatureBarV2(
        open_ms=parsed_tol["open_ms"],
        end_ms=parsed_tol["end_ms"],
        open=parsed_tol["open"],
        high=parsed_tol["high"],
        low=parsed_tol["low"],
        close=parsed_tol["close"],
        volume=parsed_tol["volume"],
        quote_volume=parsed_tol["quote_volume"],
        taker_buy_volume=parsed_tol["taker_buy_volume"],
        taker_sell_volume=parsed_tol["taker_sell_volume"],
    )
    assert bar_tol.taker_sell_volume == Decimal("0")

    # Just above tolerance (22 + 2.3e-7) -> MUST reject!
    over_tol_row = [
        h_open,
        "10",
        "11",
        "8",
        "9",
        "22",
        h_end - 1,
        "222",
        100,
        "22.00000023",
        "222",
        "0",
    ]
    with pytest.raises(ValueError, match="INVALID_TAKER_VOLUME_IDENTITY"):
        parse_binance_kline_row(over_tol_row, width_ms=ONE_HOUR_MS, cutoff_ms=h_end)

    # Zero-volume boundary: tol = 1e-8 * max(1, 0) = 1e-8
    zero_ok = validate_taker_volume_identity(Decimal("0"), Decimal("0.00000001"))
    assert zero_ok == Decimal("0")
    with pytest.raises(ValueError, match="INVALID_TAKER_VOLUME_IDENTITY"):
        validate_taker_volume_identity(Decimal("0"), Decimal("0.00000002"))

    # Explicit taker_sell_volume checks:
    # 1) taker_sell_volume > volume + tol
    with pytest.raises(ValueError, match="INVALID_TAKER_VOLUME_IDENTITY"):
        parse_binance_kline_row(
            [h_open, "10", "11", "8", "9", "22", h_end - 1, "222", 100, "0", "0", "0"],
            width_ms=ONE_HOUR_MS,
            cutoff_ms=h_end,
            taker_sell_volume="23",
        )
    # 2) abs((buy + sell) - volume) > tol (both overshoot and undershoot)
    with pytest.raises(ValueError, match="INVALID_TAKER_VOLUME_IDENTITY"):
        parse_binance_kline_row(good_row, width_ms=ONE_HOUR_MS, cutoff_ms=h_end, taker_sell_volume="11")
    with pytest.raises(ValueError, match="INVALID_TAKER_VOLUME_IDENTITY"):
        parse_binance_kline_row(good_row, width_ms=ONE_HOUR_MS, cutoff_ms=h_end, taker_sell_volume="9")
    # 3) Explicit taker_sell_volume within tol succeeds
    parsed_explicit_tol = parse_binance_kline_row(
        good_row,
        width_ms=ONE_HOUR_MS,
        cutoff_ms=h_end,
        taker_sell_volume="10.00000022",
    )
    assert parsed_explicit_tol is not None
    assert parsed_explicit_tol["taker_sell_volume"] == Decimal("10.00000022")


def test_f10_backfill_rejects_impossible_taker_volume_before_cache_write(tmp_path: Path) -> None:
    """Venue sending volume=22, taker_buy=23 fails closed before any SQLite row is written."""
    slot_ms = DEV_SLOT_MS
    clock = _FakeClock(wall_ms=slot_ms + 5_000)
    info = build_offline_exchange_info_fixtures()["standard_core3_proxy"]
    for row in info["symbols"]:
        row["status"] = "TRADING"

    def bad_venue(request: httpx.Request) -> httpx.Response:
        route = request.url.path
        params = dict(request.url.params)
        if route == TIME:
            return httpx.Response(200, json={"serverTime": clock.wall_ms})
        if route == INSTRUMENTS:
            return httpx.Response(200, json=info)
        if route == KLINES:
            width = INTERVALS[params["interval"]]
            start = int(params["startTime"])
            end = int(params["endTime"])
            rows = []
            for opened in range(start, end + width, width):
                # Poisoned candle: volume=22, taker_buy_volume=23
                rows.append(
                    [opened, "100", "101", "99", "100.5", "22", opened + width - 1, "2211", 50, "23", "2311.5", "0"]
                )
            return httpx.Response(200, json=rows)
        if route == PREMIUM_KLINES:
            width = INTERVALS[params["interval"]]
            start = int(params["startTime"])
            end = int(params["endTime"])
            return httpx.Response(
                200,
                json=[[o, "0", "0", "0", "0", "0", o + width - 1, "0", 0, "0", "0", "0"] for o in range(start, end + width, width)],
            )
        raise AssertionError(f"Unexpected route {route}")

    feed = MarketFeedV2(
        state_root=tmp_path / "f10_cache",
        symbols=("BTCUSDT",),
        warmup_hours=2,
        transport=httpx.MockTransport(bad_venue),
        clock=clock.now,
        sampler=clock.sample,
        sleep=lambda _: None,
    )
    with feed.client, pytest.raises(ValueError, match="INVALID_TAKER_VOLUME_IDENTITY"):
        feed.warmup_hourly_features(slot_ms)
    # Strictly ZERO rows persisted in SQLite cache on failure!
    assert feed.cache.count_rows() == 0


# ----------------------------------------------------------------------
# F11 (P2): Exact 0.0 Float64 Parity & Lossless ABI-V4 Fixed-Point Round-Trip
# ----------------------------------------------------------------------


def test_f11_exact_zero_float64_error_against_panel_and_sqlite_plugin_roundtrip(
    tmp_path: Path,
) -> None:
    """Verify literal 0.0 absolute float64 error on gk_5m, rv_5m, up_rv_5m, dn_rv_5m across 50 hours."""
    rng = random.Random(20261225)
    cache = HourlyFeatureCacheV2(tmp_path / "f11_parity.sqlite")
    base_hour = DEV_ANCHOR_MS + 100 * ONE_HOUR_MS

    for hour_idx in range(50):
        h_open = base_hour + hour_idx * ONE_HOUR_MS
        h_end = h_open + ONE_HOUR_MS
        # Build 13 5m bars (prior-hour anchor + 12 in-hour bars) plus an excluded future bar.
        px = Decimal("42317.85") if hour_idx % 3 == 0 else (Decimal("2614.37") if hour_idx % 3 == 1 else Decimal("138.92"))
        bars_13: list[dict[str, Any]] = []
        for k in range(-1, 12):
            o_ms = h_open + k * FIVE_MIN_MS
            o = px
            step_bps = Decimal(rng.randint(-45, 45)) / Decimal("10000")
            c = (o * (Decimal("1") + step_bps)).quantize(Decimal("0.01"))
            wick_up = (max(o, c) * Decimal(rng.randint(0, 25)) / Decimal("10000")).quantize(Decimal("0.01"))
            wick_dn = (min(o, c) * Decimal(rng.randint(0, 25)) / Decimal("10000")).quantize(Decimal("0.01"))
            h = max(o, c) + wick_up
            low_p = max(Decimal("0.01"), min(o, c) - wick_dn)
            bars_13.append(
                {
                    "open_ms": o_ms,
                    "end_ms": o_ms + FIVE_MIN_MS,
                    "open": o,
                    "high": h,
                    "low": low_p,
                    "close": c,
                }
            )
            px = c

        # Append an excluded future bar at [h_end, h_end + 5m] with extreme OHLC.
        bars_with_future = [
            *bars_13,
            {
                "open_ms": h_end,
                "end_ms": h_end + FIVE_MIN_MS,
                "open": Decimal("1"),
                "high": Decimal("999999"),
                "low": Decimal("0.5"),
                "close": Decimal("500000"),
            },
        ]

        ref_gk, ref_rv, ref_up, ref_dn = _panel_float64_reference(bars_13)

        gk_dec = compute_hourly_gk_variance(bars_with_future, hour_open_ms=h_open, hour_end_ms=h_end)
        # Prior-hour anchor and future bar must not affect gk_5m.
        assert gk_dec == compute_hourly_gk_variance(bars_13[1:], hour_open_ms=h_open, hour_end_ms=h_end)
        rv_dec, up_dec, dn_dec = compute_hourly_rv_semivariance(
            bars_with_future, hour_open_ms=h_open, hour_end_ms=h_end
        )

        # Verify pure Decimal outputs & ABI-V4 fixed-point grammar (<= 24 fraction digits, no sci notation).
        for name, dec_val in (("gk_5m", gk_dec), ("rv_5m", rv_dec), ("up_rv_5m", up_dec), ("dn_rv_5m", dn_dec)):
            assert isinstance(dec_val, Decimal)
            s = format_canonical_decimal(dec_val)
            assert s is not None
            assert "e" not in s.lower(), f"Scientific notation forbidden for {name}: {s}"
            assert DECIMAL_STR_RE.fullmatch(s) is not None, f"ABI-V4 grammar violation for {name}: {s}"
            parsed_back = parse_strict_decimal(s, name, nonnegative=True)
            assert parsed_back == dec_val

        # Exact 0.0 absolute float64 error vs panel reference!
        assert abs(float(gk_dec) - ref_gk) == 0.0
        assert abs(float(rv_dec) - ref_rv) == 0.0
        assert abs(float(up_dec) - ref_up) == 0.0
        assert abs(float(dn_dec) - ref_dn) == 0.0

        # Round-trip through HourlyFeatureBarV2 -> SQLite cache -> _extract_bar_features -> 0.0 error!
        gk_str = format_canonical_decimal(gk_dec)
        assert gk_str is not None
        bar = HourlyFeatureBarV2(
            open_ms=h_open,
            end_ms=h_end,
            open=bars_13[1]["open"],
            high=max(b["high"] for b in bars_13[1:]),
            low=min(b["low"] for b in bars_13[1:]),
            close=bars_13[-1]["close"],
            volume=Decimal("100"),
            quote_volume=Decimal("100000"),
            taker_buy_volume=Decimal("55"),
            taker_sell_volume=Decimal("45"),
            rv_5m=rv_dec,
            up_rv_5m=up_dec,
            dn_rv_5m=dn_dec,
            prem_mean=Decimal("0"),
            tradable=True,
            source={"finality": "COMPLETE", "gk_5m": gk_str},
        )
        cache.upsert_bars("BTCUSDT", [bar])
        reloaded = cache.load_contiguous_window("BTCUSDT", h_end, 1, require_features=True)
        assert reloaded is not None and len(reloaded) == 1
        feat = _extract_bar_features(reloaded[0], frame_available=True, bars_5m=(), sym_state={})

        assert abs(feat.gk_5m - ref_gk) == 0.0
        assert abs(feat.rv_5m - ref_rv) == 0.0
        assert abs(feat.up_rv_5m - ref_up) == 0.0
        assert abs(feat.dn_rv_5m - ref_dn) == 0.0


def test_f11_float_to_abi_decimal_edge_cases_and_single_bar_gk_parity() -> None:
    """Verify edge cases: 0.0, -0.0, sub-1e-24 positive floats, >24 fractional digits, and non-finite rejection."""
    # Exact zero
    assert _float_to_abi_decimal(0.0) == Decimal("0")
    assert _float_to_abi_decimal(-0.0) == Decimal("0")
    assert format_canonical_decimal(_float_to_abi_decimal(0.0)) == "0"

    # Normal panel magnitude -> bit-for-bit lossless round-trip AND ABI-V4 valid fixed-point
    for val in (
        7.25265650028605e-05,
        6.322248926347374e-05,
        4.187903699261751e-05,
        2.1343452270856226e-05,
        1.1471234567890123e-08,
        1e-24,
    ):
        d = _float_to_abi_decimal(val)
        s = format_canonical_decimal(d)
        assert s is not None and "e" not in s.lower()
        assert DECIMAL_STR_RE.fullmatch(s) is not None
        assert float(Decimal(s)) == val
        assert parse_strict_decimal(s, "feature", nonnegative=True) == d

    # Very small positive values with > 24 fractional digits stay strictly within DECIMAL_STR_RE!
    for tiny in (1.2345678901234567e-10, 3.5312345678901234e-10, 1e-25, 1e-30):
        d = _float_to_abi_decimal(tiny)
        s = format_canonical_decimal(d)
        assert s is not None and "e" not in s.lower()
        assert DECIMAL_STR_RE.fullmatch(s) is not None
        assert parse_strict_decimal(s, "tiny", nonnegative=True) == d

    # Non-finite floats rejected fail-closed
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError, match="NON_FINITE_FLOAT"):
            _float_to_abi_decimal(bad)

    # Single-bar GK matches sp2_portfolio_core.compute_gk_from_ohlc bit-for-bit!
    h_open = DEV_SLOT_MS - ONE_HOUR_MS
    h_end = DEV_SLOT_MS
    single = [
        {
            "open_ms": h_open,
            "end_ms": h_open + FIVE_MIN_MS,
            "open": Decimal("50001.25"),
            "high": Decimal("50123.75"),
            "low": Decimal("49910.50"),
            "close": Decimal("50089.10"),
        }
    ]
    gk_one = compute_hourly_gk_variance(
        single, hour_open_ms=h_open, hour_end_ms=h_end, require_complete=False
    )
    expected_one = compute_gk_from_ohlc(50001.25, 50123.75, 49910.50, 50089.10)
    assert float(gk_one) == expected_one


def test_f11_market_feed_v2_build_slot_zero_float64_error_end_to_end(tmp_path: Path) -> None:
    """Full MarketFeedV2.build_slot -> SQLite cache -> reload -> plugin feature extraction has 0.0 error."""
    slot_ms = DEV_SLOT_MS
    h_open = slot_ms - ONE_HOUR_MS
    clock = _FakeClock(wall_ms=slot_ms + 5_000)
    info = build_offline_exchange_info_fixtures()["standard_core3_proxy"]
    for row in info["symbols"]:
        row["status"] = "TRADING"

    # Deterministic 5m OHLCV series over [h_open - 5m, slot_ms)
    def bar_5m_ohlc(open_ms: int) -> tuple[Decimal, Decimal, Decimal, Decimal]:
        step = (open_ms // FIVE_MIN_MS) % 53
        o = Decimal("50000") + Decimal(step * 13)
        c = o + Decimal(((step * 7) % 19) - 9) * Decimal("3.25")
        h = max(o, c) + Decimal("7.40")
        low_p = min(o, c) - Decimal("6.15")
        return o, h, low_p, c

    def venue(request: httpx.Request) -> httpx.Response:
        route = request.url.path
        params = dict(request.url.params)
        if route == TIME:
            return httpx.Response(200, json={"serverTime": clock.wall_ms})
        if route == INSTRUMENTS:
            return httpx.Response(200, json=info)
        if route == KLINES:
            width = INTERVALS[params["interval"]]
            start = int(params["startTime"])
            end = int(params["endTime"])
            rows = []
            for opened in range(start, end + width, width):
                if params["interval"] == "5m":
                    o, h, low_p, c = bar_5m_ohlc(opened)
                else:
                    sub = [bar_5m_ohlc(opened + k * FIVE_MIN_MS) for k in range(12)]
                    o = sub[0][0]
                    h = max(x[1] for x in sub)
                    low_p = min(x[2] for x in sub)
                    c = sub[-1][3]
                rows.append(
                    [opened, str(o), str(h), str(low_p), str(c), "100", opened + width - 1, "5000000", 100, "60", "3000000", "0"]
                )
            return httpx.Response(200, json=rows)
        if route == PREMIUM_KLINES:
            width = INTERVALS[params["interval"]]
            start = int(params["startTime"])
            end = int(params["endTime"])
            return httpx.Response(
                200,
                json=[[o, "0.0001", "0.0002", "0", "0.0001", "0", o + width - 1, "0", 0, "0", "0", "0"] for o in range(start, end + width, width)],
            )
        raise AssertionError(f"Unexpected route {route}")

    feed = MarketFeedV2(
        state_root=tmp_path / "f11_e2e",
        symbols=("BTCUSDT",),
        warmup_hours=1,
        transport=httpx.MockTransport(venue),
        clock=clock.now,
        sampler=clock.sample,
        sleep=lambda _: None,
    )
    with feed.client:
        feed.ensure_filters()
        frame, _, _ = feed.build_slot(
            slot_ms, latest=False, include_5m=False, fetch_funding=False, refresh_exogenous=False
        )

    bar = frame.bars["BTCUSDT"]["1h"][0]
    bars_13 = []
    for k in range(-1, 12):
        ts = h_open + k * FIVE_MIN_MS
        o, h, low_p, c = bar_5m_ohlc(ts)
        bars_13.append({"open_ms": ts, "end_ms": ts + FIVE_MIN_MS, "open": o, "high": h, "low": low_p, "close": c})
    ref_gk, ref_rv, ref_up, ref_dn = _panel_float64_reference(bars_13)

    feat = _extract_bar_features(bar, frame_available=True, bars_5m=(), sym_state={})
    assert abs(feat.gk_5m - ref_gk) == 0.0
    assert abs(feat.rv_5m - ref_rv) == 0.0
    assert abs(feat.up_rv_5m - ref_up) == 0.0
    assert abs(feat.dn_rv_5m - ref_dn) == 0.0
    assert DECIMAL_STR_RE.fullmatch(bar.source["gk_5m"]) is not None
    assert "e" not in bar.source["gk_5m"].lower()
