"""Thin read-only DEV loader with pre-read allowlist, tier guards, and causal wall."""
from __future__ import annotations

import datetime as dt
import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

DISCOVERY_END_MS, SELECTION_END_MS, DEV_CUTOFF_MS = 1735689600000, 1767225600000, 1777593600000
MAX_DEV_PERIOD = "2026-04"
BLOCKED_PATH_MARKERS = ("s3_holdout", "prospective", "forward", "holdout_staging", "2026q2", "expansion")
TIMESTAMP_COL_BY_DATASET = {
    "klines": "open_ms", "mark_klines": "open_ms", "index_klines": "open_ms",
    "premium_klines": "open_ms", "oi_metrics": "create_time_ms", "funding": "funding_time_ms",
}
FRAME_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}
_PERIOD_RE = re.compile(r"period=(\d{4}-\d{2})")
Tier = Literal["discovery", "selection", "internal_audit"]


class HoldoutBoundaryError(PermissionError):
    """Raised when a path, footer, or timestamp crosses the sealed holdout wall."""


class TierAccessError(PermissionError):
    """Raised when a caller requests a DEV tier without explicit authorization."""


def _period_key(ms: int) -> str:
    return dt.datetime.fromtimestamp(ms / 1000.0, tz=dt.UTC).strftime("%Y-%m")


def _check_lexical(text: str) -> None:
    lower = text.lower()
    for marker in BLOCKED_PATH_MARKERS:
        if marker in lower:
            raise HoldoutBoundaryError(f"Blocked path marker '{marker}' in {text}")
    for match in _PERIOD_RE.finditer(text):
        if match.group(1) >= "2026-05":
            raise HoldoutBoundaryError(f"Blocked post-cutoff '{match.group(0)}' in {text}")


def assert_safe_dev_path(path: Path | str) -> Path:
    """Reject blocked paths lexically FIRST (no fs access), then after resolve."""
    raw_text = str(path)
    _check_lexical(raw_text)
    raw = Path(raw_text)
    _check_lexical(str(raw.resolve(strict=False)))
    return raw


DATA_ROOT = assert_safe_dev_path(os.environ.get("QUANT_DATA_ROOT", "/root/workspace/quant/data/active"))
CANONICAL_NORMALIZED_ROOT = DATA_ROOT / "hybrid_ml/v1/normalized/venue=binance"
CANONICAL_REPAIRS_ROOT = DATA_ROOT / "hybrid_ml/v1/r2_repairs/venue=binance"
CANONICAL_FEATURE_V2_ROOT = DATA_ROOT / "hybrid_ml_features/v2/partitions/venue=binance/market_type=perp"
CANONICAL_CROSS_ASSET_1H_ROOT = DATA_ROOT / "Quant-agent-data/research/cross_asset_1h"
ALLOWED_DEV_ROOTS = (
    CANONICAL_NORMALIZED_ROOT, CANONICAL_REPAIRS_ROOT,
    CANONICAL_FEATURE_V2_ROOT, CANONICAL_CROSS_ASSET_1H_ROOT,
)


def _iter_periods(p0: str, p1: str) -> list[str]:
    hi = min(p1, MAX_DEV_PERIOD)
    if p0 > hi:
        return []
    y, m, end_y, end_m, out = int(p0[:4]), int(p0[5:7]), int(hi[:4]), int(hi[5:7]), []
    while (y, m) <= (end_y, end_m):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _assert_allowed_root(path: Path, allowed_roots: Sequence[Path | str] | None) -> Path:
    roots = ALLOWED_DEV_ROOTS if allowed_roots is None else tuple(Path(r) for r in allowed_roots)
    resolved = path.resolve(strict=False)
    for root in roots:
        safe_root = assert_safe_dev_path(root).resolve(strict=False)
        if resolved == safe_root or safe_root in resolved.parents:
            return path
    raise HoldoutBoundaryError(f"Path outside allowlisted DEV roots: {path}")


def _check_footer_cutoff(path: Path, ts_col: str) -> None:
    """Fail-closed Parquet footer check for files lacking a verified period=<2026-05 segment."""
    meta = pq.ParquetFile(path).metadata
    if meta is None or meta.num_row_groups == 0:
        raise HoldoutBoundaryError(f"Unverifiable Parquet footer (no row groups): {path}")
    names = meta.schema.to_arrow_schema().names
    if ts_col not in names:
        raise HoldoutBoundaryError(f"Timestamp col '{ts_col}' missing in footer of {path}")
    col_idx = names.index(ts_col)
    for rg in range(meta.num_row_groups):
        stats = meta.row_group(rg).column(col_idx).statistics
        if stats is None or not stats.has_min_max or stats.max is None:
            raise HoldoutBoundaryError(f"Missing min/max footer stats for '{ts_col}' in {path}")
        if int(stats.max) >= DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(f"Footer max {ts_col}={stats.max} >= DEV_CUTOFF_MS in {path}")


