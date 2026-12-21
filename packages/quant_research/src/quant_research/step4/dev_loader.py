"""Thin read-only DEV loader gated by a trusted DEV-only file manifest.

Causal Contract:
- Every downstream research join MUST enforce as-of alignment: feature.available_ms <= decision_ms.
- OI +5m (create_time_ms + 300_000) is a conservative availability assumption, NOT verified
  exchange publication latency.
- Both load_dev_parquet() and load_dev_dataset() route through one pre-open manifest gate
  (_authorize_dev_file) and ALWAYS retain the available_ms column even under column projection.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any, Literal

import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

DISCOVERY_END_MS, SELECTION_END_MS, DEV_CUTOFF_MS = 1735689600000, 1767225600000, 1777593600000
MAX_DEV_PERIOD = "2026-04"
BLOCKED_PATH_MARKERS = ("s3_holdout", "prospective", "forward", "holdout_staging", "2026q2", "expansion")
TIMESTAMP_COL_BY_DATASET = {
    "klines": "open_ms", "mark_klines": "open_ms", "index_klines": "open_ms",
    "premium_klines": "open_ms", "oi_metrics": "create_time_ms", "funding": "funding_time_ms",
    "features": "open_ms", "cross_asset_1h": "open_time_ms",
}
FRAME_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}
_PERIOD_RE = re.compile(r"period=(\d{4}-\d{2})")
_MANIFEST_CACHE: dict[tuple[str, int, int], dict[str, dict[str, Any]]] = {}
Tier = Literal["discovery", "selection", "internal_audit"]


class HoldoutBoundaryError(PermissionError):
    """Raised when a path or manifest entry crosses the sealed holdout wall or lacks trust."""


class TierAccessError(PermissionError):
    """Raised when a caller requests a tier or spans past its boundary without authorization."""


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
    """Reject blocked paths lexically FIRST (zero fs access), then after resolve."""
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
DEFAULT_MANIFEST_PATH = Path(
    os.environ.get(
        "QUANT_DEV_MANIFEST",
        "/root/workspace/quant/evidence/PKG-STEP4-P0-PREP-20261221/dev_file_manifest.json",
    )
)


def _avail_offset_ms(dataset: str | None, frame: str) -> int:
    # Conservative assumption: OI +5m (300_000 ms) is NOT verified exchange publication latency.
    if dataset == "funding":
        return 0
    if dataset == "oi_metrics":
        return 300_000
    if dataset == "cross_asset_1h":
        return FRAME_MS["1h"]
    if frame not in FRAME_MS:
        raise ValueError(f"Unknown frame '{frame}' for dataset='{dataset}'")
    return FRAME_MS[frame]


def _classify_tier(min_ts_ms: int, max_ts_ms: int, max_available_ms: int) -> str:
    if max_ts_ms >= DEV_CUTOFF_MS or max_available_ms > DEV_CUTOFF_MS:
        return "blocked_holdout"
    if max_ts_ms < DISCOVERY_END_MS and max_available_ms <= DISCOVERY_END_MS:
        return "discovery"
    if min_ts_ms >= DISCOVERY_END_MS and max_ts_ms < SELECTION_END_MS and max_available_ms <= SELECTION_END_MS:
        return "selection"
    if min_ts_ms >= SELECTION_END_MS and max_ts_ms < DEV_CUTOFF_MS and max_available_ms <= DEV_CUTOFF_MS:
        return "internal_audit"
    return "multi_tier"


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


def _manifest_path(manifest_path: Path | str | None) -> Path:
    if manifest_path is not None:
        return Path(manifest_path)
    return Path(os.environ.get("QUANT_DEV_MANIFEST", str(DEFAULT_MANIFEST_PATH)))


def load_dev_manifest(manifest_path: Path | str | None = None) -> dict[str, dict[str, Any]]:
    """Load and cache the trusted DEV-only file manifest keyed by resolved absolute path."""
    path = _manifest_path(manifest_path).resolve(strict=False)
    if not path.is_file():
        raise HoldoutBoundaryError(f"Trusted DEV manifest missing: {path}")
    st = path.stat()
    key = (str(path), st.st_mtime_ns, st.st_size)
    if key in _MANIFEST_CACHE:
        return _MANIFEST_CACHE[key]
    data = json.loads(path.read_text(encoding="utf-8"))
    files = data.get("files")
    if not isinstance(files, dict):
        raise HoldoutBoundaryError(f"Invalid DEV manifest format: {path}")
    _MANIFEST_CACHE[key] = files
    return files


def _authorize_dev_file(
    path: Path | str, *, tier: Tier, allow_selection: bool, allow_frozen_internal_audit: bool,
    manifest_path: Path | str | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Single fail-closed pre-open authorization gate for all DEV parquet reads."""
    safe = assert_safe_dev_path(path)
    resolved_key = str(safe.resolve(strict=False))
    manifest = load_dev_manifest(manifest_path)
    entry = manifest.get(resolved_key)
    if entry is None:
        raise HoldoutBoundaryError(f"File not in trusted DEV manifest: {resolved_key}")
    if (
        entry.get("status") != "authorized"
        or int(entry["max_ts_ms"]) >= DEV_CUTOFF_MS
        or int(entry["max_available_ms"]) > DEV_CUTOFF_MS
    ):
        raise HoldoutBoundaryError(
            f"Manifest rejected file {resolved_key}: status={entry.get('status')} "
            f"max_ts_ms={entry.get('max_ts_ms')} max_available_ms={entry.get('max_available_ms')}"
        )
    if not safe.is_file() or safe.stat().st_size != int(entry["size_bytes"]):
        raise HoldoutBoundaryError(f"Manifest size mismatch or missing file: {resolved_key}")
    max_ts, max_av = int(entry["max_ts_ms"]), int(entry["max_available_ms"])
    if tier == "discovery" and (max_ts >= DISCOVERY_END_MS or max_av > DISCOVERY_END_MS):
        raise TierAccessError(f"tier='discovery' denied for {resolved_key} (max_ts={max_ts}, max_av={max_av})")
    if tier == "selection" and (not allow_selection or max_ts >= SELECTION_END_MS or max_av > SELECTION_END_MS):
        raise TierAccessError(f"tier='selection' denied for {resolved_key} (max_ts={max_ts}, max_av={max_av})")
    if tier == "internal_audit" and not allow_frozen_internal_audit:
        raise TierAccessError(f"tier='internal_audit' denied for {resolved_key}")
    return safe, entry


