"""Read-only Point-in-Time (PIT) S2 exogenous data feed and NYSE session calendar.

Hard invariants:
- Zero access to April 2026 mixed-wall partitions or Sealed Holdout (>= 2026-05-01 UTC).
  Every admitted observation and decision timestamp MUST satisfy ts < ACTIVE_DEV_END_MS
  (2026-04-01T00:00:00Z, 1775001600000 ms), strictly below HARD_WALL_MS (1777593600000 ms).
- Fail-closed SHA-256 manifest admission: rejects missing/tampered files, symlinks,
  root-escaping '..' segments, null bytes, and post-cutoff timestamps.
- Strictly causal as-of alignment (available_ms <= decision_ms) returning read-only
  NumPy arrays plus staleness (age_hours) and availability masks.
- Zero host-specific absolute paths committed in library code: pass exogenous_root
  explicitly or via QUANT_EXOGENOUS_ROOT.
"""

from __future__ import annotations

import datetime as dt
import json
import os
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from ...step4.dev_loader import HoldoutBoundaryError
from .digest import sha256_json
from .market import file_hash

WARMUP_START_MS: int = 1638316800000      # 2021-12-01T00:00:00Z
ACTIVE_DEV_END_MS: int = 1775001600000    # 2026-04-01T00:00:00Z (April 2026 excluded)
HARD_WALL_MS: int = 1777593600000         # 2026-05-01T00:00:00Z (Sealed Holdout wall)
HOUR_MS: int = 3_600_000
DAY_MS: int = 86_400_000
NY_TZ = ZoneInfo("America/New_York")
UTC_TZ = dt.UTC
EXOGENOUS_ROOT_ENV = "QUANT_EXOGENOUS_ROOT"

# Special one-off NYSE closures within the 2021-2026 DEV span.
_NYSE_SPECIAL_CLOSURES: frozenset[dt.date] = frozenset({dt.date(2025, 1, 9)})


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> dt.date:
    first = dt.date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + dt.timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> dt.date:
    nxt = dt.date(year + 1, 1, 1) if month == 12 else dt.date(year, month + 1, 1)
    last = nxt - dt.timedelta(days=1)
    return last - dt.timedelta(days=(last.weekday() - weekday) % 7)


def _easter_sunday(year: int) -> dt.date:
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    el = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * el) // 451
    month = (h + el - 7 * m + 114) // 31
    day = ((h + el - 7 * m + 114) % 31) + 1
    return dt.date(year, month, day)


def _observed(d: dt.date, *, allow_prev_year: bool = True) -> dt.date | None:
    if d.weekday() == 5:
        if not allow_prev_year and d.month == 1 and d.day == 1:
            return None  # NYSE Rule 7.2: Jan 1 on Saturday is not observed on Dec 31.
        return d - dt.timedelta(days=1)
    if d.weekday() == 6:
        return d + dt.timedelta(days=1)
    return d


@lru_cache(maxsize=64)
def nyse_holidays(year: int) -> frozenset[dt.date]:
    """Standard NYSE full-day holiday closures for a Gregorian calendar year."""
    days: set[dt.date] = {
        _nth_weekday(year, 1, 0, 3),                      # MLK Day
        _nth_weekday(year, 2, 0, 3),                      # Presidents' Day
        _easter_sunday(year) - dt.timedelta(days=2),      # Good Friday
        _last_weekday(year, 5, 0),                        # Memorial Day
        _nth_weekday(year, 9, 0, 1),                      # Labor Day
        _nth_weekday(year, 11, 3, 4),                     # Thanksgiving
    }
    for fixed, prev_ok in (
        (dt.date(year, 1, 1), False),
        (dt.date(year, 7, 4), True),
        (dt.date(year, 12, 25), True),
    ):
        obs = _observed(fixed, allow_prev_year=prev_ok)
        if obs is not None:
            days.add(obs)
    if year >= 2022:
        obs = _observed(dt.date(year, 6, 19))
        if obs is not None:
            days.add(obs)
    days.update(d for d in _NYSE_SPECIAL_CLOSURES if d.year == year)
    return frozenset(days)


@lru_cache(maxsize=64)
def nyse_early_closes(year: int) -> frozenset[dt.date]:
    """Standard NYSE 13:00 ET early-close sessions for a Gregorian calendar year."""
    holidays = nyse_holidays(year)
    candidates = (
        dt.date(year, 7, 3),
        _nth_weekday(year, 11, 3, 4) + dt.timedelta(days=1),  # Day after Thanksgiving
        dt.date(year, 12, 24),
    )
    return frozenset(d for d in candidates if d.weekday() < 5 and d not in holidays)


