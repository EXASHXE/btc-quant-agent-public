"""S2 Exogenous Read-Only Live Collector Scaffold (EXOGENOUS_S2_LIVE_V1).

Exact 1-to-1 series parity with ``exogenous_s2_v1``:
  - Yahoo v8 chart: ``spy:SPY``, ``qqq:QQQ``, ``vix:^VIX``, ``dxy:DX-Y.NYB``,
    ``us10y:^TNX``, ``coin:COIN``, ``mstr:MSTR`` (``available_ms = nyse_close_available_ms(d, 30)``).
  - DefiLlama: ``stablecoin_supply`` (``available_ms = day_start_utc + 25h``).
  - Farside public HTML: ``btc_etf_net_flow_musd`` (``available_ms = next_day 06:00 UTC``).
  - Pre-known local ``macro_calendar`` (``FOMC / CPI / NFP``).

Strictly zero ``quant_research`` imports, zero Python ``float`` values in cache or context
payloads (verified compatible with ``CrossAssetFrameV2.context``), per-source fault isolation,
atomic cache writes under ``<state_root>/exogenous/s2_cache.json``, and strict
``available_ms <= as_of_ms`` causality with explicit ``AVAILABLE | STALE | UNAVAILABLE`` status.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from quant_core._strict_json import loads_strict_json_object, unique_object_pairs_hook

from .exogenous_calendar import (
    KNOWN_MACRO_EVENT_TYPES,
    MS_PER_HOUR,
    NY_TZ,
    compute_macro_event_flags,
    nyse_close_available_ms,
)

EXOGENOUS_SCHEMA_VERSION = "EXOGENOUS_S2_LIVE_V1"
CACHE_REL_PATH = Path("exogenous") / "s2_cache.json"
DEFAULT_MACRO_CALENDAR_REL_PATH = Path("exogenous") / "macro_calendar.json"

MS_PER_DAY = 86_400_000
DEFILLAMA_AVAILABLE_OFFSET_MS = 25 * MS_PER_HOUR
FARSIDE_AVAILABLE_OFFSET_MS = 24 * MS_PER_HOUR + 6 * MS_PER_HOUR  # next_day 06:00 UTC

YAHOO_SERIES: dict[str, str] = {
    "spy": "SPY",
    "qqq": "QQQ",
    "vix": "^VIX",
    "dxy": "DX-Y.NYB",
    "us10y": "^TNX",
    "coin": "COIN",
    "mstr": "MSTR",
}
DEFILLAMA_SERIES_KEY = "stablecoin_supply"
FARSIDE_SERIES_KEY = "btc_etf_net_flow_musd"
ALL_SERIES_KEYS: tuple[str, ...] = (*YAHOO_SERIES.keys(), DEFILLAMA_SERIES_KEY, FARSIDE_SERIES_KEY)

YAHOO_CHART_BASE_URL = "https://query1.finance.yahoo.com/v8/finance/chart"
DEFILLAMA_STABLECOIN_URL = "https://stablecoins.llama.fi/stablecoincharts/all"
FARSIDE_BTC_ETF_URL = "https://farside.co.uk/bitcoin-etf-flow-all-data/"

DEFAULT_MAX_STALENESS_HOURS_MAP: dict[str, int] = {
    **{key: 96 for key in YAHOO_SERIES},
    DEFILLAMA_SERIES_KEY: 48,
    FARSIDE_SERIES_KEY: 96,
}

_DATE_PATTERNS = (
    "%d %b %Y",
    "%d %B %Y",
    "%Y-%m-%d",
    "%d-%b-%Y",
    "%d/%m/%Y",
)
_CLEAN_NUM_RE = re.compile(r"^[+-]?[0-9]+(?:\.[0-9]+)?$")


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _to_decimal_str(raw: Any, *, field_name: str) -> str:
    """Convert exact numeric representation (Decimal/int/str) to canonical decimal string.

    Rejects booleans, Python floats, NaN/Inf, and unparseable values.
    """
    if isinstance(raw, (bool, float)):
        raise TypeError(f"{field_name} rejects {type(raw).__name__}: {raw!r}")
    if isinstance(raw, Decimal):
        val = raw
    elif isinstance(raw, int):
        val = Decimal(raw)
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise ValueError(f"{field_name} cannot be empty")
        try:
            val = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError(f"Invalid decimal for {field_name}: {raw!r}") from exc
    else:
        raise TypeError(f"Unsupported type for {field_name}: {type(raw).__name__}")
    if not val.is_finite():
        raise ValueError(f"Non-finite decimal for {field_name}: {raw!r}")
    if val == Decimal("0"):
        return "0"
    rendered = format(val, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return rendered or "0"


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    return unique_object_pairs_hook(
        pairs,
        error_factory=lambda key: ValueError(
            f"Duplicate JSON key forbidden in exogenous feed: {key!r}"
        ),
    )


def _parse_json_preserve_decimals(raw_text: str) -> Any:
    """Parse JSON while decoding float literals directly as decimal strings (zero IEEE floats)."""
    return loads_strict_json_object(
        raw_text,
        parse_float=str,
        object_pairs_hook=_reject_duplicate_json_keys,
        require_object=False,
    )


def _filter_closed_points(
    points: Sequence[Mapping[str, Any]],
    *,
    fetched_ms: int,
) -> tuple[list[dict[str, Any]], int]:
    closed: list[dict[str, Any]] = []
    dropped = 0
    for row in points:
        avail = int(row["available_ms"])
        if avail <= fetched_ms:
            closed.append(dict(row, fetched_ms=fetched_ms))
        else:
            dropped += 1
    return closed, dropped


def _format_age_hours(age_ms: int) -> str:
    hours = (Decimal(age_ms) / Decimal(MS_PER_HOUR)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    if hours == Decimal("0"):
        return "0"
    text = format(hours, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _day_start_utc_ms(d: date) -> int:
    dt = datetime(d.year, d.month, d.day, 0, 0, tzinfo=UTC)
    return int(dt.timestamp()) * 1000


def _closed_at_fetch(point: Mapping[str, Any], updated_ms: Any) -> bool:
    # Refresh timestamps can advance on provider failures. Never infer a legacy
    # observation's acquisition time from the cache or source status.
    available = point.get("available_ms")
    fetched = point.get("fetched_ms")
    return (
        type(available) is int
        and type(fetched) is int
        and type(updated_ms) is int
        and 0 <= available <= fetched <= updated_ms
    )


def _merge_series_points(
    existing: Sequence[Mapping[str, Any]],
    incoming: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    by_date: dict[str, dict[str, Any]] = {}
    for row in (*existing, *incoming):
        obs_date = row.get("observation_date")
        if type(obs_date) is not str:
            continue
        by_date[obs_date] = {
            "observation_date": obs_date,
            "value": _to_decimal_str(row["value"], field_name=f"point[{obs_date}].value"),
            "available_ms": int(row["available_ms"]),
        }
        if "fetched_ms" in row:
            by_date[obs_date]["fetched_ms"] = row["fetched_ms"]
    return [by_date[k] for k in sorted(by_date)]


def parse_yahoo_chart_payload(
    payload: Mapping[str, Any],
    *,
    series_key: str,
    symbol: str,
) -> list[dict[str, Any]]:
    """Parse Yahoo Finance v8 chart JSON (parsed with parse_float=str) into causal daily points."""
    chart = payload.get("chart")
    if not isinstance(chart, Mapping):
        raise TypeError(f"Yahoo payload for {series_key} ({symbol}) missing 'chart'")
    error = chart.get("error")
    if error is not None:
        raise ValueError(f"Yahoo error for {series_key} ({symbol}): {error}")
    results = chart.get("result")
    if not isinstance(results, list) or not results or not isinstance(results[0], Mapping):
        raise ValueError(f"Yahoo payload for {series_key} ({symbol}) missing 'result[0]'")

    entry = results[0]
    timestamps = entry.get("timestamp")
    indicators = entry.get("indicators")
    if not isinstance(timestamps, list) or not isinstance(indicators, Mapping):
        raise TypeError(f"Yahoo payload for {series_key} ({symbol}) missing timestamp/indicators")
    quotes = indicators.get("quote")
    if not isinstance(quotes, list) or not quotes or not isinstance(quotes[0], Mapping):
        raise ValueError(f"Yahoo payload for {series_key} ({symbol}) missing quote series")
    closes = quotes[0].get("close")
    if not isinstance(closes, list) or len(closes) != len(timestamps):
        raise ValueError(f"Yahoo payload for {series_key} ({symbol}) close length mismatch")

    points: list[dict[str, Any]] = []
    for ts_raw, close_raw in zip(timestamps, closes, strict=True):
        if ts_raw is None or close_raw is None:
            continue
        if type(ts_raw) is not int:
            continue
        local_date = datetime.fromtimestamp(ts_raw, tz=UTC).astimezone(NY_TZ).date()
        avail_ms = nyse_close_available_ms(local_date, buffer_minutes=30)
        if avail_ms is None:
            # Skip non-trading days to stay aligned with NYSE session close availability.
            continue
        points.append(
            {
                "observation_date": local_date.isoformat(),
                "value": _to_decimal_str(close_raw, field_name=f"yahoo.{series_key}.close"),
                "available_ms": avail_ms,
            }
        )
    return _merge_series_points((), points)


def parse_defillama_stablecoin_payload(payload: Any) -> list[dict[str, Any]]:
    """Parse DefiLlama stablecoin charts JSON (parsed with parse_float=str)."""
    if not isinstance(payload, list):
        raise TypeError("DefiLlama stablecoin payload must be a JSON list")
    points: list[dict[str, Any]] = []
    for row in payload:
        if not isinstance(row, Mapping):
            continue
        raw_date = row.get("date")
        if type(raw_date) is str and raw_date.isdigit():
            ts_sec = int(raw_date)
        elif type(raw_date) is int:
            ts_sec = raw_date
        else:
            continue
        circ = row.get("totalCirculatingUSD")
        if not isinstance(circ, Mapping):
            continue
        pegged = circ.get("peggedUSD")
        if pegged is None:
            continue
        day_date = datetime.fromtimestamp(ts_sec, tz=UTC).date()
        day_start_ms = _day_start_utc_ms(day_date)
        points.append(
            {
                "observation_date": day_date.isoformat(),
                "value": _to_decimal_str(pegged, field_name="defillama.peggedUSD"),
                "available_ms": day_start_ms + DEFILLAMA_AVAILABLE_OFFSET_MS,
            }
        )
    if not points:
        raise ValueError("DefiLlama stablecoin payload yielded zero valid points")
    return _merge_series_points((), points)


class _SimpleTableParser(HTMLParser):
    """Pure-stdlib HTML table extractor for Farside ETF flow tables."""

    def __init__(self) -> None:
        super().__init__()
        self.tables: list[list[list[str]]] = []
        self._in_table = False
        self._in_row = False
        self._in_cell = False
        self._current_table: list[list[str]] = []
        self._current_row: list[str] = []
        self._cell_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "table":
            self._in_table = True
            self._current_table = []
        elif t == "tr" and self._in_table:
            self._in_row = True
            self._current_row = []
        elif t in ("td", "th") and self._in_row:
            self._in_cell = True
            self._cell_parts = []

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._cell_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("td", "th") and self._in_cell:
            text = " ".join("".join(self._cell_parts).split())
            self._current_row.append(text)
            self._in_cell = False
            self._cell_parts = []
        elif t == "tr" and self._in_row:
            if self._current_row:
                self._current_table.append(self._current_row)
            self._in_row = False
            self._current_row = []
        elif t == "table" and self._in_table:
            if self._current_table:
                self.tables.append(self._current_table)
            self._in_table = False
            self._current_table = []


def _parse_farside_date(text: str) -> date | None:
    cleaned = text.strip()
    for fmt in _DATE_PATTERNS:
        try:
            return datetime.strptime(cleaned, fmt).replace(tzinfo=UTC).date()
        except ValueError:
            continue
    return None


def _parse_farside_flow_musd(text: str) -> str | None:
    cleaned = text.strip().replace(",", "").replace("$", "")
    if not cleaned or cleaned in ("-", "–", "—", "N/A", "n/a"):
        return None
    negative = False
    if cleaned.startswith("(") and cleaned.endswith(")"):
        negative = True
        cleaned = cleaned[1:-1].strip()
    if not _CLEAN_NUM_RE.fullmatch(cleaned):
        return None
    value = Decimal(cleaned)
    if negative:
        value = -value
    return _to_decimal_str(value, field_name="farside.total")


def parse_farside_btc_etf_html(html_text: str) -> list[dict[str, Any]]:
    """Parse Farside public BTC ETF flow HTML into causal daily points (next_day 06:00 UTC)."""
    parser = _SimpleTableParser()
    parser.feed(html_text)
    if not parser.tables:
        raise ValueError("Farside HTML contained no <table> elements")

    points: list[dict[str, Any]] = []
    for table in parser.tables:
        total_col: int | None = None
        date_col: int | None = None
        for row in table:
            lowered = [c.strip().lower() for c in row]
            if total_col is None and "total" in lowered:
                total_col = lowered.index("total")
                date_col = lowered.index("date") if "date" in lowered else 0
                continue
            if total_col is None or date_col is None:
                continue
            if len(row) <= max(total_col, date_col):
                continue
            obs_date = _parse_farside_date(row[date_col])
            if obs_date is None:
                continue
            flow_str = _parse_farside_flow_musd(row[total_col])
            if flow_str is None:
                continue
            day_start_ms = _day_start_utc_ms(obs_date)
            points.append(
                {
                    "observation_date": obs_date.isoformat(),
                    "value": flow_str,
                    "available_ms": day_start_ms + FARSIDE_AVAILABLE_OFFSET_MS,
                }
            )
    if not points:
        raise ValueError("Farside HTML yielded zero valid BTC ETF flow rows")
    return _merge_series_points((), points)


def load_macro_calendar(path: Path) -> list[dict[str, Any]]:
    """Load and validate pre-known local macro calendar JSON (FOMC/CPI/NFP)."""
    if not path.is_file():
        return []
    raw = _parse_json_preserve_decimals(path.read_text(encoding="utf-8"))
    if isinstance(raw, Mapping):
        entries = raw.get("events", [])
    elif isinstance(raw, list):
        entries = raw
    else:
        raise TypeError("macro_calendar JSON must be a list or {'events': [...]}")
    if not isinstance(entries, list):
        raise TypeError("macro_calendar 'events' must be a list")

    cleaned: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise TypeError("macro_calendar entry must be a mapping")
        etype = entry.get("event_type")
        if type(etype) is not str or etype.upper() not in KNOWN_MACRO_EVENT_TYPES:
            raise ValueError(f"Unsupported macro event_type: {etype!r}")
        sched = entry.get("scheduled_ms")
        if type(sched) is not int or sched < 0:
            raise ValueError(f"Invalid scheduled_ms for macro event {etype!r}: {sched!r}")
        clean_entry: dict[str, Any] = {
            "event_type": etype.upper(),
            "scheduled_ms": sched,
        }
        if "available_ms" in entry and entry["available_ms"] is not None:
            avail = entry["available_ms"]
            if type(avail) is not int or avail < 0:
                raise ValueError(f"Invalid available_ms for macro event {etype!r}: {avail!r}")
            clean_entry["available_ms"] = avail
        if isinstance(entry.get("event_id"), str) and entry["event_id"].strip():
            clean_entry["event_id"] = entry["event_id"].strip()
        if isinstance(entry.get("title"), str) and entry["title"].strip():
            clean_entry["title"] = entry["title"].strip()
        cleaned.append(clean_entry)
    cleaned.sort(key=lambda e: (e["scheduled_ms"], e["event_type"]))
    return cleaned


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = (
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        + "\n"
    ).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _empty_cache_doc() -> dict[str, Any]:
    return {
        "schema_version": EXOGENOUS_SCHEMA_VERSION,
        "updated_ms": 0,
        "series": {key: [] for key in ALL_SERIES_KEYS},
        "source_status": {},
        "macro_calendar": [],
    }


def load_exogenous_cache(cache_path: Path) -> dict[str, Any]:
    if not cache_path.is_file():
        return _empty_cache_doc()
    raw = _parse_json_preserve_decimals(cache_path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping) or raw.get("schema_version") != EXOGENOUS_SCHEMA_VERSION:
        raise ValueError(f"Invalid or unsupported exogenous cache at {cache_path}")
    series_raw = raw.get("series", {})
    if not isinstance(series_raw, Mapping):
        raise TypeError("exogenous cache 'series' must be a mapping")
    series = {
        key: _merge_series_points(
            (),
            [
                point
                for point in series_raw.get(key, [])
                if isinstance(point, Mapping) and _closed_at_fetch(point, raw.get("updated_ms"))
            ],
        )
        for key in ALL_SERIES_KEYS
    }
    status_raw = raw.get("source_status", {})
    macro_raw = raw.get("macro_calendar", [])
    return {
        "schema_version": EXOGENOUS_SCHEMA_VERSION,
        "updated_ms": int(raw.get("updated_ms", 0)),
        "series": series,
        "source_status": dict(status_raw) if isinstance(status_raw, Mapping) else {},
        "macro_calendar": list(macro_raw) if isinstance(macro_raw, list) else [],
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
                try:
                    resp = client.get(url, headers={"Accept": "application/json"})
                    resp.raise_for_status()
                    payload = _parse_json_preserve_decimals(resp.text)
                    incoming = parse_yahoo_chart_payload(
                        payload, series_key=series_key, symbol=ticker
                    )
                    closed_incoming, dropped_unclosed = _filter_closed_points(
                        incoming, fetched_ms=fetched_ms
                    )
                    series_map[series_key] = _merge_series_points(
                        series_map[series_key], closed_incoming
                    )
                    source_status[series_key] = {
                        "ok": True,
                        "source": f"yahoo:{ticker}",
                        "fetched_ms": fetched_ms,
                        "point_count": len(series_map[series_key]),
                        "dropped_unclosed_count": dropped_unclosed,
                        "error": None,
                    }
                except Exception as exc:  # noqa: BLE001 - intentional per-source fault isolation
                    source_status[series_key] = {
                        "ok": False,
                        "source": f"yahoo:{ticker}",
                        "fetched_ms": fetched_ms,
                        "point_count": len(series_map[series_key]),
                        "error": f"{type(exc).__name__}: {exc}",
                    }

            # 2. DefiLlama stablecoin supply
            try:
                resp = client.get(DEFILLAMA_STABLECOIN_URL, headers={"Accept": "application/json"})
                resp.raise_for_status()
                payload = _parse_json_preserve_decimals(resp.text)
                incoming = parse_defillama_stablecoin_payload(payload)
                closed_incoming, dropped_unclosed = _filter_closed_points(
                    incoming, fetched_ms=fetched_ms
                )
                series_map[DEFILLAMA_SERIES_KEY] = _merge_series_points(
                    series_map[DEFILLAMA_SERIES_KEY], closed_incoming
                )
                source_status[DEFILLAMA_SERIES_KEY] = {
                    "ok": True,
                    "source": "defillama:stablecoin_supply",
                    "fetched_ms": fetched_ms,
                    "point_count": len(series_map[DEFILLAMA_SERIES_KEY]),
                    "dropped_unclosed_count": dropped_unclosed,
                    "error": None,
                }
            except Exception as exc:  # noqa: BLE001 - intentional per-source fault isolation
                source_status[DEFILLAMA_SERIES_KEY] = {
                    "ok": False,
                    "source": "defillama:stablecoin_supply",
                    "fetched_ms": fetched_ms,
                    "point_count": len(series_map[DEFILLAMA_SERIES_KEY]),
                    "error": f"{type(exc).__name__}: {exc}",
                }

            # 3. Farside public HTML BTC ETF net flow
            try:
                resp = client.get(FARSIDE_BTC_ETF_URL, headers={"Accept": "text/html"})
                resp.raise_for_status()
                incoming = parse_farside_btc_etf_html(resp.text)
                closed_incoming, dropped_unclosed = _filter_closed_points(
                    incoming, fetched_ms=fetched_ms
                )
                series_map[FARSIDE_SERIES_KEY] = _merge_series_points(
                    series_map[FARSIDE_SERIES_KEY], closed_incoming
                )
                source_status[FARSIDE_SERIES_KEY] = {
                    "ok": True,
                    "source": "farside:btc_etf_net_flow_musd",
                    "fetched_ms": fetched_ms,
                    "point_count": len(series_map[FARSIDE_SERIES_KEY]),
                    "dropped_unclosed_count": dropped_unclosed,
                    "error": None,
                }
            except Exception as exc:  # noqa: BLE001 - intentional per-source fault isolation
                source_status[FARSIDE_SERIES_KEY] = {
                    "ok": False,
                    "source": "farside:btc_etf_net_flow_musd",
                    "fetched_ms": fetched_ms,
                    "point_count": len(series_map[FARSIDE_SERIES_KEY]),
                    "error": f"{type(exc).__name__}: {exc}",
                }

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


def build_exogenous_context(
    as_of_ms: int,
    cache_doc: Mapping[str, Any],
    *,
    max_staleness_hours_map: Mapping[str, int | Decimal | str] | None = None,
) -> dict[str, Any]:
    """Build causal ``EXOGENOUS_S2_LIVE_V1`` context strictly enforcing ``available_ms <= as_of_ms``.

    Every numeric value is encoded as a canonical Decimal string (ZERO Python ``float`` values),
    directly compatible with ``CrossAssetFrameV2(..., context={"exogenous": ctx})``.
    Explicitly marks each series ``AVAILABLE | STALE | UNAVAILABLE`` without masking staleness.
    """
    if type(as_of_ms) is not int or as_of_ms < 0:
        raise ValueError(f"as_of_ms must be non-negative int, got {as_of_ms!r}")
    if not isinstance(cache_doc, Mapping):
        raise TypeError("cache_doc must be a mapping")

    staleness_limits: dict[str, Decimal] = {
        key: Decimal(hours) for key, hours in DEFAULT_MAX_STALENESS_HOURS_MAP.items()
    }
    if max_staleness_hours_map is not None:
        for key, raw_limit in max_staleness_hours_map.items():
            limit_str = _to_decimal_str(raw_limit, field_name=f"max_staleness_hours[{key}]")
            limit_val = Decimal(limit_str)
            if limit_val <= Decimal("0"):
                raise ValueError(f"max_staleness_hours[{key}] must be > 0, got {limit_val}")
            staleness_limits[key] = limit_val

    raw_series_map = cache_doc.get("series", {})
    if not isinstance(raw_series_map, Mapping):
        raise TypeError("cache_doc['series'] must be a mapping")

    series_context: dict[str, dict[str, Any]] = {}
    stale_series: list[str] = []
    unavailable_series: list[str] = []

    for key in ALL_SERIES_KEYS:
        points = raw_series_map.get(key, ())
        eligible: list[tuple[int, str, str]] = []
        if isinstance(points, Sequence) and not isinstance(points, (str, bytes)):
            for pt in points:
                if not isinstance(pt, Mapping) or not _closed_at_fetch(pt, cache_doc.get("updated_ms")):
                    continue
                avail_ms = pt.get("available_ms")
                obs_date = pt.get("observation_date")
                raw_val = pt.get("value")
                if type(avail_ms) is not int or type(obs_date) is not str or raw_val is None:
                    continue
                # Strict causal boundary: never reveal future observations.
                if avail_ms <= as_of_ms:
                    eligible.append((avail_ms, obs_date, _to_decimal_str(raw_val, field_name=key)))

        limit_hours = staleness_limits[key]
        limit_str = _to_decimal_str(limit_hours, field_name=f"limit.{key}")
        if not eligible:
            unavailable_series.append(key)
            series_context[key] = {
                "status": "UNAVAILABLE",
                "value": None,
                "observation_date": None,
                "available_ms": None,
                "age_hours": None,
                "max_staleness_hours": limit_str,
            }
            continue

        latest_avail_ms, latest_obs_date, latest_val_str = max(
            eligible, key=lambda item: (item[0], item[1])
        )
        age_ms = as_of_ms - latest_avail_ms
        max_age_ms = limit_hours * Decimal(MS_PER_HOUR)
        status = "STALE" if Decimal(age_ms) > max_age_ms else "AVAILABLE"
        if status == "STALE":
            stale_series.append(key)
        series_context[key] = {
            "status": status,
            "value": latest_val_str,
            "observation_date": latest_obs_date,
            "available_ms": latest_avail_ms,
            "age_hours": _format_age_hours(age_ms),
            "max_staleness_hours": limit_str,
        }

    raw_macro = cache_doc.get("macro_calendar", ())
    macro_events = raw_macro if isinstance(raw_macro, Sequence) and not isinstance(raw_macro, (str, bytes)) else ()
    macro_flags = compute_macro_event_flags(as_of_ms, macro_events)

    if not stale_series and not unavailable_series:
        freshness_status = "AVAILABLE"
    elif len(unavailable_series) == len(ALL_SERIES_KEYS):
        freshness_status = "UNAVAILABLE"
    else:
        freshness_status = "DEGRADED"

    return {
        "schema_version": EXOGENOUS_SCHEMA_VERSION,
        "as_of_ms": as_of_ms,
        "freshness_status": freshness_status,
        "stale_series": stale_series,
        "unavailable_series": unavailable_series,
        "series": series_context,
        "macro": macro_flags,
    }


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


if __name__ == "__main__":
    raise SystemExit(main())
