"""Offline tests for H3: EXOGENOUS_S2_LIVE_V1 calendar, collector, and context."""

from __future__ import annotations

import ast
import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
from quant_api import exogenous_calendar, exogenous_feed
from quant_api.exogenous_calendar import (
    compute_macro_event_flags,
    is_nyse_trading_day,
    nyse_close_available_ms,
    nyse_early_closes,
    nyse_holidays,
    nyse_session_bounds_ms,
)
from quant_api.exogenous_feed import (
    ALL_SERIES_KEYS,
    EXOGENOUS_SCHEMA_VERSION,
    YAHOO_SERIES,
    S2ExogenousCollector,
    build_exogenous_context,
    load_exogenous_cache,
)

from quant_core.strategy_v2 import CrossAssetFrameV2

REPO_ROOT = Path(__file__).resolve().parents[2]
GEN_ID = "a" * 64
PUB_SHA = "b" * 64


def _assert_no_floats(value: Any, path: str = "root") -> None:
    assert not isinstance(value, float), f"Unexpected binary float at {path}: {value!r}"
    if isinstance(value, dict):
        for k, v in value.items():
            _assert_no_floats(v, f"{path}.{k}")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _assert_no_floats(item, f"{path}[{idx}]")


def _utc_ms(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=UTC).timestamp()) * 1000


def _yahoo_fixture(ts_secs: list[int], closes: list[float | None]) -> str:
    return json.dumps(
        {
            "chart": {
                "result": [
                    {
                        "timestamp": ts_secs,
                        "indicators": {"quote": [{"close": closes}]},
                    }
                ],
                "error": None,
            }
        }
    )


def _defillama_fixture() -> str:
    ts_day1 = _utc_ms(2026, 12, 22, 0, 0) // 1000
    ts_day2 = _utc_ms(2026, 12, 23, 0, 0) // 1000
    return json.dumps(
        [
            {"date": str(ts_day1), "totalCirculatingUSD": {"peggedUSD": 195123456789.42}},
            {"date": str(ts_day2), "totalCirculatingUSD": {"peggedUSD": 195800000000.15}},
        ]
    )


def _farside_html_fixture() -> str:
    return """
    <html><body>
      <table>
        <thead>
          <tr><th>Date</th><th>IBIT</th><th>FBTC</th><th>Total</th></tr>
        </thead>
        <tbody>
          <tr><td>21 Dec 2026</td><td>100.5</td><td>(20.0)</td><td>80.5</td></tr>
          <tr><td>22 Dec 2026</td><td>(50.2)</td><td>(10.3)</td><td>(60.5)</td></tr>
          <tr><td>23 Dec 2026</td><td>-</td><td>-</td><td>-</td></tr>
        </tbody>
      </table>
    </body></html>
    """


def test_exogenous_modules_never_import_quant_research() -> None:
    for mod in (exogenous_calendar, exogenous_feed):
        path = Path(mod.__file__ or "")
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] != "quant_research"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] != "quant_research"