def is_nyse_trading_day(d: dt.date) -> bool:
    return d.weekday() < 5 and d not in nyse_holidays(d.year)


def nyse_session_bounds_ms(d: dt.date) -> tuple[int, int] | None:
    """Return (open_ms_utc, close_ms_utc) for NYSE regular session, or None if closed."""
    if not is_nyse_trading_day(d):
        return None
    close_hour = 13 if d in nyse_early_closes(d.year) else 16
    open_dt = dt.datetime(d.year, d.month, d.day, 9, 30, tzinfo=NY_TZ)
    close_dt = dt.datetime(d.year, d.month, d.day, close_hour, 0, tzinfo=NY_TZ)
    return (
        int(open_dt.astimezone(UTC_TZ).timestamp() * 1000),
        int(close_dt.astimezone(UTC_TZ).timestamp() * 1000),
    )


def nyse_close_available_ms(d: dt.date, buffer_minutes: int = 30) -> int:
    """Conservative UTC available_ms strictly after NYSE regular session close."""
    bounds = nyse_session_bounds_ms(d)
    if bounds is None:
        raise ValueError(f"{d.isoformat()} is not an NYSE trading day")
    if buffer_minutes < 0:
        raise ValueError("buffer_minutes must be non-negative")
    return bounds[1] + int(buffer_minutes) * 60_000


def _assert_cutoff(ts: np.ndarray, label: str) -> None:
    if len(ts) == 0:
        return
    hi = int(np.max(ts))
    if hi >= HARD_WALL_MS:
        raise HoldoutBoundaryError(
            f"{label} violates hard holdout wall: {hi} >= {HARD_WALL_MS}"
        )
    if hi >= ACTIVE_DEV_END_MS:
        raise HoldoutBoundaryError(
            f"{label} enters excluded April 2026 mixed-wall: {hi} >= {ACTIVE_DEV_END_MS}"
        )


def _check_safe_path_text(raw: str) -> None:
    if "\x00" in raw or ".." in Path(raw).parts:
        raise ValueError(f"Unsafe path rejected: {raw!r}")


def resolve_exogenous_root(exogenous_root: Path | str | None = None) -> Path:
    raw = str(exogenous_root) if exogenous_root is not None else os.environ.get(EXOGENOUS_ROOT_ENV)
    if not raw:
        raise ValueError(
            f"exogenous_root not provided and {EXOGENOUS_ROOT_ENV} is unset"
        )
    _check_safe_path_text(raw)
    p = Path(raw).absolute()
    if p.is_symlink() or p.resolve() != p or not p.is_dir():
        raise ValueError(f"Unsafe or missing exogenous root: {p}")
    return p


def _safe_child(root: Path, rel_name: str) -> Path:
    _check_safe_path_text(rel_name)
    if Path(rel_name).is_absolute() or Path(rel_name).name != rel_name:
        raise ValueError(f"Nested or absolute manifest filename rejected: {rel_name!r}")
    path = root / rel_name
    if path.is_symlink() or not path.is_file() or path.resolve().parent != root:
        raise ValueError(f"Unsafe or missing exogenous file: {path}")
    return path


def admit_exogenous_manifest(
    exogenous_root: Path | str | None = None,
) -> tuple[Path, dict, str]:
    """Verify manifest.json and SHA-256 digests of all OK S2 files (fail-closed)."""
    root = resolve_exogenous_root(exogenous_root)
    mpath = _safe_child(root, "manifest.json")
    manifest_sha = file_hash(mpath)
    doc = json.loads(mpath.read_text(encoding="utf-8"))
    if int(doc.get("active_dev_end_ms", -1)) > ACTIVE_DEV_END_MS:
        raise HoldoutBoundaryError("Manifest active_dev_end_ms exceeds 2026-04-01 UTC")
    if int(doc.get("hard_wall_ms", -1)) != HARD_WALL_MS:
        raise HoldoutBoundaryError("Manifest hard_wall_ms mismatch")

    entries = list(doc.get("series", {}).values())
    cal = doc.get("calendar")
    if isinstance(cal, dict):
        entries.append(cal)
    for entry in entries:
        if entry.get("status") != "OK":
            continue
        for k in ("max_event_ms", "max_available_ms"):
            val = int(entry[k])
            if val >= ACTIVE_DEV_END_MS:
                raise HoldoutBoundaryError(f"Manifest entry {k}={val} >= {ACTIVE_DEV_END_MS}")
        fpath = _safe_child(root, entry["filename"])
        if file_hash(fpath) != entry["sha256"]:
            raise ValueError(f"SHA-256 mismatch for {entry['filename']}")
    return root, doc, manifest_sha