def build_dev_file_manifest(
    candidates: Iterable[dict[str, Any]], *, output_path: Path | str | None = None, strict: bool = True,
) -> dict[str, Any]:
    """Offline helper: scan pre-cutoff DEV candidate dicts and emit trusted dev_file_manifest.json.

    Each candidate dict requires: path, root_id, dataset, symbol, period, market_type, frame.
    Fails closed (raises HoldoutBoundaryError if strict=True, else marks status='rejected_cutoff')
    whenever max_ts_ms >= DEV_CUTOFF_MS or max_available_ms > DEV_CUTOFF_MS.
    """
    files: dict[str, dict[str, Any]] = {}
    authorized, rejected = 0, 0
    for spec in candidates:
        safe = assert_safe_dev_path(spec["path"])
        resolved = safe.resolve(strict=False)
        dataset, frame = str(spec["dataset"]), str(spec["frame"])
        ts_col = str(spec.get("ts_col") or TIMESTAMP_COL_BY_DATASET[dataset])
        pf = pq.ParquetFile(resolved)
        has_avail = "available_ms" in pf.schema_arrow.names
        read_cols = [ts_col, "available_ms"] if has_avail else [ts_col]
        tbl = pf.read(columns=read_cols)
        n_rows = int(tbl.num_rows)
        if n_rows == 0:
            raise HoldoutBoundaryError(f"Empty parquet cannot be authorized: {resolved}")
        ts_col_arr = tbl[ts_col]
        min_ts = int(pc.min(ts_col_arr).as_py())
        max_ts = int(pc.max(ts_col_arr).as_py())
        max_av = (
            int(pc.max(tbl["available_ms"]).as_py())
            if has_avail
            else max_ts + _avail_offset_ms(dataset, frame)
        )
        tier_label = _classify_tier(min_ts, max_ts, max_av)
        status = "authorized" if tier_label != "blocked_holdout" else "rejected_cutoff"
        if status != "authorized":
            rejected += 1
            if strict:
                raise HoldoutBoundaryError(
                    f"Refusing to authorize {resolved}: max_ts_ms={max_ts}, max_available_ms={max_av}"
                )
        else:
            authorized += 1
        files[str(resolved)] = {
            "root_id": str(spec["root_id"]), "dataset": dataset, "symbol": str(spec["symbol"]),
            "period": str(spec["period"]), "market_type": str(spec.get("market_type", "perp")),
            "frame": frame, "ts_col": ts_col, "has_avail": has_avail,
            "min_ts_ms": min_ts, "max_ts_ms": max_ts, "max_available_ms": max_av,
            "tier": tier_label, "row_count": n_rows, "size_bytes": int(resolved.stat().st_size),
            "status": status,
        }
    manifest = {
        "schema_version": "1.0",
        "generated_utc": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cutoff_ms_exclusive": DEV_CUTOFF_MS,
        "discovery_end_ms": DISCOVERY_END_MS,
        "selection_end_ms": SELECTION_END_MS,
        "authorized_count": authorized,
        "rejected_count": rejected,
        "max_ts_ms_authorized": max((v["max_ts_ms"] for v in files.values() if v["status"] == "authorized"), default=None),
        "max_available_ms_authorized": max((v["max_available_ms"] for v in files.values() if v["status"] == "authorized"), default=None),
        "files": dict(sorted(files.items())),
    }
    if output_path is not None:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        lines = ["{"]
        top_keys = [k for k in manifest if k != "files"]
        for k in top_keys:
            lines.append(f'  "{k}": {json.dumps(manifest[k])},')
        lines.append('  "files": {')
        fkeys = list(manifest["files"].keys())
        for i, fk in enumerate(fkeys):
            comma = "," if i < len(fkeys) - 1 else ""
            lines.append(f"    {json.dumps(fk)}: {json.dumps(manifest['files'][fk], separators=(',', ':'))}{comma}")
        lines.append("  }\n}")
        out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return manifest


