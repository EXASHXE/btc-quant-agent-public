"""Offline verification suite for [AGY-B · V4-B2] market_feed_v2 & 1440h cold-start warmup.

ZERO live network or Binance calls. All tests run strictly offline via httpx.MockTransport
and deterministic synthetic clocks, samplers, and fixtures.
"""

from __future__ import annotations

import ast
import json
import math
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from quant_api import market_feed_v2, pilot1_feed
from quant_api.exogenous_feed import (
    DEFILLAMA_STABLECOIN_URL,
    EXOGENOUS_SCHEMA_VERSION,
    FARSIDE_BTC_ETF_URL,
    YAHOO_CHART_BASE_URL,
    S2ExogenousCollector,
)
from quant_api.market_feed_v2 import (
    DEFAULT_WARMUP_HOURS,
    FEATURE_CACHE_APP_ID,
    FEATURE_CACHE_USER_VERSION,
    FIVE_MIN_MS,
    ONE_HOUR_MS,
    HourlyFeatureCacheV2,
    MarketFeedV2,
    S2UnavailableError,
    build_s2_snapshot_from_cache,
    compute_hourly_gk_variance,
    compute_hourly_rv_semivariance,
    parse_binance_kline_row,
)
from quant_api.pilot1_feed import (
    HOLDOUT_END_MS,
    HOLDOUT_START_MS,
    BinancePilotFeed,
    HoldoutWarmupLocked,
    StaleFilters,
    classify_poll_error,
    create_pilot_feed,
)

from quant_core.execution_kernel import (
    load_venue_rules_snapshot,
    resolve_margin_tier,
)
from quant_core.execution_kernel.filters import build_offline_exchange_info_fixtures
from quant_core.portfolio_v2 import (
    DEFAULT_S2_MAX_STALENESS_MS,
    EXOGENOUS_S2_CONTEXT_KEY,
    REQUIRED_S2_SERIES_WAVE0,
    HourlyFeatureBarV2,
    S2SnapshotV2,
)
from quant_core.strategy_contracts import canonical_encode
from quant_transport.clock import Sample
from quant_transport.routes import (
    FUNDING,
    HOST,
    INSTRUMENTS,
    INTERVALS,
    KLINES,
    MARK,
    PREMIUM_KLINES,
    PUBLIC_ROUTES,
    ROUTES,
    TIME,
    Request,
    SourceBlocked,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEV_ANCHOR_MS = 1_767_225_600_000  # 2026-01-01T00:00:00Z (strictly inside DEV < 2026-05-01)
DEV_SLOT_MS = DEV_ANCHOR_MS + 1600 * ONE_HOUR_MS  # 2026-03-08T16:00:00Z (1440h warmup stays in DEV)


def _assert_no_floats(value: Any, path: str = "root") -> None:
    assert not isinstance(value, float), f"Binary float forbidden at {path}: {value!r}"
    if isinstance(value, dict):
        for k, v in value.items():
            _assert_no_floats(v, f"{path}.{k}")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _assert_no_floats(item, f"{path}[{idx}]")
    elif hasattr(value, "__slots__"):
        slots = value.__slots__
        names = (slots,) if isinstance(slots, str) else slots
        for name in names:
            if hasattr(value, name):
                _assert_no_floats(getattr(value, name), f"{path}.{name}")


def _utc_ms(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=UTC).timestamp()) * 1000


@dataclass
class FakeClock:
    wall_ms: int
    mono_ms: int = 10_000_000
    rtt_step_ms: int = 2

    def now(self) -> int:
        return self.wall_ms

    def sample(self) -> Sample:
        s = Sample(self.wall_ms, self.mono_ms)
        self.wall_ms += self.rtt_step_ms
        self.mono_ms += self.rtt_step_ms
        return s

    def advance(self, delta_ms: int) -> None:
        self.wall_ms += delta_ms
        self.mono_ms += delta_ms