def align_asof(
    decision_ms: np.ndarray,
    available_ms: np.ndarray,
    values: np.ndarray,
    *,
    max_staleness_hours: float | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Strictly causal as-of alignment (available_ms <= decision_ms) -> read-only arrays."""
    dec = np.asarray(decision_ms, dtype=np.int64)
    avail = np.asarray(available_ms, dtype=np.int64)
    vals = np.asarray(values, dtype=np.float64)
    if len(avail) != len(vals):
        raise ValueError("available_ms and values length mismatch")
    _assert_cutoff(dec, "decision_ms")
    _assert_cutoff(avail, "available_ms")
    if len(avail) > 1 and not np.all(avail[1:] > avail[:-1]):
        raise ValueError("available_ms must be strictly increasing")

    idx = np.searchsorted(avail, dec, side="right") - 1
    out_val = np.full(len(dec), np.nan, dtype=np.float64)
    age_h = np.full(len(dec), np.nan, dtype=np.float64)
    valid = idx >= 0
    if np.any(valid):
        out_val[valid] = vals[idx[valid]]
        age_h[valid] = (dec[valid] - avail[idx[valid]]) / float(HOUR_MS)
    mask = valid & np.isfinite(out_val)
    if max_staleness_hours is not None:
        mask &= age_h <= float(max_staleness_hours)
    for arr in (out_val, age_h, mask):
        arr.flags.writeable = False
    return out_val, age_h, mask


def macro_event_features(
    decision_ms: np.ndarray,
    events_df: pd.DataFrame,
    *,
    pre_hours: Sequence[int] = (24,),
    post_hours: Sequence[int] = (24,),
) -> dict[str, np.ndarray]:
    """Deterministic causal pre/post macro event flags from pre-known release schedule."""
    dec = np.asarray(decision_ms, dtype=np.int64)
    _assert_cutoff(dec, "decision_ms")
    ev_ms = events_df["event_ms"].to_numpy(dtype=np.int64)
    av_ms = events_df["available_ms"].to_numpy(dtype=np.int64)
    _assert_cutoff(ev_ms, "calendar.event_ms")
    _assert_cutoff(av_ms, "calendar.available_ms")

    kinds = sorted({str(k).upper() for k in events_df["event_type"].unique()})
    out: dict[str, np.ndarray] = {}
    for kind in (*kinds, "ANY"):
        sub = events_df if kind == "ANY" else events_df.loc[events_df["event_type"].str.upper() == kind]
        e_arr = sub["event_ms"].to_numpy(dtype=np.int64)
        a_arr = sub["available_ms"].to_numpy(dtype=np.int64)
        if len(e_arr) == 0:
            for h in pre_hours:
                arr = np.zeros(len(dec), dtype=bool)
                arr.flags.writeable = False
                out[f"is_pre_{kind.lower()}_{int(h)}h"] = arr
            for h in post_hours:
                arr = np.zeros(len(dec), dtype=bool)
                arr.flags.writeable = False
                out[f"is_post_{kind.lower()}_{int(h)}h"] = arr
            continue
        # Broadcast (N_dec, N_ev): calendar has ~150 events, memory is tiny.
        known = a_arr[None, :] <= dec[:, None]
        diff = e_arr[None, :] - dec[:, None]
        for h in pre_hours:
            w = int(h) * HOUR_MS
            arr = np.any(known & (diff > 0) & (diff <= w), axis=1)
            arr.flags.writeable = False
            out[f"is_pre_{kind.lower()}_{int(h)}h"] = arr
        for h in post_hours:
            w = int(h) * HOUR_MS
            arr = np.any(known & (diff <= 0) & (-diff <= w), axis=1)
            arr.flags.writeable = False
            out[f"is_post_{kind.lower()}_{int(h)}h"] = arr
    return out


def validate_daily_series(name: str, df: pd.DataFrame) -> None:
    """Check publication order and distinct event days before any daily lag or alignment."""
    for key in ("event_ms", "available_ms"):
        if key not in df or not pd.api.types.is_integer_dtype(df[key]) or df[key].isna().any():
            raise ValueError(f"{name}.{key} must contain integer timestamps")
        _assert_cutoff(df[key].to_numpy(dtype=np.int64), f"{name}.{key}")
    events = df["event_ms"].to_numpy(dtype=np.int64)
    avail = df["available_ms"].to_numpy(dtype=np.int64)
    if np.any(events > avail):
        raise ValueError(f"{name} requires event_ms <= available_ms")
    if np.any(avail[1:] <= avail[:-1]):
        raise ValueError(f"{name}.available_ms must be strictly increasing")
    utc_days = events // DAY_MS
    if np.any(utc_days[1:] <= utc_days[:-1]):
        raise ValueError(f"{name} requires distinct increasing UTC event days")
    if name != "stablecoin_supply":
        local = pd.to_datetime(events, unit="ms", utc=True).tz_convert(NY_TZ)
        if local.normalize().has_duplicates:
            raise ValueError(f"{name} requires distinct ET event days")


def load_exogenous_bundle(
    decision_ms: np.ndarray,
    *,
    exogenous_root: Path | str | None = None,
    series: Sequence[str] | None = None,
    include_calendar: bool = True,
    pre_hours: Sequence[int] = (24,),
    post_hours: Sequence[int] = (24,),
    max_staleness_hours: float | None = None,
) -> MappingProxyType:
    """Load verified S2 exogenous series and macro calendar aligned onto decision_ms."""
    root, doc, manifest_sha = admit_exogenous_manifest(exogenous_root)
    dec = np.asarray(decision_ms, dtype=np.int64)
    _assert_cutoff(dec, "decision_ms")

    avail_series = doc.get("series", {})
    requested = tuple(
        series
        if series is not None
        else sorted(k for k, v in avail_series.items() if v.get("status") == "OK")
    )
    aligned_series: dict[str, MappingProxyType] = {}
    series_meta: dict[str, MappingProxyType] = {}
    for name in requested:
        if name not in avail_series:
            raise KeyError(f"Unknown S2 series: {name!r}")
        meta = avail_series[name]
        if meta.get("status") != "OK":
            raise ValueError(f"S2 series {name!r} is not available: {meta.get('status')}")
        df = pd.read_parquet(_safe_child(root, meta["filename"]))
        validate_daily_series(name, df)
        val, age, mask = align_asof(
            dec,
            df["available_ms"].to_numpy(dtype=np.int64),
            df["value"].to_numpy(dtype=np.float64),
            max_staleness_hours=max_staleness_hours,
        )
        aligned_series[name] = MappingProxyType({"value": val, "age_hours": age, "available": mask})
        series_meta[name] = MappingProxyType(dict(meta))

    cal_features: dict[str, np.ndarray] = {}
    cal_meta = doc.get("calendar")
    if include_calendar and isinstance(cal_meta, dict) and cal_meta.get("status") == "OK":
        cdf = pd.read_parquet(_safe_child(root, cal_meta["filename"]))
        cal_features = macro_event_features(
            dec, cdf, pre_hours=pre_hours, post_hours=post_hours
        )

    fingerprint = sha256_json(
        [
            manifest_sha,
            list(requested),
            bool(include_calendar),
            list(pre_hours),
            list(post_hours),
            max_staleness_hours,
        ]
    )
    return MappingProxyType(
        {
            "series": MappingProxyType(aligned_series),
            "calendar": MappingProxyType(cal_features),
            "provenance": MappingProxyType(
                {
                    "manifest_sha256": manifest_sha,
                    "series_meta": MappingProxyType(series_meta),
                    "calendar_meta": MappingProxyType(cal_meta) if isinstance(cal_meta, dict) else None,
                }
            ),
            "fingerprint": fingerprint,
        }
    )


__all__ = [
    "ACTIVE_DEV_END_MS",
    "EXOGENOUS_ROOT_ENV",
    "HARD_WALL_MS",
    "NY_TZ",
    "WARMUP_START_MS",
    "admit_exogenous_manifest",
    "align_asof",
    "is_nyse_trading_day",
    "load_exogenous_bundle",
    "macro_event_features",
    "nyse_close_available_ms",
    "nyse_early_closes",
    "nyse_holidays",
    "nyse_session_bounds_ms",
    "resolve_exogenous_root",
]