def list_dev_partitions(
    symbol: str, dataset: str = "klines", *, market_type: str = "perp", frame: str = "5m",
    tier: Tier = "discovery", start_ms: int | None = None, end_ms: int | None = None,
    allow_selection: bool = False, allow_frozen_internal_audit: bool = False,
    normalized_root: Path | str | None = None, repairs_root: Path | str | None = None,
    prefer_repairs: bool = True, manifest_path: Path | str | None = None,
) -> list[Path]:
    """Resolve pre-authorized DEV partitions strictly via the trusted manifest (zero dir scans)."""
    lo, hi = resolve_tier_bounds(
        tier, start_ms, end_ms,
        allow_selection=allow_selection, allow_frozen_internal_audit=allow_frozen_internal_audit,
    )
    norm_pfx = str(assert_safe_dev_path(normalized_root).resolve(strict=False)) if normalized_root is not None else None
    rep_pfx = str(assert_safe_dev_path(repairs_root).resolve(strict=False)) if repairs_root is not None else None
    manifest = load_dev_manifest(manifest_path)

    selected: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}
    for fpath, entry in manifest.items():
        if entry.get("symbol") != symbol or entry.get("dataset") != dataset:
            continue
        if entry.get("market_type") != market_type or entry.get("frame") != frame:
            continue
        if int(entry["max_ts_ms"]) < lo or int(entry["min_ts_ms"]) >= hi:
            continue
        if norm_pfx is not None or rep_pfx is not None:
            in_norm = norm_pfx is not None and fpath.startswith(norm_pfx)
            in_rep = rep_pfx is not None and fpath.startswith(rep_pfx)
            if not (in_norm or in_rep):
                continue
        key = (str(entry.get("period")), Path(fpath).name)
        is_repair = entry.get("root_id") == "r2_repairs"
        if key not in selected or (prefer_repairs and is_repair) or (not prefer_repairs and not is_repair):
            selected[key] = (fpath, entry)

    authorized_paths: list[Path] = []
    for _key, (fpath, _entry) in sorted(selected.items()):
        safe, _ = _authorize_dev_file(
            fpath, tier=tier, allow_selection=allow_selection,
            allow_frozen_internal_audit=allow_frozen_internal_audit, manifest_path=manifest_path,
        )
        authorized_paths.append(safe)
    return authorized_paths


def _clip_and_project(
    table: pa.Table, ts_col: str, lo: int, hi: int, cols: Sequence[str] | None,
    *, avail_offset_ms: int, decision_ms: int | None,
) -> pd.DataFrame:
    df = table.to_pandas()
    if ts_col not in df.columns:
        raise KeyError(f"Timestamp column '{ts_col}' not found in {list(df.columns)}")
    if "available_ms" not in df.columns:
        df["available_ms"] = df[ts_col] + avail_offset_ms
    mask = (
        (df[ts_col] >= lo) & (df[ts_col] < hi) & (df[ts_col] < DEV_CUTOFF_MS)
        & (df["available_ms"] <= hi) & (df["available_ms"] <= DEV_CUTOFF_MS)
    )
    if decision_ms is not None:
        mask &= df["available_ms"] <= int(decision_ms)
    df = df.loc[mask].sort_values(ts_col).drop_duplicates(subset=[ts_col], keep="last").reset_index(drop=True)
    if cols is not None:
        out_cols = list(dict.fromkeys([*cols, "available_ms"]))
        return df.loc[:, out_cols]
    return df


