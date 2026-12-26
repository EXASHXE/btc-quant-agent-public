"""Read-only S2 exogenous HTTP collector and CLI entrypoint (EXOGENOUS_S2_LIVE_V1)."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from .cache import _atomic_write_json, build_exogenous_context, load_exogenous_cache
from .parsers import (
    CACHE_REL_PATH,
    DEFAULT_MACRO_CALENDAR_REL_PATH,
    DEFILLAMA_SERIES_KEY,
    DEFILLAMA_STABLECOIN_URL,
    EXOGENOUS_SCHEMA_VERSION,
    FARSIDE_BTC_ETF_URL,
    FARSIDE_SERIES_KEY,
    YAHOO_CHART_BASE_URL,
    YAHOO_SERIES,
    _filter_closed_points,
    _merge_series_points,
    _now_ms,
    _parse_json_preserve_decimals,
    load_macro_calendar,
    parse_defillama_stablecoin_payload,
    parse_farside_btc_etf_html,
    parse_yahoo_chart_payload,
)

_BROWSER_FALLBACK_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def _collect_http_series(
    client: httpx.Client,
    *,
    url: str,
    accept: str,
    source_label: str,
    existing_points: list[dict[str, Any]],
    fetched_ms: int,
    parse_fn: Callable[[str], list[dict[str, Any]]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    try:
        resp = client.get(url, headers={"Accept": accept})
        if resp.status_code == 403 and accept == "text/html":
            resp = client.get(url, headers=dict(_BROWSER_FALLBACK_HEADERS))
        resp.raise_for_status()
        incoming = parse_fn(resp.text)
        closed_incoming, dropped_unclosed = _filter_closed_points(incoming, fetched_ms=fetched_ms)
        merged = _merge_series_points(existing_points, closed_incoming)
        return merged, {
            "ok": True,
            "source": source_label,
            "fetched_ms": fetched_ms,
            "point_count": len(merged),
            "dropped_unclosed_count": dropped_unclosed,
            "error": None,
        }
    except Exception as exc:  # noqa: BLE001 - intentional per-source fault isolation
        return existing_points, {
            "ok": False,
            "source": source_label,
            "fetched_ms": fetched_ms,
            "point_count": len(existing_points),
            "error": f"{type(exc).__name__}: {exc}",
        }


class S2ExogenousCollector:
    """Read-only S2 exogenous collector with per-source fault isolation and atomic cache."""

    def __init__(
        self,
        state_root: Path,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout_sec: float = 15.0,
        yahoo_range: str = "1mo",
        macro_calendar_path: Path | None = None,
    ) -> None:
        self.state_root = Path(state_root)
        self.cache_path = self.state_root / CACHE_REL_PATH
        self.macro_calendar_path = (
            Path(macro_calendar_path)
            if macro_calendar_path is not None
            else self.state_root / DEFAULT_MACRO_CALENDAR_REL_PATH
        )
        self.transport = transport
        self.timeout_sec = timeout_sec
        self.yahoo_range = yahoo_range

    def _new_client(self) -> httpx.Client:
        return httpx.Client(
            transport=self.transport,
            trust_env=False,
            follow_redirects=False,
            timeout=self.timeout_sec,
            headers={"User-Agent": "QUANT-ExogenousCollector/1.0 (read-only)"},
        )

    def collect_once(self, *, now_ms: int | None = None) -> dict[str, Any]:
        fetched_ms = _now_ms() if now_ms is None else int(now_ms)
        cache_doc = load_exogenous_cache(self.cache_path)
        series_map: dict[str, list[dict[str, Any]]] = cache_doc["series"]
        source_status: dict[str, dict[str, Any]] = dict(cache_doc["source_status"])

        with self._new_client() as client:
            # 1. Yahoo v8 chart series (per-symbol fault isolation)
            for series_key, ticker in YAHOO_SERIES.items():
                encoded_ticker = quote(ticker, safe="")
                url = f"{YAHOO_CHART_BASE_URL}/{encoded_ticker}?interval=1d&range={self.yahoo_range}"
                series_map[series_key], source_status[series_key] = _collect_http_series(
                    client,
                    url=url,
                    accept="application/json",
                    source_label=f"yahoo:{ticker}",
                    existing_points=series_map[series_key],
                    fetched_ms=fetched_ms,
                    parse_fn=lambda text, sk=series_key, sym=ticker: parse_yahoo_chart_payload(
                        _parse_json_preserve_decimals(text), series_key=sk, symbol=sym
                    ),
                )

            # 2. DefiLlama stablecoin supply
            series_map[DEFILLAMA_SERIES_KEY], source_status[DEFILLAMA_SERIES_KEY] = (
                _collect_http_series(
                    client,
                    url=DEFILLAMA_STABLECOIN_URL,
                    accept="application/json",
                    source_label="defillama:stablecoin_supply",
                    existing_points=series_map[DEFILLAMA_SERIES_KEY],
                    fetched_ms=fetched_ms,
                    parse_fn=lambda text: parse_defillama_stablecoin_payload(
                        _parse_json_preserve_decimals(text)
                    ),
                )
            )

            # 3. Farside public HTML BTC ETF net flow
            series_map[FARSIDE_SERIES_KEY], source_status[FARSIDE_SERIES_KEY] = (
                _collect_http_series(
                    client,
                    url=FARSIDE_BTC_ETF_URL,
                    accept="text/html",
                    source_label="farside:btc_etf_net_flow_musd",
                    existing_points=series_map[FARSIDE_SERIES_KEY],
                    fetched_ms=fetched_ms,
                    parse_fn=parse_farside_btc_etf_html,
                )
            )

        # 4. Pre-known local macro calendar (fault isolated)
        macro_events = cache_doc["macro_calendar"]
        try:
            if self.macro_calendar_path.is_file():
                macro_events = load_macro_calendar(self.macro_calendar_path)
            source_status["macro_calendar"] = {
                "ok": True,
                "source": "local_macro_calendar",
                "fetched_ms": fetched_ms,
                "event_count": len(macro_events),
                "error": None,
            }
        except Exception as exc:  # noqa: BLE001 - intentional per-source fault isolation
            source_status["macro_calendar"] = {
                "ok": False,
                "source": "local_macro_calendar",
                "fetched_ms": fetched_ms,
                "event_count": len(macro_events),
                "error": f"{type(exc).__name__}: {exc}",
            }

        updated_doc: dict[str, Any] = {
            "schema_version": EXOGENOUS_SCHEMA_VERSION,
            "updated_ms": fetched_ms,
            "series": series_map,
            "source_status": source_status,
            "macro_calendar": macro_events,
        }
        _atomic_write_json(self.cache_path, updated_doc)
        return updated_doc


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m quant_api.exogenous_feed",
        description="Read-only S2 exogenous live collector (EXOGENOUS_S2_LIVE_V1).",
    )
    parser.add_argument(
        "--state-root",
        type=Path,
        required=True,
        help="State root directory (writes <state_root>/exogenous/s2_cache.json).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        required=True,
        help="Execute one read-only collection pass and emit context summary JSON.",
    )
    parser.add_argument(
        "--macro-calendar",
        type=Path,
        default=None,
        help="Optional local macro_calendar JSON path (FOMC/CPI/NFP).",
    )
    parser.add_argument(
        "--yahoo-range",
        type=str,
        default="1mo",
        help="Yahoo v8 chart range query parameter (default: 1mo).",
    )
    parser.add_argument(
        "--timeout-sec",
        type=float,
        default=15.0,
        help="HTTP timeout per source in seconds.",
    )
    parser.add_argument(
        "--as-of-ms",
        type=int,
        default=None,
        help="Optional UTC epoch ms for context snapshot output (default: collection time).",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: httpx.BaseTransport | None = None,
) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    collector = S2ExogenousCollector(
        args.state_root,
        transport=transport,
        timeout_sec=args.timeout_sec,
        yahoo_range=args.yahoo_range,
        macro_calendar_path=args.macro_calendar,
    )
    now_val = _now_ms() if args.as_of_ms is None else args.as_of_ms
    cache_doc = collector.collect_once(now_ms=now_val)
    ctx = build_exogenous_context(now_val, cache_doc)
    summary = {
        "cache_path": str(collector.cache_path),
        "schema_version": ctx["schema_version"],
        "freshness_status": ctx["freshness_status"],
        "stale_series": ctx["stale_series"],
        "unavailable_series": ctx["unavailable_series"],
        "source_status": cache_doc["source_status"],
    }
    sys.stdout.write(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    return 0