def _synthetic_5m_price(symbol: str, open_ms: int) -> Decimal:
    """Deterministic positive 5m close series with both positive and negative returns."""
    base = {"BTCUSDT": 50000, "ETHUSDT": 2500, "SOLUSDT": 120}.get(symbol, 100)
    step = (open_ms // FIVE_MIN_MS) % 97
    # Piecewise deterministic oscillation producing non-zero up and down log-returns.
    wave = ((step * 17) % 23) - 11
    micro = ((step * 7) % 5) - 2
    bps = Decimal(wave * 6 + micro) / Decimal(10000)
    return (Decimal(base) * (Decimal("1") + bps)).quantize(Decimal("0.01"))


def _synthetic_5m_premium(symbol: str, open_ms: int) -> Decimal:
    """Deterministic signed 5m premium index rate (both positive and negative)."""
    offset = {"BTCUSDT": 1, "ETHUSDT": -2, "SOLUSDT": 3}.get(symbol, 0)
    step = (open_ms // FIVE_MIN_MS) % 31
    raw = Decimal(step - 15 + offset) * Decimal("0.00003")
    return raw.quantize(Decimal("0.00000001"))


class SyntheticV4BinanceVenue:
    """Offline Binance USD-M mock transport supporting full 12-col klines & premiumIndexKlines."""

    def __init__(
        self,
        clock: FakeClock,
        *,
        include_forming_bar: bool = True,
        forbid_kline_routes: bool = False,
        non_trading_symbol: str | None = None,
    ) -> None:
        self.clock = clock
        self.include_forming_bar = include_forming_bar
        self.forbid_kline_routes = forbid_kline_routes
        self.info = build_offline_exchange_info_fixtures()["standard_core3_proxy"]
        for row in self.info["symbols"]:
            row["status"] = "BREAK" if row["symbol"] == non_trading_symbol else "TRADING"
        self.calls: list[tuple[str, dict[str, str]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.scheme == "https" and request.url.host == HOST
        assert request.method == "GET" and not request.content
        route = request.url.path
        params = dict(request.url.params)
        self.calls.append((route, params))

        if route == TIME:
            return httpx.Response(200, json={"serverTime": self.clock.wall_ms})
        if route == INSTRUMENTS:
            return httpx.Response(200, json=self.info)
        if route == MARK:
            sym = params["symbol"]
            px = _synthetic_5m_price(sym, (self.clock.wall_ms // FIVE_MIN_MS) * FIVE_MIN_MS)
            return httpx.Response(
                200, json={"symbol": sym, "markPrice": str(px), "time": self.clock.wall_ms}
            )
        if route == FUNDING:
            return httpx.Response(200, json=[])

        if self.forbid_kline_routes:
            raise AssertionError(f"Unexpected kline/premium network call on warm cache: {route} {params}")

        if route == KLINES:
            sym = params["symbol"]
            interval = params["interval"]
            width = INTERVALS[interval]
            start = int(params["startTime"])
            end = int(params["endTime"])
            limit = int(params["limit"])
            assert limit <= 1500
            assert (end - start) // width + 1 == limit
            rows: list[list[Any]] = []
            for opened in range(start, end + width, width):
                if interval == "5m":
                    c = _synthetic_5m_price(sym, opened)
                    o = _synthetic_5m_price(sym, opened - FIVE_MIN_MS)
                    hi = max(o, c) + Decimal("1.50")
                    lo = min(o, c) - Decimal("1.25")
                    vol = Decimal("12.500")
                    qvol = (vol * c).quantize(Decimal("0.01"))
                    tbv = Decimal("7.250")
                else:
                    # Aggregate 1h/4h OHLCV cleanly from synthetic 5m closes.
                    sub_count = width // FIVE_MIN_MS
                    closes = [_synthetic_5m_price(sym, opened + k * FIVE_MIN_MS) for k in range(sub_count)]
                    o = _synthetic_5m_price(sym, opened - FIVE_MIN_MS)
                    c = closes[-1]
                    hi = max(o, *closes) + Decimal("2.00")
                    lo = min(o, *closes) - Decimal("2.00")
                    vol = Decimal("150.000")
                    qvol = (vol * c).quantize(Decimal("0.01"))
                    tbv = Decimal("88.500")
                rows.append(
                    [
                        opened,
                        str(o),
                        str(hi),
                        str(lo),
                        str(c),
                        str(vol),
                        opened + width - 1,
                        str(qvol),
                        420,
                        str(tbv),
                        str((tbv * c).quantize(Decimal("0.01"))),
                        "0",
                    ]
                )
            if self.include_forming_bar:
                # Appended unclosed/forming candle that MUST be strictly excluded.
                f_open = end + width
                rows.append(
                    [
                        f_open,
                        "999999.00",
                        "999999.99",
                        "1.00",
                        "999999.50",
                        "999999",
                        f_open + width - 1,
                        "999999999",
                        9999,
                        "999999",
                        "999999999",
                        "0",
                    ]
                )
            return httpx.Response(200, json=rows)

        if route == PREMIUM_KLINES:
            sym = params["symbol"]
            interval = params["interval"]
            width = INTERVALS[interval]
            start = int(params["startTime"])
            end = int(params["endTime"])
            limit = int(params["limit"])
            assert limit <= 1500
            assert (end - start) // width + 1 == limit
            rows = []
            for opened in range(start, end + width, width):
                p_close = _synthetic_5m_premium(sym, opened)
                rows.append(
                    [
                        opened,
                        str(p_close),
                        str(p_close + Decimal("0.00001")),
                        str(p_close - Decimal("0.00001")),
                        str(p_close),
                        "0",
                        opened + width - 1,
                        "0",
                        0,
                        "0",
                        "0",
                        "0",
                    ]
                )
            if self.include_forming_bar:
                f_open = end + width
                rows.append(
                    [
                        f_open,
                        "0.99",
                        "0.99",
                        "0.99",
                        "0.99",
                        "0",
                        f_open + width - 1,
                        "0",
                        0,
                        "0",
                        "0",
                        "0",
                    ]
                )
            return httpx.Response(200, json=rows)

        raise AssertionError(f"Unexpected route {route}")


def _sample_leverage_brackets() -> list[dict[str, Any]]:
    return [
        {
            "symbol": "BTCUSDT",
            "brackets": [
                {
                    "bracket": 1,
                    "initialLeverage": 125,
                    "notionalCap": "50000",
                    "notionalFloor": "0",
                    "maintMarginRatio": "0.004",
                    "cum": "0",
                },
                {
                    "bracket": 2,
                    "initialLeverage": 100,
                    "notionalCap": "250000",
                    "notionalFloor": "50000",
                    "maintMarginRatio": "0.005",
                    "cum": "50",
                },
            ],
        },
        {
            "symbol": "ETHUSDT",
            "brackets": [
                {
                    "bracket": 1,
                    "initialLeverage": 100,
                    "notionalCap": "50000",
                    "notionalFloor": "0",
                    "maintMarginRatio": "0.005",
                    "cum": "0",
                },
            ],
        },
        {
            "symbol": "SOLUSDT",
            "brackets": [
                {
                    "bracket": 1,
                    "initialLeverage": 50,
                    "notionalCap": "50000",
                    "notionalFloor": "0",
                    "maintMarginRatio": "0.01",
                    "cum": "0",
                },
            ],
        },
    ]


def _make_s2_transport(*, fail_503: bool = False, fail_keys: set[str] | None = None) -> httpx.MockTransport:
    """Offline mock transport for Yahoo (QQQ), DefiLlama (stablecoin), Farside (BTC ETF)."""
    ts_nyse_close = _utc_ms(2026, 3, 6, 21, 0) // 1000  # Fri 2026-03-06 -> avail 21:30 UTC
    ts_llama_day = _utc_ms(2026, 3, 7, 0, 0) // 1000  # avail 2026-03-08 01:00 UTC

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if fail_503:
            return httpx.Response(503, request=request)
        if url.startswith(YAHOO_CHART_BASE_URL):
            if fail_keys and any(f"/{k.upper()}" in url for k in fail_keys):
                return httpx.Response(503, request=request)
            return httpx.Response(
                200,
                text=json.dumps(
                    {
                        "chart": {
                            "result": [
                                {
                                    "timestamp": [ts_nyse_close],
                                    "indicators": {"quote": [{"close": [512.75]}]},
                                }
                            ],
                            "error": None,
                        }
                    }
                ),
            )
        if url == DEFILLAMA_STABLECOIN_URL:
            if fail_keys and "stablecoin_supply" in fail_keys:
                return httpx.Response(503, request=request)
            return httpx.Response(
                200,
                text=json.dumps(
                    [
                        {
                            "date": str(ts_llama_day),
                            "totalCirculatingUSD": {"peggedUSD": 215432100000.5},
                        }
                    ]
                ),
            )
        if url == FARSIDE_BTC_ETF_URL:
            if fail_keys and "btc_etf_net_flow_musd" in fail_keys:
                return httpx.Response(503, request=request)
            html = """
            <html><body><table>
              <thead><tr><th>Date</th><th>IBIT</th><th>Total</th></tr></thead>
              <tbody>
                <tr><td>06 Mar 2026</td><td>150.2</td><td>125.4</td></tr>
              </tbody>
            </table></body></html>
            """
            return httpx.Response(200, text=html)
        return httpx.Response(404, request=request)

    return httpx.MockTransport(handler)


# ----------------------------------------------------------------------
# 1. Pure-stdlib routes.py & PREMIUM_KLINES Allowlist Validation
# ----------------------------------------------------------------------


def test_routes_premium_index_klines_allowlist_and_pure_stdlib() -> None:
    routes_path = REPO_ROOT / "packages/quant_transport/src/quant_transport/routes.py"
    tree = ast.parse(routes_path.read_text(encoding="utf-8"), filename=str(routes_path))
    stdlib = frozenset(sys.stdlib_module_names) | {"__future__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] in stdlib
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            assert node.module.split(".")[0] in stdlib

    assert PREMIUM_KLINES == "/fapi/v1/premiumIndexKlines"
    assert PREMIUM_KLINES in PUBLIC_ROUTES
    assert PUBLIC_ROUTES[PREMIUM_KLINES] == frozenset(
        ("symbol", "interval", "startTime", "endTime", "limit")
    )
    # Legacy B1 doctor route count preserved at 10.
    assert len(ROUTES) == 10

    start = DEV_ANCHOR_MS
    for limit, expected_weight in ((12, 1), (100, 2), (500, 5), (1500, 10)):
        end = start + (limit - 1) * FIVE_MIN_MS
        w, wire = Request(
            PREMIUM_KLINES,
            {"symbol": "BTCUSDT", "interval": "5m", "startTime": start, "endTime": end, "limit": limit},
        ).validate(funding_debit=1)
        assert w == expected_weight
        assert b"GET /fapi/v1/premiumIndexKlines?" in wire

    # Fail-closed rejections: limit > 1500, misaligned timestamps, non-GET, unknown query key.
    with pytest.raises(SourceBlocked, match="FORBIDDEN_KLINE_WINDOW"):
        Request(
            PREMIUM_KLINES,
            {
                "symbol": "BTCUSDT",
                "interval": "5m",
                "startTime": start,
                "endTime": start + 1500 * FIVE_MIN_MS,
                "limit": 1501,
            },
        ).validate(funding_debit=1)
    with pytest.raises(SourceBlocked, match="FORBIDDEN_KLINE_WINDOW"):
        Request(
            PREMIUM_KLINES,
            {
                "symbol": "BTCUSDT",
                "interval": "1h",
                "startTime": start + 1,
                "endTime": start + 1,
                "limit": 1,
            },
        ).validate(funding_debit=1)
    with pytest.raises(SourceBlocked, match="FORBIDDEN_ROUTE"):
        Request(
            PREMIUM_KLINES,
            {"symbol": "BTCUSDT", "interval": "1h", "startTime": start, "endTime": start, "limit": 1},
            method="POST",
        ).validate(funding_debit=1)
    with pytest.raises(SourceBlocked, match="FORBIDDEN_QUERY"):
        Request(
            PREMIUM_KLINES,
            {"symbol": "BTCUSDT", "interval": "1h", "startTime": start, "endTime": start, "limit": 1, "extra": "1"},
        ).validate(funding_debit=1)


def test_market_feed_v2_never_imports_quant_research() -> None:
    facade_path = Path(market_feed_v2.__file__ or "").resolve()
    impl_dir = facade_path.parent / "feed_v2"
    targets = [facade_path, *sorted(p for p in impl_dir.rglob("*.py") if "__pycache__" not in p.parts)]
    assert len(targets) >= 5, f"Expected facade + feed_v2 implementation modules, got {targets}"
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] != "quant_research", f"{path}:{node.lineno}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] != "quant_research", f"{path}:{node.lineno}"


# ----------------------------------------------------------------------
# 2. Reference Math Parity (rv_5m / up_rv_5m / dn_rv_5m / prem_mean / taker_sell) & Zero Lookahead
# ----------------------------------------------------------------------


def test_hourly_feature_math_matches_studio_ref_panel_v2_and_zero_lookahead(tmp_path: Path) -> None:
    # Mid-hour slot: 16:15:00Z -> completed 1h cutoff MUST be 16:00:00Z (forming 16:00..17:00 excluded!).
    slot_ms = DEV_SLOT_MS + 3 * FIVE_MIN_MS
    cutoff_1h = (slot_ms // ONE_HOUR_MS) * ONE_HOUR_MS
    clock = FakeClock(wall_ms=slot_ms + 5_000)
    venue = SyntheticV4BinanceVenue(clock, include_forming_bar=True)

    feed = MarketFeedV2(
        state_root=tmp_path / "math_state",
        symbols=("BTCUSDT",),
        warmup_hours=4,
        warmup_5m=12,
        premium_interval="5m",
        transport=httpx.MockTransport(venue),
        clock=clock.now,
        sampler=clock.sample,
        sleep=lambda _: None,
    )
    with feed.client:
        feed.ensure_filters()
        frame, _marks, _funding = feed.build_slot(slot_ms, latest=True)

    _assert_no_floats(frame)
    hourly_bars = frame.bars["BTCUSDT"]["1h"]
    assert len(hourly_bars) == 4
    assert all(isinstance(b, HourlyFeatureBarV2) for b in hourly_bars)
    # Zero lookahead: last 1h bar ends strictly at cutoff_1h, never contains forming 999999 price!
    assert hourly_bars[-1].end_ms == cutoff_1h
    assert all(b.close < Decimal("100000") for b in hourly_bars)
    assert frame.bars["BTCUSDT"]["5m"][-1].end_ms == slot_ms
    assert all(b.close < Decimal("100000") for b in frame.bars["BTCUSDT"]["5m"])

    # Independent float64 reference math matching studio_ref_panel_v2 for every returned hour.
    for bar in hourly_bars:
        h_open = bar.open_ms
        closes_13 = [
            float(_synthetic_5m_price("BTCUSDT", h_open + (k - 1) * FIVE_MIN_MS))
            for k in range(13)
        ]
        rets = [math.log(closes_13[i] / closes_13[i - 1]) for i in range(1, 13)]
        ref_rv = sum(r * r for r in rets)
        ref_up = sum(r * r for r in rets if r > 0.0)
        ref_dn = sum(r * r for r in rets if r < 0.0)
        ref_prem = sum(
            float(_synthetic_5m_premium("BTCUSDT", h_open + k * FIVE_MIN_MS)) for k in range(12)
        ) / 12.0
        # Exact studio_ref_panel_v2 Garman-Klass formula over the same 12 completed 5m perp bars.
        gk_co = 2.0 * math.log(2.0) - 1.0
        ref_gk = 0.0
        for k in range(12):
            o5_ts = h_open + k * FIVE_MIN_MS
            c5 = float(_synthetic_5m_price("BTCUSDT", o5_ts))
            o5 = float(_synthetic_5m_price("BTCUSDT", o5_ts - FIVE_MIN_MS))
            h5 = max(o5, c5) + 1.50
            l5 = min(o5, c5) - 1.25
            hl5 = math.log(max(h5, 1e-12) / max(l5, 1e-12))
            co5 = math.log(max(c5, 1e-12) / max(o5, 1e-12))
            ref_gk += max(0.5 * hl5 * hl5 - gk_co * co5 * co5, 0.0)

        assert bar.rv_5m is not None and bar.up_rv_5m is not None and bar.dn_rv_5m is not None
        assert bar.prem_mean is not None
        assert abs(float(bar.rv_5m) - (float(bar.up_rv_5m) + float(bar.dn_rv_5m))) < 1e-18
        assert abs(float(bar.rv_5m) - ref_rv) < 1e-12
        assert abs(float(bar.up_rv_5m) - ref_up) < 1e-12
        assert abs(float(bar.dn_rv_5m) - ref_dn) < 1e-12
        assert abs(float(bar.prem_mean) - ref_prem) < 1e-12
        assert "gk_5m" in bar.source
        assert type(bar.source["gk_5m"]) is str
        assert "e" not in bar.source["gk_5m"].lower()
        assert abs(float(Decimal(bar.source["gk_5m"])) - ref_gk) < 1e-12

        # Quote volume & taker_buy / derived taker_sell_volume exact parity.
        assert bar.volume == Decimal("150")
        assert bar.taker_buy_volume == Decimal("88.5")
        assert bar.taker_sell_volume == Decimal("61.5")
        assert bar.quote_volume == (Decimal("150") * bar.close).quantize(Decimal("0.01"))

    # F10 guard: taker_buy_volume exceeding volume within tol clamps to 0; exceeding beyond tol fails closed!
    clamped = parse_binance_kline_row(
        [
            cutoff_1h - ONE_HOUR_MS,
            "100",
            "101",
            "99",
            "100.5",
            "10",
            cutoff_1h - 1,
            "1005",
            5,
            "10.0000001",
            "1005.00001",
            "0",
        ],
        width_ms=ONE_HOUR_MS,
        cutoff_ms=cutoff_1h,
    )
    assert clamped is not None and clamped["taker_sell_volume"] == Decimal("0")

    with pytest.raises(ValueError, match="INVALID_TAKER_VOLUME_IDENTITY"):
        parse_binance_kline_row(
            [
                cutoff_1h - ONE_HOUR_MS,
                "100",
                "101",
                "99",
                "100.5",
                "10",
                cutoff_1h - 1,
                "1005",
                5,
                "12",
                "1206",
                "0",
            ],
            width_ms=ONE_HOUR_MS,
            cutoff_ms=cutoff_1h,
        )

    # Scientific notation strings from Binance (e.g. '0E-8', '1.5e-7') parse cleanly without floats.
    sci = market_feed_v2.parse_binance_premium_kline_row(
        [cutoff_1h - FIVE_MIN_MS, "0E-8", "1.5e-7", "-1.5e-7", "0E-8", "0", cutoff_1h - 1],
        width_ms=FIVE_MIN_MS,
        cutoff_ms=cutoff_1h,
    )
    assert sci == (cutoff_1h - FIVE_MIN_MS, cutoff_1h, Decimal("0"))

    # Standalone 11-return intra-hour fallback when prior 5m bar is omitted.
    hour_5m_only = [
        {
            "open_ms": cutoff_1h - ONE_HOUR_MS + k * FIVE_MIN_MS,
            "end_ms": cutoff_1h - ONE_HOUR_MS + (k + 1) * FIVE_MIN_MS,
            "close": _synthetic_5m_price("BTCUSDT", cutoff_1h - ONE_HOUR_MS + k * FIVE_MIN_MS),
        }
        for k in range(12)
    ]
    rv11, up11, dn11 = compute_hourly_rv_semivariance(
        hour_5m_only, hour_open_ms=cutoff_1h - ONE_HOUR_MS, hour_end_ms=cutoff_1h
    )
    assert abs(float(rv11) - (float(up11) + float(dn11))) < 1e-18 and rv11 > Decimal("0")

    # Hourly premiumIndexKlines ("1h") single-request mode also works cleanly.
    feed_1h_prem = MarketFeedV2(
        state_root=tmp_path / "prem1h_state",
        symbols=("BTCUSDT",),
        warmup_hours=4,
        premium_interval="1h",
        transport=httpx.MockTransport(venue),
        clock=clock.now,
        sampler=clock.sample,
        sleep=lambda _: None,
    )
    with feed_1h_prem.client:
        bars_1h = feed_1h_prem.warmup_hourly_features(slot_ms)["BTCUSDT"]
    assert len(bars_1h) == 4
    assert bars_1h[-1].prem_mean == _synthetic_5m_premium("BTCUSDT", cutoff_1h - ONE_HOUR_MS)


# ----------------------------------------------------------------------
# 3. Full 1440h Paginated Cold-Start + SQLite DELETE Journal + Restart Reload Parity
# ----------------------------------------------------------------------


def test_1440h_paginated_cold_start_sqlite_delete_journal_and_byte_identical_reload(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "v4_1440h"
    slot_ms = DEV_SLOT_MS
    clock = FakeClock(wall_ms=slot_ms + 5_000)
    cold_venue = SyntheticV4BinanceVenue(clock, include_forming_bar=True)
    s2_transport = _make_s2_transport()

    cold_feed = MarketFeedV2(
        state_root=state_root,
        symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        warmup_hours=DEFAULT_WARMUP_HOURS,
        warmup_5m=12,
        premium_interval="5m",
        transport=httpx.MockTransport(cold_venue),
        exogenous_transport=s2_transport,
        leverage_brackets_payload=_sample_leverage_brackets(),
        clock=clock.now,
        sampler=clock.sample,
        sleep=lambda _: None,
    )
    with cold_feed.client:
        cold_feed.ensure_filters()
        cold_frame, cold_marks, cold_funding = cold_feed.build_slot(
            slot_ms, latest=False, include_5m=False, fetch_funding=False
        )

    assert cold_feed.last_sync_stats is not None
    assert cold_feed.last_sync_stats.backfilled_hours == 3 * DEFAULT_WARMUP_HOURS
    assert cold_feed.last_sync_stats.cache_hits == 0
    # 3 symbols x (1 page of 1h klines + 12 pages of 5m klines + 12 pages of 5m prem) = 75 requests.
    kline_calls = [c for c in cold_venue.calls if c[0] in (KLINES, PREMIUM_KLINES)]
    assert len(kline_calls) == 75
    assert all(int(params["limit"]) <= 1500 for _, params in kline_calls)

    # Verify SQLite rolling cache uses DELETE journal mode and holds exact 3 * 1440 rows.
    cache = HourlyFeatureCacheV2(state_root / "market_features_v2.sqlite")
    assert cache.journal_mode() == "delete"
    assert cache.count_rows() == 3 * DEFAULT_WARMUP_HOURS
    for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        assert len(cold_frame.bars[sym]["1h"]) == DEFAULT_WARMUP_HOURS
        assert cold_frame.bars[sym]["1h"][-1].end_ms == slot_ms

    # Simulate process restart: new MarketFeedV2 with kline/premium network calls FORBIDDEN!
    warm_clock = FakeClock(wall_ms=slot_ms + 5_000)
    warm_venue = SyntheticV4BinanceVenue(warm_clock, forbid_kline_routes=True)
    warm_feed = MarketFeedV2(
        state_root=state_root,
        symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        warmup_hours=DEFAULT_WARMUP_HOURS,
        warmup_5m=12,
        premium_interval="5m",
        transport=httpx.MockTransport(warm_venue),
        exogenous_cache_path=state_root / "exogenous" / "s2_cache.json",
        leverage_brackets_payload=_sample_leverage_brackets(),
        clock=warm_clock.now,
        sampler=warm_clock.sample,
        sleep=lambda _: None,
    )
    t0 = time.monotonic()
    with warm_feed.client:
        warm_feed.ensure_filters()
        warm_frame, warm_marks, warm_funding = warm_feed.build_slot(
            slot_ms, latest=False, include_5m=False, fetch_funding=False, refresh_exogenous=False
        )
    reload_sec = time.monotonic() - t0

    assert reload_sec < 1.0, f"SQLite 1440h reload exceeded 1s budget: {reload_sec:.3f}s"
    assert warm_feed.last_sync_stats is not None
    assert warm_feed.last_sync_stats.requests_made == 0
    assert warm_feed.last_sync_stats.cache_hits == 3
    assert warm_feed.last_sync_stats.backfilled_hours == 0

    # Byte-identical CrossAssetFrameV2 between cold-start and SQLite restart reload!
    assert warm_frame.generation_id == cold_frame.generation_id
    assert warm_frame.source_publication_sha256 == cold_frame.source_publication_sha256
    assert warm_marks == cold_marks
    assert warm_funding == cold_funding
    for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        cold_encoded = canonical_encode([b.to_canonical_dict() for b in cold_frame.bars[sym]["1h"]])
        warm_encoded = canonical_encode([b.to_canonical_dict() for b in warm_frame.bars[sym]["1h"]])
        assert warm_encoded == cold_encoded
        assert [b.source["gk_5m"] for b in warm_frame.bars[sym]["1h"]] == [
            b.source["gk_5m"] for b in cold_frame.bars[sym]["1h"]
        ]
    assert canonical_encode(dict(warm_frame.context[EXOGENOUS_S2_CONTEXT_KEY])) == canonical_encode(
        dict(cold_frame.context[EXOGENOUS_S2_CONTEXT_KEY])
    )

    # Incremental +1h advance only backfills the 1 new hour per symbol (9 requests total, not 75).
    next_slot_ms = slot_ms + ONE_HOUR_MS
    inc_clock = FakeClock(wall_ms=next_slot_ms + 5_000)
    inc_venue = SyntheticV4BinanceVenue(inc_clock, include_forming_bar=True)
    inc_feed = MarketFeedV2(
        state_root=state_root,
        symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        warmup_hours=DEFAULT_WARMUP_HOURS,
        premium_interval="5m",
        transport=httpx.MockTransport(inc_venue),
        exogenous_cache_path=state_root / "exogenous" / "s2_cache.json",
        clock=inc_clock.now,
        sampler=inc_clock.sample,
        sleep=lambda _: None,
    )
    with inc_feed.client:
        inc_bars = inc_feed.warmup_hourly_features(next_slot_ms)
    assert inc_feed.last_sync_stats is not None
    assert inc_feed.last_sync_stats.backfilled_hours == 3
    assert inc_feed.last_sync_stats.requests_made == 9  # 3 symbols x (1h + 5m + 5m_prem)
    assert all(len(inc_bars[s]) == DEFAULT_WARMUP_HOURS for s in inc_bars)
    assert inc_bars["BTCUSDT"][-1].end_ms == next_slot_ms


# ----------------------------------------------------------------------
# 4. Exogenous S2 Wiring: P1-R1 Provenance, 503 Degradation, Legacy Cache & 120h Staleness
# ----------------------------------------------------------------------


def test_s2_exogenous_wiring_p1_r1_provenance_503_legacy_cache_and_120h_staleness(
    tmp_path: Path,
) -> None:
    slot_ms = DEV_SLOT_MS
    clock = FakeClock(wall_ms=slot_ms + 5_000)
    venue = SyntheticV4BinanceVenue(clock)

    # A. Healthy S2 collection -> wired into CrossAssetFrameV2.context["exogenous_s2"].
    ok_root = tmp_path / "s2_ok"
    feed_ok = MarketFeedV2(
        state_root=ok_root,
        symbols=("BTCUSDT",),
        warmup_hours=2,
        transport=httpx.MockTransport(venue),
        exogenous_transport=_make_s2_transport(fail_503=False),
        clock=clock.now,
        sampler=clock.sample,
        sleep=lambda _: None,
    )
    with feed_ok.client:
        frame_ok, _, _ = feed_ok.build_slot(slot_ms, latest=False, include_5m=False, fetch_funding=False)

    _assert_no_floats(frame_ok)
    s2_restored = S2SnapshotV2.from_context_payload(frame_ok.context)
    assert s2_restored is not None
    for key in REQUIRED_S2_SERIES_WAVE0:
        pt = s2_restored.latest_fresh(key, slot_ms)
        assert pt is not None, f"Expected fresh S2 point for {key}"
        assert 0 <= pt.available_ms <= pt.fetched_ms <= pt.updated_ms
    assert frame_ok.context["exogenous_s2_status"]["all_required_fresh"] is True

    # B. Upstream 503 on all S2 providers -> degrades deterministically (or fails closed in strict_s2).
    fail_root = tmp_path / "s2_503"
    feed_503 = MarketFeedV2(
        state_root=fail_root,
        symbols=("BTCUSDT",),
        warmup_hours=2,
        strict_s2=False,
        transport=httpx.MockTransport(venue),
        exogenous_transport=_make_s2_transport(fail_503=True),
        clock=clock.now,
        sampler=clock.sample,
        sleep=lambda _: None,
    )
    with feed_503.client:
        frame_503, _, _ = feed_503.build_slot(slot_ms, latest=False, include_5m=False, fetch_funding=False)
    s2_503 = S2SnapshotV2.from_context_payload(frame_503.context)
    assert s2_503 is not None
    for key in REQUIRED_S2_SERIES_WAVE0:
        assert s2_503.latest_fresh(key, slot_ms) is None
    assert frame_503.context["exogenous_s2_status"]["all_required_fresh"] is False
    assert set(frame_503.context["exogenous_s2_status"]["unavailable_series"]) == set(
        REQUIRED_S2_SERIES_WAVE0
    )

    feed_503_strict = MarketFeedV2(
        state_root=fail_root,
        symbols=("BTCUSDT",),
        warmup_hours=2,
        strict_s2=True,
        transport=httpx.MockTransport(venue),
        exogenous_cache_path=fail_root / "exogenous" / "s2_cache.json",
        clock=clock.now,
        sampler=clock.sample,
        sleep=lambda _: None,
    )
    with feed_503_strict.client, pytest.raises(S2UnavailableError, match="S2_REQUIRED_SERIES_UNAVAILABLE"):
        feed_503_strict.build_slot(slot_ms, latest=False, include_5m=False, fetch_funding=False)

    # C. Legacy cache (missing fetched_ms) and P1-R1 provenance order violations MUST fail closed!
    legacy_cache_doc = {
        "schema_version": EXOGENOUS_SCHEMA_VERSION,
        "updated_ms": slot_ms,
        "series": {
            "qqq": [
                # Missing fetched_ms (legacy cache)
                {"observation_date": "2026-03-06", "value": "512.75", "available_ms": slot_ms - 10 * ONE_HOUR_MS}
            ],
            "stablecoin_supply": [
                # Violates available_ms <= fetched_ms (pre-close fetch!)
                {
                    "observation_date": "2026-03-07",
                    "value": "215000000000",
                    "available_ms": slot_ms - 5 * ONE_HOUR_MS,
                    "fetched_ms": slot_ms - 6 * ONE_HOUR_MS,
                }
            ],
            "btc_etf_net_flow_musd": [
                # Violates fetched_ms <= updated_ms
                {
                    "observation_date": "2026-03-06",
                    "value": "125.4",
                    "available_ms": slot_ms - 10 * ONE_HOUR_MS,
                    "fetched_ms": slot_ms + 1,
                }
            ],
        },
        "source_status": {},
    }
    snap_legacy, st_legacy = build_s2_snapshot_from_cache(legacy_cache_doc, as_of_ms=slot_ms)
    for key in REQUIRED_S2_SERIES_WAVE0:
        assert snap_legacy.latest_fresh(key, slot_ms) is None
        assert st_legacy["dropped_unverified_counts"][key] == 1
    assert st_legacy["all_required_fresh"] is False

    # D. 120h staleness cutoff boundary + future point exclusion.
    at_120h = slot_ms - DEFAULT_S2_MAX_STALENESS_MS
    over_120h = slot_ms - DEFAULT_S2_MAX_STALENESS_MS - 1
    boundary_doc = {
        "schema_version": EXOGENOUS_SCHEMA_VERSION,
        "updated_ms": slot_ms,
        "series": {
            "qqq": [
                {
                    "observation_date": "2026-03-03",
                    "value": "500.0",
                    "available_ms": at_120h,
                    "fetched_ms": at_120h + 1000,
                }
            ],
            "stablecoin_supply": [
                {
                    "observation_date": "2026-03-02",
                    "value": "210000000000",
                    "available_ms": over_120h,
                    "fetched_ms": over_120h + 1000,
                }
            ],
            "btc_etf_net_flow_musd": [
                {
                    "observation_date": "2026-03-09",
                    "value": "999.0",
                    "available_ms": slot_ms + ONE_HOUR_MS,  # future -> excluded causally!
                    "fetched_ms": slot_ms + ONE_HOUR_MS,
                }
            ],
        },
        "source_status": {},
    }
    # Use updated_ms >= future fetched_ms to prove causal as_of_ms check drops future point.
    boundary_doc["updated_ms"] = slot_ms + 2 * ONE_HOUR_MS
    snap_b, st_b = build_s2_snapshot_from_cache(boundary_doc, as_of_ms=slot_ms)
    assert snap_b.latest_fresh("qqq", slot_ms) is not None
    assert st_b["series_status"]["qqq"] == "AVAILABLE"
    assert snap_b.latest_fresh("stablecoin_supply", slot_ms) is None
    assert st_b["series_status"]["stablecoin_supply"] == "STALE"
    assert snap_b.latest_fresh("btc_etf_net_flow_musd", slot_ms) is None
    assert st_b["dropped_future_counts"]["btc_etf_net_flow_musd"] == 1
    assert st_b["series_status"]["btc_etf_net_flow_musd"] == "UNAVAILABLE"

    # Also confirm collector write + reload with partial 503 preserves verified series.
    partial_root = tmp_path / "s2_partial"
    collector = S2ExogenousCollector(
        partial_root, transport=_make_s2_transport(fail_keys={"btc_etf_net_flow_musd"})
    )
    collector.collect_once(now_ms=slot_ms)
    partial_feed = MarketFeedV2(
        state_root=partial_root,
        symbols=("BTCUSDT",),
        warmup_hours=2,
        transport=httpx.MockTransport(venue),
        exogenous_cache_path=collector.cache_path,
        clock=clock.now,
        sampler=clock.sample,
        sleep=lambda _: None,
    )
    with partial_feed.client:
        p_snap, p_st = partial_feed.load_s2_snapshot(slot_ms, refresh_if_due=False)
    assert p_snap.latest_fresh("qqq", slot_ms) is not None
    assert p_snap.latest_fresh("stablecoin_supply", slot_ms) is not None
    assert p_snap.latest_fresh("btc_etf_net_flow_musd", slot_ms) is None
    assert "btc_etf_net_flow_musd" in p_st["source_errors"]


# ----------------------------------------------------------------------
# 5. Live venue_rules_sync.py Binding (exchangeInfo + leverageBracket)
# ----------------------------------------------------------------------


def test_venue_rules_sync_binding_exchange_info_and_leverage_brackets(tmp_path: Path) -> None:
    slot_ms = DEV_SLOT_MS
    clock = FakeClock(wall_ms=slot_ms + 5_000)
    venue = SyntheticV4BinanceVenue(clock)
    rules_path = tmp_path / "venue_rules_v1.json"

    feed = MarketFeedV2(
        state_root=tmp_path / "rules_state",
        symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        warmup_hours=2,
        refresh_ms=60_000,
        transport=httpx.MockTransport(venue),
        leverage_brackets_payload=_sample_leverage_brackets(),
        venue_rules_snapshot_path=rules_path,
        clock=clock.now,
        sampler=clock.sample,
        sleep=lambda _: None,
    )
    with feed.client:
        snapshot = feed.ensure_filters()
        assert rules_path.is_file()
        sealed = load_venue_rules_snapshot(rules_path)
        assert sealed == snapshot

        btc_filter = feed.resolve_filter("BTCUSDT", slot_ms)
        assert btc_filter is not None and btc_filter.tick_size == Decimal("0.10")
        btc_brackets = feed.resolve_margin_brackets("BTCUSDT", slot_ms)
        assert btc_brackets is not None
        assert resolve_margin_tier(btc_brackets, "60000") == (
            Decimal("0.01"),
            Decimal("0.005"),
            Decimal("50"),
        )
        specs_map = feed.venue_rules.filter_specs_map(clock.now())
        assert specs_map["ETHUSDT"]["min_notional"] == Decimal("20")

        frame, _, _ = feed.build_slot(slot_ms, latest=False, include_5m=False, fetch_funding=False)
        _assert_no_floats(frame)
        assert frame.context["venue_rules"]["filter_symbols"] == ("BTCUSDT", "ETHUSDT", "SOLUSDT")
        assert frame.context["venue_rules"]["margin_bracket_symbols"] == (
            "BTCUSDT",
            "ETHUSDT",
            "SOLUSDT",
        )

        # TTL expiration fails closed to None until refreshed.
        clock.advance(65_000)
        assert feed.resolve_filter("BTCUSDT", slot_ms) is None
        assert feed.resolve_margin_brackets("BTCUSDT", slot_ms) is None

    # Non-TRADING symbol fails closed with StaleFilters.
    broken_venue = SyntheticV4BinanceVenue(clock, non_trading_symbol="SOLUSDT")
    broken_feed = MarketFeedV2(
        state_root=tmp_path / "rules_broken",
        symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        warmup_hours=2,
        transport=httpx.MockTransport(broken_venue),
        clock=clock.now,
        sampler=clock.sample,
        sleep=lambda _: None,
    )
    with broken_feed.client, pytest.raises(StaleFilters, match="PILOT_EXCHANGE_INFO_UNAVAILABLE"):
        broken_feed.ensure_filters()


# ----------------------------------------------------------------------
# 6. Holdout Wall Guard (DEV/replay >= 2026-05-01 UTC & Default Overlap)
# ----------------------------------------------------------------------


def test_holdout_wall_guard_blocks_dev_replay_and_default_overlap_zero_network_calls(
    tmp_path: Path,
) -> None:
    # A. DEV/replay mode MUST block >= 2026-05-01 UTC unconditionally (even with allow_holdout_warmup=True!).
    for blocked_slot in (
        HOLDOUT_START_MS,  # exact 2026-05-01T00:00:00Z
        HOLDOUT_START_MS + ONE_HOUR_MS,
        HOLDOUT_END_MS + 3000 * ONE_HOUR_MS,  # far future post-holdout still blocked in DEV/replay!
    ):
        clock = FakeClock(wall_ms=blocked_slot + 5_000)
        venue = SyntheticV4BinanceVenue(clock)
        feed = MarketFeedV2(
            state_root=tmp_path / f"dev_blocked_{blocked_slot}",
            symbols=("BTCUSDT",),
            warmup_hours=4,
            replay_dev_mode=True,
            allow_holdout_warmup=True,  # ignored in replay_dev_mode!
            transport=httpx.MockTransport(venue),
            clock=clock.now,
            sampler=clock.sample,
            sleep=lambda _: None,
        )
        with feed.client, pytest.raises(HoldoutWarmupLocked, match="DEV_REPLAY_HOLDOUT_LOCKED"):
            feed.build_slot(blocked_slot, latest=False, include_5m=False, fetch_funding=False)
        assert not [c for c in venue.calls if c[0] in (KLINES, PREMIUM_KLINES)]

    # Just before 2026-05-01 UTC (2026-04-30T23:00:00Z) is permitted in DEV/replay mode!
    pre_holdout_slot = HOLDOUT_START_MS - ONE_HOUR_MS
    clock_ok = FakeClock(wall_ms=pre_holdout_slot + 5_000)
    venue_ok = SyntheticV4BinanceVenue(clock_ok)
    feed_dev_ok = MarketFeedV2(
        state_root=tmp_path / "dev_allowed",
        symbols=("BTCUSDT",),
        warmup_hours=4,
        replay_dev_mode=True,
        transport=httpx.MockTransport(venue_ok),
        clock=clock_ok.now,
        sampler=clock_ok.sample,
        sleep=lambda _: None,
    )
    with feed_dev_ok.client:
        frame_ok, _, _ = feed_dev_ok.build_slot(
            pre_holdout_slot, latest=False, include_5m=False, fetch_funding=False
        )
    assert frame_ok.bar_cutoff_ms == pre_holdout_slot
    assert frame_ok.bars["BTCUSDT"]["1h"][-1].end_ms == pre_holdout_slot

    # B. Default live mode (locked): 1440h warmup overlapping [2026-05-01, 2026-12-20) blocked with 0 kline calls!
    overlap_slot = HOLDOUT_END_MS + 720 * ONE_HOUR_MS  # 30 days after end -> 60d warmup enters Holdout!
    clock_ov = FakeClock(wall_ms=overlap_slot + 5_000)
    venue_ov = SyntheticV4BinanceVenue(clock_ov)
    feed_ov = MarketFeedV2(
        state_root=tmp_path / "default_overlap",
        symbols=("BTCUSDT",),
        warmup_hours=DEFAULT_WARMUP_HOURS,
        allow_holdout_warmup=False,
        transport=httpx.MockTransport(venue_ov),
        clock=clock_ov.now,
        sampler=clock_ov.sample,
        sleep=lambda _: None,
    )
    with feed_ov.client, pytest.raises(HoldoutWarmupLocked, match="PILOT_HOLDOUT_WARMUP_LOCKED"):
        feed_ov.build_slot(overlap_slot, latest=False, include_5m=False, fetch_funding=False)
    assert not [c for c in venue_ov.calls if c[0] in (KLINES, PREMIUM_KLINES)]

    # Strictly post-Holdout after full 1440h + 5m anchor clears HOLDOUT_END_MS -> allowed!
    clear_slot = HOLDOUT_END_MS + (DEFAULT_WARMUP_HOURS + 1) * ONE_HOUR_MS
    clock_cl = FakeClock(wall_ms=clear_slot + 5_000)
    venue_cl = SyntheticV4BinanceVenue(clock_cl)
    feed_cl = MarketFeedV2(
        state_root=tmp_path / "post_holdout_clear",
        symbols=("BTCUSDT",),
        warmup_hours=DEFAULT_WARMUP_HOURS,
        allow_holdout_warmup=False,
        transport=httpx.MockTransport(venue_cl),
        clock=clock_cl.now,
        sampler=clock_cl.sample,
        sleep=lambda _: None,
    )
    with feed_cl.client:
        bars_cl = feed_cl.warmup_hourly_features(clear_slot)
    assert len(bars_cl["BTCUSDT"]) == DEFAULT_WARMUP_HOURS


# ----------------------------------------------------------------------
# 7. pilot1_feed.py Backward Compatibility & Factory Hook
# ----------------------------------------------------------------------


def test_pilot1_feed_v1_backward_compat_and_v2_factory_hook(tmp_path: Path) -> None:
    assert PREMIUM_KLINES in pilot1_feed.PUBLIC_ROUTES
    clock = FakeClock(wall_ms=DEV_SLOT_MS + 5_000)
    venue = SyntheticV4BinanceVenue(clock)

    v1 = create_pilot_feed(
        "v1",
        transport=httpx.MockTransport(venue),
        clock=clock.now,
        sampler=clock.sample,
        sleep=lambda _: None,
    )
    assert isinstance(v1, BinancePilotFeed)
    v1.client.close()

    v2 = create_pilot_feed(
        "v2",
        state_root=tmp_path / "factory_v2",
        symbols=("BTCUSDT",),
        warmup_hours=2,
        include_4h=True,
        warmup_4h=4,
        transport=httpx.MockTransport(venue),
        clock=clock.now,
        sampler=clock.sample,
        sleep=lambda _: None,
    )
    assert isinstance(v2, MarketFeedV2)
    with v2.client:
        frame, _, _ = v2.build_slot(DEV_SLOT_MS, latest=False, fetch_funding=False)
    assert set(frame.bars["BTCUSDT"]) == {"1h", "5m", "4h"}
    assert len(frame.bars["BTCUSDT"]["4h"]) == 4

    is_transient, code, reason = classify_poll_error(S2UnavailableError("S2_REQUIRED_SERIES_UNAVAILABLE:qqq"))
    assert is_transient is True and code == "PILOT_FEED_FAILED" and "qqq" in reason


# ----------------------------------------------------------------------
# 8. Seam Fix 1: Exact gk_5m Parity, Canonical String, Cache Round-Trip & Legacy DB Migration
# ----------------------------------------------------------------------


def test_gk_5m_exact_studio_parity_edge_cases_and_legacy_sqlite_migration(tmp_path: Path) -> None:
    import sqlite3

    from quant_core.plugins.sp2_portfolio_core import compute_gk_from_ohlc
    from quant_core.strategy_v2 import DECIMAL_STR_RE, format_canonical_decimal

    h_open = DEV_SLOT_MS - ONE_HOUR_MS
    h_end = DEV_SLOT_MS

    # A. Exact 0-diff parity vs sp2_portfolio_core.compute_gk_from_ohlc / build_ref_panel_v2.py
    #    including prior-hour anchor bar (must be ignored), forming future bar (must be ignored),
    #    duplicate open_ms (keep latest), and scientific notation string input.
    bars_5m: list[dict[str, Any]] = [
        # Prior-hour anchor bar (should NOT contribute to gk_5m of [h_open, h_end])
        {
            "open_ms": h_open - FIVE_MIN_MS,
            "end_ms": h_open,
            "open": "100",
            "high": "200",
            "low": "50",
            "close": "100",
        },
        # Duplicate bar for k=0 (superseded by the later entry below)
        {
            "open_ms": h_open,
            "end_ms": h_open + FIVE_MIN_MS,
            "open": "100",
            "high": "300",
            "low": "10",
            "close": "100",
        },
    ]
    expected_ref = 0.0
    for k in range(12):
        o_ms = h_open + k * FIVE_MIN_MS
        o = Decimal("50000") + Decimal(k * 10)
        c = o + (Decimal("25") if k % 2 == 0 else Decimal("-18"))
        h = max(o, c) + Decimal("14.5")
        low_p = min(o, c) - Decimal("11.25")
        # Include scientific notation string on k=3 to verify canonical parsing without floats.
        bars_5m.append(
            {
                "open_ms": o_ms,
                "end_ms": o_ms + FIVE_MIN_MS,
                "open": f"{o:.4E}" if k == 3 else str(o),
                "high": str(h),
                "low": str(low_p),
                "close": str(c),
            }
        )
        expected_ref += compute_gk_from_ohlc(float(o), float(h), float(low_p), float(c))

    # Forming / future bar outside [h_open, h_end] MUST be ignored!
    bars_5m.append(
        {
            "open_ms": h_end,
            "end_ms": h_end + FIVE_MIN_MS,
            "open": "50000",
            "high": "999999",
            "low": "1",
            "close": "50000",
        }
    )

    gk_dec = compute_hourly_gk_variance(bars_5m, hour_open_ms=h_open, hour_end_ms=h_end)
    gk_str = format_canonical_decimal(gk_dec)
    assert gk_str is not None
    assert DECIMAL_STR_RE.fullmatch(gk_str) is not None
    assert "e" not in gk_str.lower()
    assert abs(float(gk_dec) - expected_ref) < 1e-15

    # B. Edge cases: H == L == O == C -> exact "0"; <12 bars -> FeedGap; binary float -> rejected.
    flat_bars = [
        {
            "open_ms": h_open + k * FIVE_MIN_MS,
            "end_ms": h_open + (k + 1) * FIVE_MIN_MS,
            "open": "2500",
            "high": "2500",
            "low": "2500",
            "close": "2500",
        }
        for k in range(12)
    ]
    gk_flat = compute_hourly_gk_variance(flat_bars, hour_open_ms=h_open, hour_end_ms=h_end)
    assert gk_flat == Decimal("0")
    assert format_canonical_decimal(gk_flat) == "0"

    with pytest.raises(market_feed_v2.FeedGap, match="INCOMPLETE_5M_WINDOW"):
        compute_hourly_gk_variance(flat_bars[:11], hour_open_ms=h_open, hour_end_ms=h_end)

    float_bars = [dict(flat_bars[0], high=2501.5), *flat_bars[1:]]
    with pytest.raises(Exception, match="BINARY_FLOAT_FORBIDDEN"):
        compute_hourly_gk_variance(float_bars, hour_open_ms=h_open, hour_end_ms=h_end)

    # C. Phase A P3 hygiene: reject JSON NaN/Infinity and malformed kline OHLC (high < low).
    with pytest.raises(ValueError, match="NON_FINITE_JSON_CONSTANT"):
        market_feed_v2._loads_no_float('{"x": NaN}')
    with pytest.raises(ValueError, match="NON_FINITE_JSON_CONSTANT"):
        market_feed_v2._loads_no_float('{"x": Infinity}')
    with pytest.raises(ValueError, match="INVALID_KLINE_OHLC_ENVELOPE"):
        parse_binance_kline_row(
            [h_open, "100", "95", "105", "100", "10", h_end - 1, "1000", 5, "5", "500", "0"],
            width_ms=ONE_HOUR_MS,
            cutoff_ms=h_end,
        )

    # D. Legacy SQLite DB migration (table created WITHOUT gk_5m column) + DELETE journal + auto backfill!
    legacy_root = tmp_path / "legacy_migration_state"
    legacy_root.mkdir(parents=True, exist_ok=True)
    legacy_db_path = legacy_root / market_feed_v2.FEATURE_CACHE_DB
    with sqlite3.connect(legacy_db_path) as db:
        db.execute("PRAGMA journal_mode=DELETE")
        db.execute(f"PRAGMA application_id={FEATURE_CACHE_APP_ID}")
        db.execute(f"PRAGMA user_version={FEATURE_CACHE_USER_VERSION}")
        db.execute(
            """
            CREATE TABLE hourly_feature_bars_v2 (
                symbol TEXT NOT NULL,
                open_ms INTEGER NOT NULL,
                end_ms INTEGER NOT NULL,
                open TEXT NOT NULL,
                high TEXT NOT NULL,
                low TEXT NOT NULL,
                close TEXT NOT NULL,
                volume TEXT NOT NULL,
                quote_volume TEXT NOT NULL,
                taker_buy_volume TEXT NOT NULL,
                taker_sell_volume TEXT NOT NULL,
                rv_5m TEXT,
                up_rv_5m TEXT,
                dn_rv_5m TEXT,
                prem_mean TEXT,
                tradable INTEGER NOT NULL DEFAULT 1,
                source_json TEXT NOT NULL,
                PRIMARY KEY (symbol, open_ms)
            ) WITHOUT ROWID
            """
        )
        db.execute(
            """
            INSERT INTO hourly_feature_bars_v2 VALUES (
                'BTCUSDT', ?, ?, '50000', '50100', '49900', '50050', '150',
                '7507500', '88.5', '61.5', '0.0001', '0.00006', '0.00004', '0.00001',
                1, '{"finality":"COMPLETE"}'
            )
            """,
            (h_open, h_end),
        )
        db.commit()

    # Open migrated cache twice -> idempotent migration, DELETE journal preserved, legacy row intact!
    migrated = HourlyFeatureCacheV2(legacy_db_path)
    migrated_again = HourlyFeatureCacheV2(legacy_db_path)
    assert migrated.journal_mode() == "delete"
    assert migrated_again.journal_mode() == "delete"

    with sqlite3.connect(legacy_db_path) as db:
        cols = {row[1] for row in db.execute("PRAGMA table_info(hourly_feature_bars_v2)").fetchall()}
        assert "gk_5m" in cols

    loaded_legacy = migrated.load_range("BTCUSDT", h_open, h_end)
    assert h_open in loaded_legacy and "gk_5m" not in loaded_legacy[h_open].source
    # require_features=True detects missing gk_5m and triggers clean backfill!
    assert migrated.load_contiguous_window("BTCUSDT", h_end, 1, require_features=True) is None
    assert migrated.missing_hour_ranges("BTCUSDT", h_open, h_end, require_features=True) == [
        (h_open, h_open)
    ]

    # MarketFeedV2 automatically backfills gk_5m into the migrated DB and caches it cleanly!
    clock = FakeClock(wall_ms=h_end + 5_000)
    venue = SyntheticV4BinanceVenue(clock)
    feed = MarketFeedV2(
        state_root=legacy_root,
        symbols=("BTCUSDT",),
        warmup_hours=2,
        transport=httpx.MockTransport(venue),
        clock=clock.now,
        sampler=clock.sample,
        sleep=lambda _: None,
    )
    with feed.client:
        bars = feed.warmup_hourly_features(h_end)["BTCUSDT"]
    assert len(bars) == 2
    for b in bars:
        assert type(b.source["gk_5m"]) is str
        assert DECIMAL_STR_RE.fullmatch(b.source["gk_5m"]) is not None
        assert Decimal(b.source["gk_5m"]) > Decimal("0")

    # Verify SQLite column gk_5m itself is populated and matches bar.source["gk_5m"] after round-trip!
    with sqlite3.connect(legacy_db_path) as db:
        db_vals = db.execute(
            "SELECT open_ms, gk_5m FROM hourly_feature_bars_v2 WHERE symbol='BTCUSDT' ORDER BY open_ms"
        ).fetchall()
    assert len(db_vals) == 2
    assert [v[1] for v in db_vals] == [b.source["gk_5m"] for b in bars]
    reloaded = migrated.load_contiguous_window("BTCUSDT", h_end, 2, require_features=True)
    assert reloaded is not None
    assert [b.source["gk_5m"] for b in reloaded] == [b.source["gk_5m"] for b in bars]


def test_r1_f4_api_json_parsers_preserve_baseline_malformed_input_semantics(tmp_path: Path) -> None:
    """R1-F4 regression: preserve exact a77e8cc JSON parser behavior across API helpers."""
    from quant_api import exogenous_feed, venue_rules_sync
    from quant_api.feed_v2 import parsers as feed_parsers

    # 1. exogenous_feed: extra NaN outside events does not raise (matches baseline json.loads),
    #    while duplicate keys still raise ValueError and floats stay canonical strings.
    cal = exogenous_feed._parse_json_preserve_decimals('{"events": [], "extra": NaN, "num": 1.25}')
    assert cal["events"] == []
    assert cal["num"] == "1.25"
    with pytest.raises(ValueError, match="Duplicate JSON key"):
        exogenous_feed._parse_json_preserve_decimals('{"a": 1, "a": 2}')

    # 2. venue_rules_sync: _load_json_file preserves baseline NaN handling while rejecting duplicates.
    vf = tmp_path / "venue.json"
    vf.write_text('{"symbols": [], "extra": NaN, "step": 0.001}', encoding="utf-8")
    loaded = venue_rules_sync._load_json_file(vf)
    assert loaded["symbols"] == []
    assert loaded["step"] == "0.001"
    vf_dup = tmp_path / "venue_dup.json"
    vf_dup.write_text('{"a": 1, "a": 2}', encoding="utf-8")
    with pytest.raises(venue_rules_sync.FilterResolutionError, match="Duplicate JSON key"):
        venue_rules_sync._load_json_file(vf_dup)

    # 3. feed_v2.parsers._loads_no_float: last-value-wins on duplicate keys (baseline),
    #    while rejecting NaN/Infinity and preserving floats as strings.
    parsed = feed_parsers._loads_no_float('{"symbol": "ETHUSDT", "symbol": "BTCUSDT", "px": 1.5}')
    assert parsed["symbol"] == "BTCUSDT"
    assert parsed["px"] == "1.5"
    with pytest.raises(ValueError, match="NON_FINITE_JSON_CONSTANT"):
        feed_parsers._loads_no_float('{"x": NaN}')