def _read_authorized_tables(
    authorized: Sequence[tuple[Path, dict[str, Any]]], *, ts_col: str, columns: Sequence[str] | None,
) -> pa.Table:
    tables: list[pa.Table] = []
    for safe, entry in authorized:
        read_cols = None
        if columns is not None:
            extras = [ts_col, "available_ms"] if entry.get("has_avail") else [ts_col]
            read_cols = list(dict.fromkeys([*columns, *extras]))
        tables.append(pq.read_table(safe, columns=read_cols))
    return tables[0] if len(tables) == 1 else pa.concat_tables(tables, promote_options="default")


def load_dev_parquet(
    path: Path | str, *, ts_col: str = "open_ms", dataset: str | None = "klines", frame: str = "5m",
    tier: Tier = "discovery", start_ms: int | None = None, end_ms: int | None = None,
    decision_ms: int | None = None, allow_selection: bool = False,
    allow_frozen_internal_audit: bool = False, columns: Sequence[str] | None = None,
    manifest_path: Path | str | None = None,
) -> pd.DataFrame:
    """Load one manifest-authorized DEV parquet file; ALWAYS retains available_ms."""
    _check_decision_ms(decision_ms)
    lo, hi = resolve_tier_bounds(
        tier, start_ms, end_ms,
        allow_selection=allow_selection, allow_frozen_internal_audit=allow_frozen_internal_audit,
    )
    safe, entry = _authorize_dev_file(
        path, tier=tier, allow_selection=allow_selection,
        allow_frozen_internal_audit=allow_frozen_internal_audit, manifest_path=manifest_path,
    )
    eff_ts_col = str(entry.get("ts_col") or ts_col)
    eff_ds = str(entry.get("dataset") or dataset or "klines")
    eff_frame = str(entry.get("frame") or frame)
    table = _read_authorized_tables([(safe, entry)], ts_col=eff_ts_col, columns=columns)
    return _clip_and_project(
        table, eff_ts_col, lo, hi, columns,
        avail_offset_ms=_avail_offset_ms(eff_ds, eff_frame), decision_ms=decision_ms,
    )


def load_dev_dataset(
    symbol: str, dataset: str = "klines", *, market_type: str = "perp", frame: str = "5m",
    tier: Tier = "discovery", start_ms: int | None = None, end_ms: int | None = None,
    decision_ms: int | None = None, columns: Sequence[str] | None = None,
    allow_selection: bool = False, allow_frozen_internal_audit: bool = False,
    normalized_root: Path | str | None = None, repairs_root: Path | str | None = None,
    prefer_repairs: bool = True, manifest_path: Path | str | None = None,
) -> pd.DataFrame:
    """Load manifest-authorized DEV dataset; ALWAYS retains available_ms."""
    _check_decision_ms(decision_ms)
    ts_col = TIMESTAMP_COL_BY_DATASET[dataset]
    lo, hi = resolve_tier_bounds(
        tier, start_ms, end_ms,
        allow_selection=allow_selection, allow_frozen_internal_audit=allow_frozen_internal_audit,
    )
    paths = list_dev_partitions(
        symbol, dataset, market_type=market_type, frame=frame, tier=tier,
        start_ms=start_ms, end_ms=end_ms, allow_selection=allow_selection,
        allow_frozen_internal_audit=allow_frozen_internal_audit,
        normalized_root=normalized_root, repairs_root=repairs_root,
        prefer_repairs=prefer_repairs, manifest_path=manifest_path,
    )
    if not paths:
        out_cols = list(dict.fromkeys([*columns, "available_ms"])) if columns is not None else []
        return pd.DataFrame(columns=out_cols)
    authorized = [
        _authorize_dev_file(
            p, tier=tier, allow_selection=allow_selection,
            allow_frozen_internal_audit=allow_frozen_internal_audit, manifest_path=manifest_path,
        )
        for p in paths
    ]
    table = _read_authorized_tables(authorized, ts_col=ts_col, columns=columns)
    return _clip_and_project(
        table, ts_col, lo, hi, columns,
        avail_offset_ms=_avail_offset_ms(dataset, frame), decision_ms=decision_ms,
    )


def load_ohlcv(symbol: str, *, frame: str = "5m", market_type: str = "perp", **kw) -> pd.DataFrame:
    return load_dev_dataset(symbol, "klines", market_type=market_type, frame=frame, **kw)


def load_funding(symbol: str, **kw) -> pd.DataFrame:
    return load_dev_dataset(symbol, "funding", market_type="perp", frame="settlement", **kw)


def load_open_interest(symbol: str, **kw) -> pd.DataFrame:
    """Load 5m OI metrics (NOTE: +5m available_ms is conservative assumption, not verified latency)."""
    return load_dev_dataset(symbol, "oi_metrics", market_type="perp", frame="5m", **kw)
