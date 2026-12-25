"""Atomic S2 exogenous cache persistence and causal context projection."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..exogenous_calendar import MS_PER_HOUR, compute_macro_event_flags
from .parsers import (
    ALL_SERIES_KEYS,
    DEFAULT_MAX_STALENESS_HOURS_MAP,
    EXOGENOUS_SCHEMA_VERSION,
    _closed_at_fetch,
    _format_age_hours,
    _merge_series_points,
    _parse_json_preserve_decimals,
    _to_decimal_str,
)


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
                if not isinstance(pt, Mapping) or not _closed_at_fetch(
                    pt, cache_doc.get("updated_ms")
                ):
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
    macro_events = (
        raw_macro
        if isinstance(raw_macro, Sequence) and not isinstance(raw_macro, (str, bytes))
        else ()
    )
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