def test_nyse_calendar_rule_7_2_early_closes_and_dst() -> None:
    # NYSE Rule 7.2: when Jan 1 is Saturday (2022, 2028), Friday Dec 31 is NOT closed.
    assert date(2022, 1, 1).weekday() == 5
    assert date(2021, 12, 31) not in nyse_holidays(2021)
    assert is_nyse_trading_day(date(2021, 12, 31)) is True
    assert date(2028, 1, 1).weekday() == 5
    assert date(2027, 12, 31) not in nyse_holidays(2027)
    assert is_nyse_trading_day(date(2027, 12, 31)) is True

    # When Jan 1 is Sunday (2023), Monday Jan 2 IS observed holiday.
    assert date(2023, 1, 2) in nyse_holidays(2023)
    assert is_nyse_trading_day(date(2023, 1, 2)) is False

    # 2026 early closes: July 3 (Fri before Sat Jul 4 is observed holiday -> NOT early close),
    # Black Friday (Nov 27), Dec 24 (Thu before Fri Dec 25 -> early close).
    early_2026 = nyse_early_closes(2026)
    assert date(2026, 7, 3) in nyse_holidays(2026)  # observed Independence Day
    assert date(2026, 7, 3) not in early_2026
    assert date(2026, 11, 27) in early_2026
    assert date(2026, 12, 24) in early_2026

    # Early close 13:00 EST = 18:00 UTC, available = 18:30 UTC
    bounds_xmas_eve = nyse_session_bounds_ms(date(2026, 12, 24))
    assert bounds_xmas_eve == (_utc_ms(2026, 12, 24, 14, 30), _utc_ms(2026, 12, 24, 18, 0))
    assert nyse_close_available_ms(date(2026, 12, 24), 30) == _utc_ms(2026, 12, 24, 18, 30)

    # DST Spring Forward 2026-03-08: Fri 2026-03-06 is EST (21:00 UTC), Mon 2026-03-09 is EDT (20:00 UTC)
    assert nyse_session_bounds_ms(date(2026, 3, 6)) == (
        _utc_ms(2026, 3, 6, 14, 30),
        _utc_ms(2026, 3, 6, 21, 0),
    )
    assert nyse_close_available_ms(date(2026, 3, 6), 30) == _utc_ms(2026, 3, 6, 21, 30)
    assert nyse_session_bounds_ms(date(2026, 3, 9)) == (
        _utc_ms(2026, 3, 9, 13, 30),
        _utc_ms(2026, 3, 9, 20, 0),
    )
    assert nyse_close_available_ms(date(2026, 3, 9), 30) == _utc_ms(2026, 3, 9, 20, 30)

    # DST Fall Back 2026-11-01: Fri 2026-10-30 is EDT (20:00 UTC), Mon 2026-11-02 is EST (21:00 UTC)
    assert nyse_close_available_ms(date(2026, 10, 30), 30) == _utc_ms(2026, 10, 30, 20, 30)
    assert nyse_close_available_ms(date(2026, 11, 2), 30) == _utc_ms(2026, 11, 2, 21, 30)

    # Weekend / holiday / special closure (2025-01-09 National Day of Mourning) return None
    assert date(2025, 1, 9) in nyse_holidays(2025)
    assert is_nyse_trading_day(date(2025, 1, 9)) is False
    assert nyse_session_bounds_ms(date(2025, 1, 9)) is None
    assert nyse_session_bounds_ms(date(2026, 12, 25)) is None
    assert nyse_close_available_ms(date(2026, 12, 25), 30) is None


def test_macro_event_flags_causal_zero_floats(tmp_path: Path) -> None:
    events = [
        {"event_type": "FOMC", "scheduled_ms": _utc_ms(2026, 12, 23, 19, 0)},
        {"event_type": "CPI", "scheduled_ms": _utc_ms(2026, 12, 22, 13, 30)},
        {"event_type": "NFP", "scheduled_ms": _utc_ms(2027, 1, 8, 13, 30)},
    ]
    flags = compute_macro_event_flags(_utc_ms(2026, 12, 23, 12, 0), events)
    _assert_no_floats(flags)
    assert flags["fomc_within_24h"] is True
    assert flags["cpi_post_24h"] is True
    assert flags["nfp_within_24h"] is False
    assert flags["macro_event_day"] is True
    assert flags["next_event_type"] == "FOMC"
    assert flags["hours_to_next_event"] == "7"
    assert flags["active_event_types"] == ["CPI", "FOMC"]

    # Exact release boundary (delta_ms == 0) aligns with studio macro_event_features: post window.
    at_release = compute_macro_event_flags(_utc_ms(2026, 12, 23, 19, 0), events)
    assert at_release["fomc_within_24h"] is False
    assert at_release["fomc_post_24h"] is True
    assert at_release["next_event_type"] == "NFP"

    # Optional available_ms strictly hides unreleased calendar entries until available_ms <= as_of_ms.
    macro_file = tmp_path / "macro_calendar.json"
    fomc_ms = _utc_ms(2026, 12, 23, 19, 0)
    avail_ms = _utc_ms(2026, 12, 23, 15, 0)
    macro_file.write_text(
        json.dumps([{"event_type": "FOMC", "scheduled_ms": fomc_ms, "available_ms": avail_ms}]),
        encoding="utf-8",
    )
    loaded = exogenous_feed.load_macro_calendar(macro_file)
    assert loaded[0]["available_ms"] == avail_ms
    before_avail = compute_macro_event_flags(avail_ms - 1, loaded)
    assert before_avail["fomc_within_24h"] is False
    assert before_avail["macro_event_day"] is False
    assert before_avail["next_event_type"] is None
    at_avail = compute_macro_event_flags(avail_ms, loaded)
    assert at_avail["fomc_within_24h"] is True
    assert at_avail["next_event_type"] == "FOMC"


