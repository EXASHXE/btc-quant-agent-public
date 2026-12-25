"""Partition listing, authorized parquet reading, projection, and dataset loaders."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from .manifest import (
    _authorize_dev_file,
    _manifest_path,
    authorize_scoped_dev_file,
    get_manifest_digest,
    load_dev_manifest,
)
from .schemas import (
    CANONICAL_SCHEMA_BINDINGS,
    _lookup_schema_binding,
    canonical_schema_registry_digest,
    verify_dataframe_schema,
)
from .scope import (
    _DEV_24_SYMBOLS_SET,
    ALLOWED_DEV_ROOTS,
    DATA_ROOT,
    DEV_CUTOFF_MS,
    EXCLUDED_SYMBOLS,
    TIMESTAMP_COL_BY_DATASET,
    ConsumedDevScope,
    HoldoutBoundaryError,
    Tier,
    _assert_symbol_dev_24,
    _avail_offset_ms,
    _check_decision_ms,
    assert_safe_dev_path,
    resolve_tier_bounds,
)


def _select_manifest_entries(
    manifest: dict[str, dict[str, Any]],
    *,
    symbol: str,
    dataset: str,
    market_type: str,
    frame: str,
    lo: int,
    hi: int,
    normalized_root: Path | str | None,
    repairs_root: Path | str | None,
    prefer_repairs: bool,
) -> list[tuple[str, dict[str, Any]]]:
    norm_pfx = str(assert_safe_dev_path(normalized_root)) if normalized_root is not None else None
    rep_pfx = str(assert_safe_dev_path(repairs_root)) if repairs_root is not None else None

    selected: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}
    for fpath, entry in manifest.items():
        if entry.get("symbol") != symbol or entry.get("dataset") != dataset:
            continue
        if entry.get("market_type") != market_type or entry.get("frame") != frame:
            continue
        if (
            entry.get("min_ts_ms") is not None
            and entry.get("max_ts_ms") is not None
            and (int(entry["max_ts_ms"]) < lo or int(entry["min_ts_ms"]) >= hi)
        ):
            continue
        if norm_pfx is not None or rep_pfx is not None:
            in_norm = norm_pfx is not None and fpath.startswith(norm_pfx)
            in_rep = rep_pfx is not None and fpath.startswith(rep_pfx)
            if not (in_norm or in_rep):
                continue
        key = (str(entry.get("period")), Path(fpath).name)
        is_repair = entry.get("root_id") == "r2_repairs"
        if (
            key not in selected
            or (prefer_repairs and is_repair)
            or (not prefer_repairs and not is_repair)
        ):
            selected[key] = (fpath, entry)
    return [pair for _key, pair in sorted(selected.items())]


def list_dev_partitions(
    symbol: str,
    dataset: str = "klines",
    *,
    market_type: str = "perp",
    frame: str = "5m",
    tier: Tier = "discovery",
    start_ms: int | None = None,
    end_ms: int | None = None,
    allow_selection: bool = False,
    allow_frozen_internal_audit: bool = False,
    normalized_root: Path | str | None = None,
    repairs_root: Path | str | None = None,
    prefer_repairs: bool = True,
    manifest_path: Path | str | None = None,
    strict_partition_avail_lt_wall: bool = True,
) -> list[Path]:
    """Resolve pre-authorized DEV partitions strictly via the trusted manifest (zero dir scans)."""
    _assert_symbol_dev_24(symbol)
    lo, hi = resolve_tier_bounds(
        tier,
        start_ms,
        end_ms,
        allow_selection=allow_selection,
        allow_frozen_internal_audit=allow_frozen_internal_audit,
    )
    manifest = load_dev_manifest(manifest_path)
    entries = _select_manifest_entries(
        manifest,
        symbol=symbol,
        dataset=dataset,
        market_type=market_type,
        frame=frame,
        lo=lo,
        hi=hi,
        normalized_root=normalized_root,
        repairs_root=repairs_root,
        prefer_repairs=prefer_repairs,
    )
    authorized_paths: list[Path] = []
    for fpath, _entry in entries:
        safe, _ = _authorize_dev_file(
            fpath,
            tier=tier,
            allow_selection=allow_selection,
            allow_frozen_internal_audit=allow_frozen_internal_audit,
            manifest_path=manifest_path,
            strict_partition_avail_lt_wall=strict_partition_avail_lt_wall,
        )
        authorized_paths.append(safe)
    return authorized_paths


def list_scoped_dev_partitions(
    scope: ConsumedDevScope,
    symbol: str,
    dataset: str = "klines",
    *,
    market_type: str = "perp",
    frame: str = "5m",
    normalized_root: Path | str | None = None,
    repairs_root: Path | str | None = None,
    prefer_repairs: bool = True,
    manifest_path: Path | str | None = None,
) -> list[Path]:
    """Resolve manifest-authorized partitions within an explicit ConsumedDevScope (zero dir scans)."""
    sym = scope.assert_symbol_allowed(symbol)
    manifest = load_dev_manifest(manifest_path)
    entries = _select_manifest_entries(
        manifest,
        symbol=sym,
        dataset=dataset,
        market_type=market_type,
        frame=frame,
        lo=scope.start_ms,
        hi=scope.end_ms,
        normalized_root=normalized_root,
        repairs_root=repairs_root,
        prefer_repairs=prefer_repairs,
    )
    authorized_paths: list[Path] = []
    for fpath, _entry in entries:
        safe, _ = authorize_scoped_dev_file(
            fpath,
            scope=scope,
            manifest_path=manifest_path,
        )
        authorized_paths.append(safe)
    return authorized_paths


def _clip_and_project(
    table: pa.Table,
    ts_col: str,
    lo: int,
    hi: int,
    cols: Sequence[str] | None,
    *,
    avail_offset_ms: int,
    decision_ms: int | None,
    reject_wall_available_rows: bool = True,
) -> pd.DataFrame:
    df = table.to_pandas()
    if ts_col not in df.columns:
        raise KeyError(f"Timestamp column '{ts_col}' not found in {list(df.columns)}")
    if "available_ms" not in df.columns:
        df["available_ms"] = df[ts_col] + avail_offset_ms

    # Unconditionally fail closed if raw parquet content reaches >= W (no read-then-filter).
    _ = reject_wall_available_rows
    if len(df) > 0:
        if bool((df[ts_col] >= DEV_CUTOFF_MS).any()):
            raise HoldoutBoundaryError(
                f"Parquet content violation: found {ts_col} >= DEV_CUTOFF_MS={DEV_CUTOFF_MS}"
            )
        if bool((df["available_ms"] >= DEV_CUTOFF_MS).any()):
            raise HoldoutBoundaryError(
                f"Parquet content violation: found available_ms >= DEV_CUTOFF_MS={DEV_CUTOFF_MS}"
            )

    # Strict wall rule: source_ts < W AND available_ms < W.
    # Preserve raw duplicate timestamps (no silent drop_duplicates before downstream integrity checks).
    mask = (
        (df[ts_col] >= lo)
        & (df[ts_col] < hi)
        & (df[ts_col] < DEV_CUTOFF_MS)
        & (df["available_ms"] <= hi)
        & (df["available_ms"] < DEV_CUTOFF_MS)
    )
    if decision_ms is not None:
        mask &= df["available_ms"] <= int(decision_ms)
    df = (
        df.loc[mask]
        .sort_values([ts_col, "available_ms"], kind="mergesort")
        .reset_index(drop=True)
    )
    if cols is not None:
        out_cols = list(dict.fromkeys([*cols, "available_ms"]))
        return df.loc[:, out_cols]
    return df


def _read_authorized_tables(
    authorized: Sequence[tuple[Path, dict[str, Any]]],
    *,
    ts_col: str,
    columns: Sequence[str] | None,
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
    path: Path | str,
    *,
    ts_col: str = "open_ms",
    dataset: str | None = "klines",
    frame: str = "5m",
    tier: Tier = "discovery",
    start_ms: int | None = None,
    end_ms: int | None = None,
    decision_ms: int | None = None,
    allow_selection: bool = False,
    allow_frozen_internal_audit: bool = False,
    columns: Sequence[str] | None = None,
    manifest_path: Path | str | None = None,
    strict_partition_avail_lt_wall: bool = True,
) -> pd.DataFrame:
    """Load one manifest-authorized DEV parquet file; ALWAYS retains available_ms (< W)."""
    _check_decision_ms(decision_ms)
    lo, hi = resolve_tier_bounds(
        tier,
        start_ms,
        end_ms,
        allow_selection=allow_selection,
        allow_frozen_internal_audit=allow_frozen_internal_audit,
    )
    safe, entry = _authorize_dev_file(
        path,
        tier=tier,
        allow_selection=allow_selection,
        allow_frozen_internal_audit=allow_frozen_internal_audit,
        manifest_path=manifest_path,
        strict_partition_avail_lt_wall=strict_partition_avail_lt_wall,
    )
    eff_ts_col = str(entry.get("ts_col") or ts_col)
    eff_ds = str(entry.get("dataset") or dataset or "klines")
    eff_frame = str(entry.get("frame") or frame)
    table = _read_authorized_tables([(safe, entry)], ts_col=eff_ts_col, columns=columns)
    return _clip_and_project(
        table,
        eff_ts_col,
        lo,
        hi,
        columns,
        avail_offset_ms=_avail_offset_ms(eff_ds, eff_frame),
        decision_ms=decision_ms,
        reject_wall_available_rows=strict_partition_avail_lt_wall,
    )


def load_dev_dataset(
    symbol: str,
    dataset: str = "klines",
    *,
    market_type: str = "perp",
    frame: str = "5m",
    tier: Tier = "discovery",
    start_ms: int | None = None,
    end_ms: int | None = None,
    decision_ms: int | None = None,
    columns: Sequence[str] | None = None,
    allow_selection: bool = False,
    allow_frozen_internal_audit: bool = False,
    normalized_root: Path | str | None = None,
    repairs_root: Path | str | None = None,
    prefer_repairs: bool = True,
    manifest_path: Path | str | None = None,
    strict_partition_avail_lt_wall: bool = True,
) -> pd.DataFrame:
    """Load manifest-authorized DEV dataset; ALWAYS retains available_ms (< W)."""
    _assert_symbol_dev_24(symbol)
    _check_decision_ms(decision_ms)
    ts_col = TIMESTAMP_COL_BY_DATASET[dataset]
    lo, hi = resolve_tier_bounds(
        tier,
        start_ms,
        end_ms,
        allow_selection=allow_selection,
        allow_frozen_internal_audit=allow_frozen_internal_audit,
    )
    paths = list_dev_partitions(
        symbol,
        dataset,
        market_type=market_type,
        frame=frame,
        tier=tier,
        start_ms=start_ms,
        end_ms=end_ms,
        allow_selection=allow_selection,
        allow_frozen_internal_audit=allow_frozen_internal_audit,
        normalized_root=normalized_root,
        repairs_root=repairs_root,
        prefer_repairs=prefer_repairs,
        manifest_path=manifest_path,
        strict_partition_avail_lt_wall=strict_partition_avail_lt_wall,
    )
    if not paths:
        out_cols = list(dict.fromkeys([*columns, "available_ms"])) if columns is not None else []
        return pd.DataFrame(columns=out_cols)
    authorized = [
        _authorize_dev_file(
            p,
            tier=tier,
            allow_selection=allow_selection,
            allow_frozen_internal_audit=allow_frozen_internal_audit,
            manifest_path=manifest_path,
            strict_partition_avail_lt_wall=strict_partition_avail_lt_wall,
        )
        for p in paths
    ]
    table = _read_authorized_tables(authorized, ts_col=ts_col, columns=columns)
    return _clip_and_project(
        table,
        ts_col,
        lo,
        hi,
        columns,
        avail_offset_ms=_avail_offset_ms(dataset, frame),
        decision_ms=decision_ms,
        reject_wall_available_rows=strict_partition_avail_lt_wall,
    )


def load_scoped_dev_dataset(
    scope: ConsumedDevScope,
    symbol: str,
    dataset: str = "klines",
    *,
    market_type: str = "perp",
    frame: str = "5m",
    decision_ms: int | None = None,
    columns: Sequence[str] | None = None,
    normalized_root: Path | str | None = None,
    repairs_root: Path | str | None = None,
    prefer_repairs: bool = True,
    manifest_path: Path | str | None = None,
    verify_schema: bool = True,
) -> pd.DataFrame:
    """Load consumed-DEV dataset authorized strictly by an explicit ConsumedDevScope."""
    sym = scope.assert_symbol_allowed(symbol)
    _check_decision_ms(decision_ms)
    ts_col = TIMESTAMP_COL_BY_DATASET[dataset]
    paths = list_scoped_dev_partitions(
        scope,
        sym,
        dataset,
        market_type=market_type,
        frame=frame,
        normalized_root=normalized_root,
        repairs_root=repairs_root,
        prefer_repairs=prefer_repairs,
        manifest_path=manifest_path,
    )
    if not paths:
        out_cols = list(dict.fromkeys([*columns, "available_ms"])) if columns is not None else []
        return pd.DataFrame(columns=out_cols)
    authorized = [
        authorize_scoped_dev_file(p, scope=scope, manifest_path=manifest_path) for p in paths
    ]
    table = _read_authorized_tables(authorized, ts_col=ts_col, columns=columns)
    df = _clip_and_project(
        table,
        ts_col,
        scope.start_ms,
        scope.end_ms,
        columns,
        avail_offset_ms=_avail_offset_ms(dataset, frame),
        decision_ms=decision_ms,
        reject_wall_available_rows=scope.strict_partition_avail_lt_wall,
    )
    if verify_schema:
        binding = _lookup_schema_binding(market_type, dataset, frame)
        if binding is not None:
            verify_dataframe_schema(
                df,
                binding,
                require_all_bound_cols=(columns is None),
            )
    return df


def resolve_canonical_bindings(manifest_path: Path | str | None = None) -> dict[str, Any]:
    """Resolve canonical DEV roots, manifest digest, and schema registry digest at runtime."""
    mf_path = _manifest_path(manifest_path)
    manifest = load_dev_manifest(mf_path)
    dev24_files = sum(
        1 for e in manifest.values() if e.get("symbol") in _DEV_24_SYMBOLS_SET
    )
    hype_files = sum(
        1 for e in manifest.values() if e.get("symbol") in EXCLUDED_SYMBOLS
    )
    return {
        "data_root": str(DATA_ROOT),
        "allowed_dev_roots": [str(r) for r in ALLOWED_DEV_ROOTS],
        "manifest_path": str(mf_path),
        "manifest_sha256": get_manifest_digest(mf_path),
        "manifest_total_files": len(manifest),
        "manifest_dev24_files": dev24_files,
        "manifest_excluded_hype_files": hype_files,
        "dev_cutoff_ms": DEV_CUTOFF_MS,
        "schema_registry_digest": canonical_schema_registry_digest(),
        "schema_binding_digests": {
            k: v.binding_digest() for k, v in sorted(CANONICAL_SCHEMA_BINDINGS.items())
        },
    }


def load_ohlcv(symbol: str, *, frame: str = "5m", market_type: str = "perp", **kw: Any) -> pd.DataFrame:
    return load_dev_dataset(symbol, "klines", market_type=market_type, frame=frame, **kw)


def load_funding(symbol: str, **kw: Any) -> pd.DataFrame:
    return load_dev_dataset(symbol, "funding", market_type="perp", frame="settlement", **kw)


def load_open_interest(symbol: str, **kw: Any) -> pd.DataFrame:
    """Load 5m OI metrics (NOTE: +5m available_ms is conservative assumption, not verified latency)."""
    return load_dev_dataset(symbol, "oi_metrics", market_type="perp", frame="5m", **kw)