def _has_verified_dev_period(path: Path) -> bool:
    matches = _PERIOD_RE.findall(str(path.resolve(strict=False)))
    return bool(matches) and all(p < "2026-05" for p in matches)


def _avail_offset_ms(dataset: str | None, frame: str) -> int:
    if dataset == "funding":
        return 0
    if dataset == "oi_metrics":
        return 300_000
    if frame not in FRAME_MS:
        raise ValueError(f"Unknown frame '{frame}' for dataset='{dataset}'")
    return FRAME_MS[frame]


def _check_decision_ms(decision_ms: int | None) -> None:
    if decision_ms is not None and int(decision_ms) > DEV_CUTOFF_MS:
        raise HoldoutBoundaryError(f"decision_ms={decision_ms} > DEV_CUTOFF_MS={DEV_CUTOFF_MS}")


def resolve_tier_bounds(
    tier: Tier, start_ms: int | None = None, end_ms: int | None = None, *,
    allow_selection: bool = False, allow_frozen_internal_audit: bool = False,
) -> tuple[int, int]:
    """Validate tier authorization and return effective [start_ms, end_ms) bounds."""
    if end_ms is not None and end_ms > DEV_CUTOFF_MS:
        raise HoldoutBoundaryError(f"end_ms={end_ms} > DEV_CUTOFF_MS={DEV_CUTOFF_MS}")
    if start_ms is not None and start_ms >= DEV_CUTOFF_MS:
        raise HoldoutBoundaryError(f"start_ms={start_ms} >= DEV_CUTOFF_MS={DEV_CUTOFF_MS}")
    if tier == "discovery":
        floor, ceil = 0, DISCOVERY_END_MS
    elif tier == "selection":
        if not allow_selection:
            raise TierAccessError("tier='selection' requires allow_selection=True")
        floor, ceil = DISCOVERY_END_MS, SELECTION_END_MS
    elif tier == "internal_audit":
        if not allow_frozen_internal_audit:
            raise TierAccessError("tier='internal_audit' requires allow_frozen_internal_audit=True")
        floor, ceil = SELECTION_END_MS, DEV_CUTOFF_MS
    else:
        raise ValueError(f"Unknown tier: {tier!r}")
    eff_start = floor if start_ms is None else max(int(start_ms), floor)
    if end_ms is not None and int(end_ms) > ceil:
        raise TierAccessError(f"end_ms={end_ms} > tier='{tier}' ceiling={ceil}")
    eff_end = ceil if end_ms is None else int(end_ms)
    if eff_start >= eff_end:
        raise ValueError(f"Empty range [{eff_start}, {eff_end}) for tier='{tier}'")
    return eff_start, eff_end


def list_dev_partitions(
    symbol: str, dataset: str = "klines", *, market_type: str = "perp", frame: str = "5m",
    tier: Tier = "discovery", start_ms: int | None = None, end_ms: int | None = None,
    allow_selection: bool = False, allow_frozen_internal_audit: bool = False,
    normalized_root: Path | str = CANONICAL_NORMALIZED_ROOT,
    repairs_root: Path | str | None = CANONICAL_REPAIRS_ROOT, prefer_repairs: bool = True,
) -> list[Path]:
    """Deterministically list pre-cutoff DEV partitions without enumerating >= 2026-05."""
    lo, hi = resolve_tier_bounds(tier, start_ms, end_ms, allow_selection=allow_selection, allow_frozen_internal_audit=allow_frozen_internal_audit)
    norm_root = assert_safe_dev_path(normalized_root)
    rep_root = assert_safe_dev_path(repairs_root) if repairs_root is not None else None
    rel = Path(f"market_type={market_type}") / f"symbol={symbol}" / f"dataset={dataset}" / f"frame={frame}"
    dataset_dir = assert_safe_dev_path(norm_root / rel)
    if not dataset_dir.is_dir():
        raise FileNotFoundError(f"DEV dataset directory not found: {dataset_dir}")
    p0, p1, files = _period_key(lo) if lo > 0 else "2020-01", _period_key(hi - 1), []
    for period in _iter_periods(p0, p1):
        pdir = dataset_dir / f"period={period}"
        if not pdir.is_dir():
            continue
        assert_safe_dev_path(pdir)
        for part in sorted(pdir.glob("*.parquet")):
            candidate = assert_safe_dev_path(part)
            if prefer_repairs and rep_root is not None and (rep := rep_root / rel / f"period={period}" / part.name).is_file():
                candidate = assert_safe_dev_path(rep)
            files.append(candidate)
    return files


