"""Thin read-only DEV data loader with tiered access guards and holdout wall."""

from __future__ import annotations

import datetime as dt
import re
from pathlib import Path
from typing import Literal

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

DISCOVERY_END_MS: int = 1735689600000  # 2025-01-01T00:00:00Z
SELECTION_END_MS: int = 1767225600000  # 2026-01-01T00:00:00Z
DEV_CUTOFF_MS: int = 1777593600000  # 2026-05-01T00:00:00Z

CANONICAL_NORMALIZED_ROOT = Path(
    "/root/workspace/quant/data/active/hybrid_ml/v1/normalized/venue=binance"
)
CANONICAL_REPAIRS_ROOT = Path(
    "/root/workspace/quant/data/active/hybrid_ml/v1/r2_repairs/venue=binance"
)
CANONICAL_FEATURE_V2_ROOT = Path(
    "/root/workspace/quant/data/active/hybrid_ml_features/v2/partitions/venue=binance/market_type=perp"
)
BLOCKED_PATH_MARKERS = ("s3_holdout", "prospective", "forward", "holdout_staging")
TIMESTAMP_COL_BY_DATASET = {
    "klines": "open_ms",
    "mark_klines": "open_ms",
    "index_klines": "open_ms",
    "premium_klines": "open_ms",
    "oi_metrics": "create_time_ms",
    "funding": "funding_time_ms",
}
_PERIOD_RE = re.compile(r"period=(\d{4}-\d{2})")
Tier = Literal["discovery", "selection", "internal_audit"]


class HoldoutBoundaryError(PermissionError):
    """Raised when a path or timestamp crosses the sealed holdout wall."""


class TierAccessError(PermissionError):
    """Raised when a caller requests a DEV tier without explicit authorization."""


def _period_key(ms: int) -> str:
    return dt.datetime.fromtimestamp(ms / 1000.0, tz=dt.UTC).strftime("%Y-%m")


def assert_safe_dev_path(path: Path | str) -> Path:
    """Reject blocked holdout/prospective/forward paths before any file open."""
    raw = Path(path)
    for text in (str(raw), str(raw.resolve(strict=False))):
        lower = text.lower()
        for marker in BLOCKED_PATH_MARKERS:
            if marker in lower:
                raise HoldoutBoundaryError(f"Blocked path marker '{marker}' in {text}")
        for match in _PERIOD_RE.finditer(text):
            if match.group(1) >= "2026-05":
                raise HoldoutBoundaryError(f"Blocked post-cutoff '{match.group(0)}' in {text}")
    return raw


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
    """List verified DEV parquet partitions for a symbol/dataset within tier bounds."""
    eff_start, eff_end = resolve_tier_bounds(
        tier, start_ms, end_ms,
        allow_selection=allow_selection, allow_frozen_internal_audit=allow_frozen_internal_audit,
    )
    norm_root = assert_safe_dev_path(normalized_root)
    rep_root = assert_safe_dev_path(repairs_root) if repairs_root is not None else None
    rel = Path(f"market_type={market_type}") / f"symbol={symbol}" / f"dataset={dataset}" / f"frame={frame}"
    dataset_dir = assert_safe_dev_path(norm_root / rel)
    if not dataset_dir.is_dir():
        raise FileNotFoundError(f"DEV dataset directory not found: {dataset_dir}")

    p0, p1 = _period_key(eff_start), _period_key(eff_end - 1)
    files: list[Path] = []
    for pdir in sorted(dataset_dir.iterdir()):
        if not pdir.is_dir() or not pdir.name.startswith("period="):
            continue
        period = pdir.name.split("=", 1)[1]
        if period >= "2026-05" or period < p0 or period > p1:
            continue
        assert_safe_dev_path(pdir)
        for part in sorted(pdir.glob("*.parquet")):
            candidate = assert_safe_dev_path(part)
            if prefer_repairs and rep_root is not None:
                repaired = rep_root / rel / pdir.name / part.name
                if repaired.is_file():
                    candidate = assert_safe_dev_path(repaired)
            files.append(candidate)
    return files


def _clip(table: pa.Table, ts_col: str, lo: int, hi: int, cols: list[str] | None) -> pd.DataFrame:
    df = table.to_pandas()
    if ts_col not in df.columns:
        raise KeyError(f"Timestamp column '{ts_col}' not found in {list(df.columns)}")
    mask = (df[ts_col] >= lo) & (df[ts_col] < hi) & (df[ts_col] < DEV_CUTOFF_MS)
    df = df.loc[mask].sort_values(ts_col).drop_duplicates(subset=[ts_col], keep="last").reset_index(drop=True)
    return df.loc[:, cols] if cols is not None else df


def load_dev_parquet(
    path: Path | str, *, ts_col: str = "open_ms", tier: Tier = "discovery",
    start_ms: int | None = None, end_ms: int | None = None,
    allow_selection: bool = False, allow_frozen_internal_audit: bool = False,
    columns: list[str] | None = None,
) -> pd.DataFrame:
    """Load a single DEV parquet file with strict path and tier boundary checks."""
    lo, hi = resolve_tier_bounds(
        tier, start_ms, end_ms,
        allow_selection=allow_selection, allow_frozen_internal_audit=allow_frozen_internal_audit,
    )
    safe = assert_safe_dev_path(path)
    read_cols = None if columns is None else list(dict.fromkeys([*columns, ts_col]))
    return _clip(pq.read_table(safe, columns=read_cols), ts_col, lo, hi, columns)


def load_dev_dataset(
    symbol: str, dataset: str = "klines", *, market_type: str = "perp", frame: str = "5m",
    tier: Tier = "discovery", start_ms: int | None = None, end_ms: int | None = None,
    columns: list[str] | None = None, allow_selection: bool = False,
    allow_frozen_internal_audit: bool = False,
    normalized_root: Path | str = CANONICAL_NORMALIZED_ROOT,
    repairs_root: Path | str | None = CANONICAL_REPAIRS_ROOT, prefer_repairs: bool = True,
) -> pd.DataFrame:
    """Load canonical read-only DEV dataset clipped strictly to < tier_end_ms."""
    ts_col = TIMESTAMP_COL_BY_DATASET[dataset]
    lo, hi = resolve_tier_bounds(
        tier, start_ms, end_ms,
        allow_selection=allow_selection, allow_frozen_internal_audit=allow_frozen_internal_audit,
    )
    paths = list_dev_partitions(
        symbol, dataset, market_type=market_type, frame=frame, tier=tier,
        start_ms=start_ms, end_ms=end_ms, allow_selection=allow_selection,
        allow_frozen_internal_audit=allow_frozen_internal_audit,
        normalized_root=normalized_root, repairs_root=repairs_root, prefer_repairs=prefer_repairs,
    )
    if not paths:
        return pd.DataFrame(columns=columns or [])
    read_cols = None if columns is None else list(dict.fromkeys([*columns, ts_col]))
    return _clip(pa.concat_tables([pq.read_table(p, columns=read_cols) for p in paths], promote_options="default"), ts_col, lo, hi, columns)


def load_ohlcv(symbol: str, *, frame: str = "5m", market_type: str = "perp", **kw) -> pd.DataFrame:
    return load_dev_dataset(symbol, "klines", market_type=market_type, frame=frame, **kw)


def load_funding(symbol: str, **kw) -> pd.DataFrame:
    return load_dev_dataset(symbol, "funding", market_type="perp", frame="settlement", **kw)


def load_open_interest(symbol: str, **kw) -> pd.DataFrame:
    return load_dev_dataset(symbol, "oi_metrics", market_type="perp", frame="5m", **kw)
