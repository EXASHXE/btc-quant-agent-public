"""Pure-stdlib parsers, schema constants, and causal point normalization for EXOGENOUS_S2_LIVE_V1."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from quant_core._strict_json import unique_object_pairs_hook

from ..exogenous_calendar import (
    KNOWN_MACRO_EVENT_TYPES,
    MS_PER_HOUR,
    NY_TZ,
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
    return json.loads(raw_text, parse_float=str, object_pairs_hook=_reject_duplicate_json_keys)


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