def test_collector_full_parity_fault_isolation_and_cross_asset_frame(tmp_path: Path) -> None:
    macro_path = tmp_path / "exogenous" / "macro_calendar.json"
    macro_path.parent.mkdir(parents=True, exist_ok=True)
    macro_path.write_text(
        json.dumps([{"event_type": "FOMC", "scheduled_ms": _utc_ms(2026, 12, 24, 19, 0)}]),
        encoding="utf-8",
    )

    ts_mon = _utc_ms(2026, 12, 21, 14, 30) // 1000
    ts_tue = _utc_ms(2026, 12, 22, 14, 30) // 1000
    yahoo_values = {
        "SPY": 598.25,
        "QQQ": 512.75,
        "%5EVIX": 16.4,
        "DX-Y.NYB": 107.12,
        "%5ETNX": 4.35,
        "COIN": 281.9,
        "MSTR": 392.4,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.host == "query1.finance.yahoo.com":
            for enc_sym, val in yahoo_values.items():
                if f"/chart/{enc_sym}" in url:
                    return httpx.Response(200, text=_yahoo_fixture([ts_mon, ts_tue], [val - 1, val]))
        if url == exogenous_feed.DEFILLAMA_STABLECOIN_URL:
            return httpx.Response(200, text=_defillama_fixture())
        if url == exogenous_feed.FARSIDE_BTC_ETF_URL:
            return httpx.Response(200, text=_farside_html_fixture())
        return httpx.Response(404, text="not found")

    collector = S2ExogenousCollector(
        tmp_path,
        transport=httpx.MockTransport(handler),
    )
    as_of = _utc_ms(2026, 12, 23, 12, 0)
    cache_doc = collector.collect_once(now_ms=as_of)
    _assert_no_floats(cache_doc)

    # Atomic cache file created under <state_root>/exogenous/s2_cache.json
    cache_file = tmp_path / "exogenous" / "s2_cache.json"
    assert cache_file.is_file()
    reloaded = load_exogenous_cache(cache_file)
    _assert_no_floats(reloaded)
    assert set(reloaded["series"]) == set(ALL_SERIES_KEYS)
    assert set(YAHOO_SERIES).issubset(set(reloaded["series"]))

    # Verify exact causal availability timestamps
    spy_tue = next(p for p in reloaded["series"]["spy"] if p["observation_date"] == "2026-12-22")
    assert spy_tue["available_ms"] == nyse_close_available_ms(date(2026, 12, 22), 30)
    assert spy_tue["value"] == "598.25"
    assert spy_tue["fetched_ms"] == as_of

    defi_day1 = next(
        p for p in reloaded["series"]["stablecoin_supply"] if p["observation_date"] == "2026-12-22"
    )
    assert defi_day1["available_ms"] == _utc_ms(2026, 12, 22, 0, 0) + 25 * 3_600_000
    assert defi_day1["value"] == "195123456789.42"

    etf_tue = next(
        p for p in reloaded["series"]["btc_etf_net_flow_musd"] if p["observation_date"] == "2026-12-22"
    )
    assert etf_tue["available_ms"] == _utc_ms(2026, 12, 23, 6, 0)
    assert etf_tue["value"] == "-60.5"

    # Build causal context at as_of = 2026-12-23T12:00Z
    ctx = build_exogenous_context(as_of, reloaded)
    _assert_no_floats(ctx)
    assert ctx["schema_version"] == EXOGENOUS_SCHEMA_VERSION
    assert ctx["freshness_status"] == "AVAILABLE"
    assert ctx["series"]["btc_etf_net_flow_musd"]["value"] == "-60.5"
    assert ctx["series"]["stablecoin_supply"]["value"] == "195123456789.42"  # day2 not available until 24T01:00Z!
    assert ctx["macro"]["fomc_within_24h"] is False  # 31h away

    # Strictly enforce available_ms <= as_of_ms: before 2026-12-23T06:00Z, ETF must fall back to 21 Dec (avail 22T06:00Z)
    earlier_ctx = build_exogenous_context(_utc_ms(2026, 12, 23, 5, 59), reloaded)
    assert earlier_ctx["series"]["btc_etf_net_flow_musd"]["observation_date"] == "2026-12-21"
    assert earlier_ctx["series"]["btc_etf_net_flow_musd"]["value"] == "80.5"

    # Explicit STALE status (never silently masked)
    stale_ctx = build_exogenous_context(
        as_of,
        reloaded,
        max_staleness_hours_map={"btc_etf_net_flow_musd": 1},
    )
    assert stale_ctx["freshness_status"] == "DEGRADED"
    assert stale_ctx["series"]["btc_etf_net_flow_musd"]["status"] == "STALE"
    assert "btc_etf_net_flow_musd" in stale_ctx["stale_series"]

    # Verified compatible with CrossAssetFrameV2.context (zero floats enforced by CrossAssetFrameV2)
    frame = CrossAssetFrameV2(
        generation_id=GEN_ID,
        cycle_ms=as_of,
        bar_cutoff_ms=as_of,
        symbols=("BTCUSDT",),
        evidence_lane="PAPER_SIM",
        source_origin="offline_test",
        source_publication_sha256=PUB_SHA,
        bars={"BTCUSDT": {}},
        context={"exogenous": ctx},
    )
    assert frame.context["exogenous"]["schema_version"] == EXOGENOUS_SCHEMA_VERSION

    # Per-source fault isolation: DefiLlama 500 + Farside broken HTML preserve prior cached points
    def failing_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == exogenous_feed.DEFILLAMA_STABLECOIN_URL:
            return httpx.Response(500, text="boom")
        if url == exogenous_feed.FARSIDE_BTC_ETF_URL:
            return httpx.Response(200, text="<html>no tables</html>")
        return handler(request)

    collector_fail = S2ExogenousCollector(
        tmp_path,
        transport=httpx.MockTransport(failing_handler),
    )
    after_fail = collector_fail.collect_once(now_ms=as_of + 60_000)
    assert after_fail["source_status"]["spy"]["ok"] is True
    assert after_fail["source_status"]["stablecoin_supply"]["ok"] is False
    assert after_fail["source_status"]["btc_etf_net_flow_musd"]["ok"] is False
    # Day 2 (2026-12-23, avail 24T01:00Z > as_of) was dropped at ingest (N-INFRA-01); closed day 1 preserved.
    assert cache_doc["source_status"]["stablecoin_supply"]["dropped_unclosed_count"] == 1
    assert len(after_fail["series"]["stablecoin_supply"]) == 1
    assert len(after_fail["series"]["btc_etf_net_flow_musd"]) == 2


def test_exogenous_feed_cli_once(tmp_path: Path, capsys) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.host == "query1.finance.yahoo.com":
            return httpx.Response(503, text="offline")
        if url == exogenous_feed.DEFILLAMA_STABLECOIN_URL:
            return httpx.Response(200, text=_defillama_fixture())
        return httpx.Response(200, text=_farside_html_fixture())

    rc = exogenous_feed.main(
        [
            "--state-root",
            str(tmp_path),
            "--once",
            "--as-of-ms",
            str(_utc_ms(2026, 12, 23, 12, 0)),
        ],
        transport=httpx.MockTransport(handler),
    )
    assert rc == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["schema_version"] == EXOGENOUS_SCHEMA_VERSION
    assert summary["freshness_status"] == "DEGRADED"
    assert "spy" in summary["unavailable_series"]
    assert summary["source_status"]["stablecoin_supply"]["ok"] is True


def test_p2_parity_farside_url_special_closure_and_macro_boundaries(tmp_path: Path) -> None:
    # P2-1: Farside URL matches sealed exogenous_s2_v1 manifest (avoids 301/302 with follow_redirects=False)
    assert exogenous_feed.FARSIDE_BTC_ETF_URL == "https://farside.co.uk/bitcoin-etf-flow-all-data/"
    assert exogenous_feed._parse_farside_date("21 Dec 2026") == date(2026, 12, 21)

    # P2-2a: Special one-off NYSE closure 2025-01-09 matches studio/data/exogenous.py
    assert date(2025, 1, 9) in nyse_holidays(2025)
    assert is_nyse_trading_day(date(2025, 1, 9)) is False
    assert nyse_close_available_ms(date(2025, 1, 9), 30) is None

    # P2-2b: Macro delta_ms == 0 maps to post (not pre/next_event), and available_ms > as_of_ms is hidden
    t_rel = _utc_ms(2026, 12, 23, 19, 0)
    t_next = _utc_ms(2026, 12, 24, 13, 30)
    events = [
        {"event_type": "FOMC", "scheduled_ms": t_rel, "available_ms": t_rel - 3_600_000},
        {"event_type": "CPI", "scheduled_ms": t_next, "available_ms": t_rel - 3_600_000},
        # Future-known NFP on the same day MUST stay invisible until available_ms <= as_of_ms
        {
            "event_type": "NFP",
            "scheduled_ms": _utc_ms(2026, 12, 23, 20, 0),
            "available_ms": _utc_ms(2026, 12, 23, 19, 30),
        },
    ]
    flags_at_release = compute_macro_event_flags(t_rel, events)
    _assert_no_floats(flags_at_release)
    assert flags_at_release["fomc_within_24h"] is False
    assert flags_at_release["fomc_post_24h"] is True
    assert flags_at_release["cpi_within_24h"] is True
    assert flags_at_release["nfp_within_24h"] is False
    assert flags_at_release["next_event_type"] == "CPI"
    assert flags_at_release["next_event_ms"] == t_next

    # Once available_ms is reached, NFP becomes visible
    flags_after_avail = compute_macro_event_flags(_utc_ms(2026, 12, 23, 19, 30), events)
    assert flags_after_avail["nfp_within_24h"] is True
    assert flags_after_avail["next_event_type"] == "NFP"

    # load_macro_calendar preserves valid available_ms and rejects invalid available_ms
    cal_path = tmp_path / "macro_cal.json"
    cal_path.write_text(json.dumps(events), encoding="utf-8")
    loaded = exogenous_feed.load_macro_calendar(cal_path)
    assert all("available_ms" in row for row in loaded)
    assert any(row["event_type"] == "FOMC" and row["available_ms"] == t_rel - 3_600_000 for row in loaded)

    bad_cal_path = tmp_path / "macro_cal_bad.json"
    bad_cal_path.write_text(
        json.dumps([{"event_type": "FOMC", "scheduled_ms": t_rel, "available_ms": -1}]),
        encoding="utf-8",
    )
    try:
        exogenous_feed.load_macro_calendar(bad_cal_path)
        raise AssertionError("Expected ValueError for negative available_ms")
    except ValueError:
        pass


def test_harden_r1_n_infra_01_blocks_forming_intraday_bar_and_duplicate_keys(tmp_path: Path) -> None:
    # SOL-INFRA-02: duplicate JSON keys fail closed
    try:
        exogenous_feed._parse_json_preserve_decimals('{"a": "1", "a": "2"}')
        raise AssertionError("Expected ValueError for duplicate JSON key")
    except ValueError as exc:
        assert "Duplicate JSON key" in str(exc)

    # N-INFRA-01: intraday fetch at 2026-06-15T14:00Z (10:00 NY) MUST drop forming bar (avail=20:30Z)
    intraday_ms = _utc_ms(2026, 6, 15, 14, 0)
    prev_close_sec = _utc_ms(2026, 6, 12, 20, 0) // 1000  # Friday prior close (avail 20:30Z)
    forming_sec = intraday_ms // 1000

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "finance.yahoo.com" in url:
            body = json.dumps(
                {
                    "chart": {
                        "error": None,
                        "result": [
                            {
                                "timestamp": [prev_close_sec, forming_sec],
                                "indicators": {"quote": [{"close": [495.5, 500.0]}]},
                            }
                        ],
                    }
                }
            )
            return httpx.Response(200, text=body, headers={"Content-Type": "application/json"})
        if "llama.fi" in url:
            # One closed day (Jun 13 -> avail Jun 14 01:00Z) + one forming day (Jun 15 -> avail Jun 16 01:00Z)
            body = json.dumps(
                [
                    {"date": str(_utc_ms(2026, 6, 13, 0, 0) // 1000), "totalCirculatingUSD": {"peggedUSD": 190000000000}},
                    {"date": str(_utc_ms(2026, 6, 15, 0, 0) // 1000), "totalCirculatingUSD": {"peggedUSD": 199999999999}},
                ]
            )
            return httpx.Response(200, text=body, headers={"Content-Type": "application/json"})
        return httpx.Response(503, text="unavailable")

    collector = S2ExogenousCollector(
        state_root=tmp_path,
        transport=httpx.MockTransport(handler),
    )
    cache = collector.collect_once(now_ms=intraday_ms)
    assert cache["source_status"]["spy"]["ok"] is True
    assert cache["source_status"]["spy"]["dropped_unclosed_count"] == 1
    assert [p["observation_date"] for p in cache["series"]["spy"]] == ["2026-06-12"]
    assert cache["source_status"]["stablecoin_supply"]["dropped_unclosed_count"] == 1
    assert [p["observation_date"] for p in cache["series"]["stablecoin_supply"]] == ["2026-06-13"]

    # Even after 16:31 NY without a post-close refresh, the 10:00 AM forming bar MUST NOT appear
    after_close_ms = _utc_ms(2026, 6, 15, 20, 31)
    ctx = build_exogenous_context(after_close_ms, cache)
    assert ctx["series"]["spy"]["observation_date"] == "2026-06-12"
    assert ctx["series"]["spy"]["value"] == "495.5"



def test_upgrade_rejects_legacy_points_even_after_failed_refresh(tmp_path: Path) -> None:
    now = _utc_ms(2024, 1, 2, 14)
    close = _utc_ms(2024, 1, 2, 21, 30)
    collector = S2ExogenousCollector(
        tmp_path, transport=httpx.MockTransport(lambda _: httpx.Response(503))
    )
    collector.cache_path.parent.mkdir(parents=True)
    doc = exogenous_feed._empty_cache_doc()
    doc["updated_ms"] = now
    doc["series"]["spy"] = [
        {"observation_date": "2024-01-02", "value": "505", "available_ms": close}
    ]
    doc["source_status"]["spy"] = {"ok": True, "fetched_ms": now}
    collector.cache_path.write_text(json.dumps(doc), encoding="utf-8")

    assert build_exogenous_context(close + 1, doc)["series"]["spy"]["status"] == "UNAVAILABLE"
    assert load_exogenous_cache(collector.cache_path)["series"]["spy"] == []
    for refresh in (now + 1, close + 1):
        collector.collect_once(now_ms=refresh)
        persisted = json.loads(collector.cache_path.read_text(encoding="utf-8"))
        assert persisted["series"]["spy"] == []
        assert build_exogenous_context(close + 2, persisted)["series"]["spy"]["status"] == "UNAVAILABLE"


def test_only_verified_points_survive_cache_merge_and_reload(tmp_path: Path) -> None:
    close = _utc_ms(2024, 1, 2, 21, 30)
    base = {"observation_date": "2024-01-02", "value": "505", "available_ms": close}
    doc = exogenous_feed._empty_cache_doc()
    doc["updated_ms"] = close + 10
    doc["source_status"]["spy"] = {"ok": False, "fetched_ms": close + 10}
    path = tmp_path / "cache.json"
    for stamp in (None, True, str(close), close - 1, close + 11):
        doc["series"]["spy"] = [dict(base, fetched_ms=stamp)]
        path.write_text(json.dumps(doc), encoding="utf-8")
        assert load_exogenous_cache(path)["series"]["spy"] == []
        assert build_exogenous_context(close + 20, doc)["series"]["spy"]["status"] == "UNAVAILABLE"

    closed, dropped = exogenous_feed._filter_closed_points([base], fetched_ms=close)
    assert dropped == 0
    doc["series"]["spy"] = [*closed, dict(base, value="999")]
    path.write_text(json.dumps(doc), encoding="utf-8")
    loaded = load_exogenous_cache(path)
    assert loaded["series"]["spy"] == [dict(base, fetched_ms=close)]
    assert build_exogenous_context(close, loaded)["series"]["spy"]["value"] == "505"


def test_farside_403_retries_with_browser_user_agent(tmp_path: Path) -> None:
    farside_uas: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == exogenous_feed.FARSIDE_BTC_ETF_URL:
            ua = request.headers.get("user-agent", "")
            farside_uas.append(ua)
            if "Mozilla/5.0" not in ua:
                return httpx.Response(403, text="Forbidden")
            return httpx.Response(200, text=_farside_html_fixture())
        if url == exogenous_feed.DEFILLAMA_STABLECOIN_URL:
            return httpx.Response(200, text=_defillama_fixture())
        return httpx.Response(503, text="offline")

    collector = S2ExogenousCollector(
        tmp_path,
        transport=httpx.MockTransport(handler),
    )
    doc = collector.collect_once(now_ms=_utc_ms(2026, 12, 23, 12, 0))
    assert len(farside_uas) == 2
    assert "QUANT-ExogenousCollector" in farside_uas[0]
    assert "Mozilla/5.0" in farside_uas[1]
    assert doc["source_status"]["btc_etf_net_flow_musd"]["ok"] is True
    assert len(doc["series"]["btc_etf_net_flow_musd"]) == 2