def _read_cols(columns: list[str] | None, ts_col: str, path: Path) -> list[str] | None:
    if columns is None:
        return None
    extras = [ts_col, "available_ms"] if "available_ms" in pq.ParquetFile(path).schema_arrow.names else [ts_col]
    return list(dict.fromkeys([*columns, *extras]))


def _clip(
    table: pa.Table, ts_col: str, lo: int, hi: int, cols: list[str] | None,
    *, avail_offset_ms: int, decision_ms: int | None,
) -> pd.DataFrame:
    df = table.to_pandas()
    if ts_col not in df.columns:
        raise KeyError(f"Timestamp column '{ts_col}' not found in {list(df.columns)}")
    if "available_ms" not in df.columns:
        df["available_ms"] = df[ts_col] + avail_offset_ms
    mask = (df[ts_col] >= lo) & (df[ts_col] < hi) & (df[ts_col] < DEV_CUTOFF_MS) & (df["available_ms"] <= hi) & (df["available_ms"] <= DEV_CUTOFF_MS)
    if decision_ms is not None:
        mask &= df["available_ms"] <= int(decision_ms)
    df = df.loc[mask].sort_values(ts_col).drop_duplicates(subset=[ts_col], keep="last").reset_index(drop=True)
    return df.loc[:, cols] if cols is not None else df


def load_dev_parquet(
    path: Path | str, *, ts_col: str = "open_ms", dataset: str | None = "klines", frame: str = "5m",
    tier: Tier = "discovery", start_ms: int | None = None, end_ms: int | None = None,
    decision_ms: int | None = None, allow_selection: bool = False, allow_frozen_internal_audit: bool = False,
    columns: list[str] | None = None, allowed_roots: Sequence[Path | str] | None = None,
) -> pd.DataFrame:
    """Load one allowlisted DEV parquet file with pre-read footer and causal checks."""
    _check_decision_ms(decision_ms)
    lo, hi = resolve_tier_bounds(tier, start_ms, end_ms, allow_selection=allow_selection, allow_frozen_internal_audit=allow_frozen_internal_audit)
    safe = _assert_allowed_root(assert_safe_dev_path(path), allowed_roots)
    if not _has_verified_dev_period(safe):
        _check_footer_cutoff(safe, ts_col)
    return _clip(pq.read_table(safe, columns=_read_cols(columns, ts_col, safe)), ts_col, lo, hi, columns, avail_offset_ms=_avail_offset_ms(dataset, frame), decision_ms=decision_ms)


def load_dev_dataset(
    symbol: str, dataset: str = "klines", *, market_type: str = "perp", frame: str = "5m",
    tier: Tier = "discovery", start_ms: int | None = None, end_ms: int | None = None,
    decision_ms: int | None = None, columns: list[str] | None = None,
    allow_selection: bool = False, allow_frozen_internal_audit: bool = False,
    normalized_root: Path | str = CANONICAL_NORMALIZED_ROOT,
    repairs_root: Path | str | None = CANONICAL_REPAIRS_ROOT, prefer_repairs: bool = True,
) -> pd.DataFrame:
    """Load canonical read-only DEV dataset clipped strictly to tier bounds and available_ms."""
    _check_decision_ms(decision_ms)
    ts_col = TIMESTAMP_COL_BY_DATASET[dataset]
    lo, hi = resolve_tier_bounds(tier, start_ms, end_ms, allow_selection=allow_selection, allow_frozen_internal_audit=allow_frozen_internal_audit)
    paths = list_dev_partitions(
        symbol, dataset, market_type=market_type, frame=frame, tier=tier, start_ms=start_ms, end_ms=end_ms,
        allow_selection=allow_selection, allow_frozen_internal_audit=allow_frozen_internal_audit,
        normalized_root=normalized_root, repairs_root=repairs_root, prefer_repairs=prefer_repairs,
    )
    if not paths:
        return pd.DataFrame(columns=columns or [])
    tables = [pq.read_table(p, columns=_read_cols(columns, ts_col, p)) for p in paths]
    return _clip(pa.concat_tables(tables, promote_options="default"), ts_col, lo, hi, columns, avail_offset_ms=_avail_offset_ms(dataset, frame), decision_ms=decision_ms)


def load_ohlcv(symbol: str, *, frame: str = "5m", market_type: str = "perp", **kw) -> pd.DataFrame:
    return load_dev_dataset(symbol, "klines", market_type=market_type, frame=frame, **kw)


def load_funding(symbol: str, **kw) -> pd.DataFrame:
    return load_dev_dataset(symbol, "funding", market_type="perp", frame="settlement", **kw)


def load_open_interest(symbol: str, **kw) -> pd.DataFrame:
    return load_dev_dataset(symbol, "oi_metrics", market_type="perp", frame="5m", **kw)
