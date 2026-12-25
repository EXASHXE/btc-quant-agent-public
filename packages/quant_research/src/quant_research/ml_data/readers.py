"""Lightweight shared readers for SQLite, Parquet, DuckDB, and adaptable DATA-01 inventories."""

from __future__ import annotations

import glob
import importlib
import json
import os
import re
import sqlite3
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from .._common import ResearchError, local_path, timestamp
from ..data_store import APP_ID, DEV_ONLY, SEALED_APP_ID, SEALED_FINAL_HOLDOUT, _read_path
from ..records import (
    ARCHIVE_FINAL_BAR,
    ARCHIVE_SETTLEMENT_EVENT,
    MODELED_CONSERVATIVE_LAG,
)
from ..validation import package2_plan
from .contracts import (
    FRAME_MS,
    ConflictPolicy,
    LineageStatus,
    MissingPartitionError,
    NormalizedFrame,
    PartitionKey,
    TimeUnit,
    normalize_dataset_kind,
    normalize_frame,
    normalize_market_type,
    normalize_symbol,
    to_utc_ms,
)
from .normalization import normalize_frame as normalize_dataframe

_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PERIOD_YM_RE = re.compile(r"^(\d{4})-(\d{2})(?:-(\d{2}))?$")
_PAREN_NOTE_RE = re.compile(r"\s*\([^)]*\)\s*$")
_INVENTORY_SCHEMA_V1 = "QUANT_ML_DATA_INVENTORY_V1"


def research_holdout_start_ms() -> int:
    """Return the locked physical holdout cutoff timestamp in UTC epoch ms."""
    return int(package2_plan().final_holdout.start_ms)


def _check_safe_path(path: Path | str, *, enforce_research_boundary: bool = True) -> Path:
    resolved = local_path(path)
    if enforce_research_boundary and any(
        "holdout" in part.casefold() for part in resolved.parts
    ):
        raise ResearchError(f"Holdout path is excluded from ordinary research: {resolved}")
    return resolved


def _resolve_time_bounds(
    start_ms: int | None,
    end_ms: int | None,
    *,
    enforce_research_boundary: bool = True,
) -> tuple[int | None, int | None]:
    if start_ms is not None:
        timestamp(start_ms)
    if end_ms is not None:
        timestamp(end_ms)
    if start_ms is not None and end_ms is not None and start_ms >= end_ms:
        raise ResearchError(f"Invalid time window: start_ms ({start_ms}) >= end_ms ({end_ms})")
    if enforce_research_boundary:
        cutoff = research_holdout_start_ms()
        if start_ms is not None and start_ms >= cutoff:
            raise ResearchError(
                f"Requested start_ms ({start_ms}) overlaps sealed holdout (>= {cutoff})"
            )
        if end_ms is not None and end_ms > cutoff:
            raise ResearchError(
                f"Requested end_ms ({end_ms}) exceeds sealed holdout boundary ({cutoff})"
            )
        effective_end = cutoff if end_ms is None else min(end_ms, cutoff)
        return start_ms, effective_end
    return start_ms, end_ms


def _slice_normalized_window(
    frame: NormalizedFrame,
    start_ms: int | None,
    end_ms: int | None,
    *,
    on_conflict: ConflictPolicy = "raise",
) -> NormalizedFrame:
    df = frame.data
    if df.empty or (start_ms is None and end_ms is None):
        return frame
    mask = pd.Series(True, index=df.index)
    if start_ms is not None:
        mask &= df["available_ms"] >= start_ms
    if end_ms is not None:
        mask &= df["available_ms"] < end_ms
    if mask.all():
        return frame
    sliced = df.loc[mask].reset_index(drop=True)
    # Drop columns that were absent in the original source so missing_optional_columns stays accurate.
    absent_cols = [c for c in frame.missingness.missing_optional_columns if c in sliced.columns]
    sliced_for_norm = sliced.drop(columns=absent_cols) if absent_cols else sliced
    recomputed = normalize_dataframe(
        sliced_for_norm,
        frame.partition,
        source_backend=frame.provenance.source_backend,
        source_paths=frame.provenance.source_paths,
        time_unit="ms",
        availability_basis=frame.provenance.availability_basis,
        inventory_tags=frame.provenance.inventory_tags,
        on_conflict=on_conflict,
    )
    if frame.quarantined is not None and not frame.quarantined.empty:
        return NormalizedFrame(
            data=recomputed.data,
            partition=recomputed.partition,
            provenance=recomputed.provenance,
            missingness=recomputed.missingness,
            funding_continuity=recomputed.funding_continuity,
            quarantined=frame.quarantined,
        )
    return recomputed


@contextmanager
def open_readonly_research_sqlite(
    path: Path | str,
    *,
    enforce_research_boundary: bool = True,
) -> Iterator[tuple[sqlite3.Connection, dict[str, str]]]:
    """Open an existing QUANT research SQLite database in immutable read-only mode."""
    resolved = _check_safe_path(path, enforce_research_boundary=enforce_research_boundary)
    if not resolved.exists() or not resolved.is_file():
        raise ResearchError(f"SQLite store not found: {resolved}")
    if enforce_research_boundary:
        _read_path(resolved)

    uri = f"{resolved.as_uri()}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("PRAGMA query_only=ON")
        app_id = int(conn.execute("PRAGMA application_id").fetchone()[0])
        if enforce_research_boundary and app_id == SEALED_APP_ID:
            raise ResearchError("SEALED_FINAL_HOLDOUT is excluded from ordinary research")
        if app_id != APP_ID:
            raise ResearchError(f"Unsupported SQLite application_id: {hex(app_id)}")

        has_meta = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='store_metadata'"
        ).fetchone()
        metadata = (
            {
                str(r["key"]): str(r["value"])
                for r in conn.execute("SELECT key, value FROM store_metadata").fetchall()
            }
            if has_meta
            else {}
        )
        role = metadata.get("role")
        if enforce_research_boundary and role == SEALED_FINAL_HOLDOUT:
            raise ResearchError("SEALED_FINAL_HOLDOUT is excluded from ordinary research")
        if role is not None and role != DEV_ONLY:
            raise ResearchError(f"Unexpected SQLite store role: {role!r}")
        yield conn, metadata
    finally:
        conn.close()


class SQLiteMarketReader:
    """Lightweight read-only reader over existing QUANT ``dev_research.sqlite`` stores."""

    def __init__(
        self,
        path: Path | str,
        *,
        venue: str = "binance",
        market_type: str = "perp",
        enforce_research_boundary: bool = True,
    ) -> None:
        self.path = _check_safe_path(path, enforce_research_boundary=enforce_research_boundary)
        self.venue = venue.strip().lower()
        self.market_type = normalize_market_type(market_type)
        self.enforce_research_boundary = enforce_research_boundary

    def metadata(self) -> dict[str, str]:
        with open_readonly_research_sqlite(
            self.path, enforce_research_boundary=self.enforce_research_boundary
        ) as (_, meta):
            return dict(meta)

    def list_partitions(self) -> tuple[PartitionKey, ...]:
        parts: list[PartitionKey] = []
        with open_readonly_research_sqlite(
            self.path, enforce_research_boundary=self.enforce_research_boundary
        ) as (conn, _):
            tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "klines" in tables:
                for row in conn.execute(
                    "SELECT DISTINCT symbol, frame FROM klines ORDER BY symbol, frame"
                ):
                    parts.append(
                        PartitionKey(
                            self.venue,
                            self.market_type,
                            str(row["symbol"]),
                            "klines",
                            str(row["frame"]),
                        )
                    )
            if "funding" in tables and self.market_type == "perp":
                for row in conn.execute("SELECT DISTINCT symbol FROM funding ORDER BY symbol"):
                    parts.append(
                        PartitionKey(
                            self.venue, self.market_type, str(row["symbol"]), "funding", "settlement"
                        )
                    )
            if "oi" in tables and self.market_type == "perp":
                for row in conn.execute("SELECT DISTINCT symbol FROM oi ORDER BY symbol"):
                    parts.append(
                        PartitionKey(
                            self.venue, self.market_type, str(row["symbol"]), "oi_metrics", "5m"
                        )
                    )
        return tuple(parts)

    def read(
        self,
        partition: PartitionKey,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        allow_empty: bool = False,
        on_conflict: ConflictPolicy = "raise",
    ) -> NormalizedFrame:
        if partition.venue != self.venue or partition.market_type != self.market_type:
            raise MissingPartitionError(
                f"SQLite store ({self.venue}/{self.market_type}) does not serve {partition.canonical_id}"
            )
        if partition.dataset not in {"klines", "funding", "oi_metrics"}:
            raise MissingPartitionError(
                f"SQLite store does not contain dataset {partition.dataset!r} ({partition.canonical_id})"
            )

        lo, hi = _resolve_time_bounds(
            start_ms, end_ms, enforce_research_boundary=self.enforce_research_boundary
        )

        with open_readonly_research_sqlite(
            self.path, enforce_research_boundary=self.enforce_research_boundary
        ) as (conn, meta):
            table = "oi" if partition.dataset == "oi_metrics" else partition.dataset
            clauses = ["symbol = ?"]
            params: list[Any] = [partition.symbol]
            if table == "klines":
                clauses.append("frame = ?")
                params.append(partition.frame)
            if lo is not None:
                clauses.append("available_ms >= ?")
                params.append(lo)
            if hi is not None:
                clauses.append("available_ms < ?")
                params.append(hi)

            order_col = {
                "klines": "open_ms",
                "funding": "funding_time_ms",
                "oi": "create_time_ms",
            }[table]
            sql = f"SELECT * FROM {table} WHERE {' AND '.join(clauses)} ORDER BY {order_col} ASC"
            rows = conn.execute(sql, tuple(params)).fetchall()

        if not rows and not allow_empty:
            raise MissingPartitionError(
                f"No rows found in SQLite store for {partition.canonical_id} in [{lo}, {hi})"
            )

        raw = pd.DataFrame([dict(r) for r in rows]) if rows else pd.DataFrame()
        tags = {
            k: v
            for k, v in meta.items()
            if k in {"role", "split_id", "full_archive_manifest_sha256"}
        }
        basis_default = {
            "klines": ARCHIVE_FINAL_BAR,
            "funding": ARCHIVE_SETTLEMENT_EVENT,
            "oi_metrics": MODELED_CONSERVATIVE_LAG,
        }[partition.dataset]

        return normalize_dataframe(
            raw,
            partition,
            source_backend="sqlite",
            source_paths=(str(self.path),),
            time_unit="ms",
            availability_basis=basis_default if raw.empty else None,
            inventory_tags=tags,
            on_conflict=on_conflict,
        )


def _parse_hive_segments(path: Path) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for part in path.parts:
        if "=" in part:
            key, val = part.split("=", 1)
            parsed[key.strip().lower()] = val.strip()
    return parsed


def _single_period_bounds_ms(token: str) -> tuple[int, int] | None:
    match = _PERIOD_YM_RE.fullmatch(token.strip())
    if not match:
        return None
    year, month = int(match[1]), int(match[2])
    if match[3] is not None:
        day = int(match[3])
        start_dt = datetime(year, month, day, tzinfo=UTC)
        end_dt = start_dt + timedelta(days=1)
    else:
        start_dt = datetime(year, month, 1, tzinfo=UTC)
        end_dt = (
            datetime(year + 1, 1, 1, tzinfo=UTC)
            if month == 12
            else datetime(year, month + 1, 1, tzinfo=UTC)
        )
    return int(start_dt.timestamp() * 1000), int(end_dt.timestamp() * 1000)


def _period_bounds_ms(period_text: str) -> tuple[int, int] | None:
    """Return [start_ms, end_ms) for Hive period tags like '2024-06', '2026-04-01', or '2021-01..2026-01'."""
    if ".." in period_text:
        left, right = period_text.split("..", 1)
        left_b = _single_period_bounds_ms(left)
        right_b = _single_period_bounds_ms(right)
        if left_b is None or right_b is None:
            return None
        return left_b[0], right_b[1]
    return _single_period_bounds_ms(period_text)


def _period_exceeds_holdout(period_text: str) -> bool:
    """Return True if a Hive period tag starts at or after the locked holdout cutoff."""
    bounds = _period_bounds_ms(period_text)
    if bounds is None:
        return False
    return bounds[0] >= research_holdout_start_ms()


def _infer_partition_from_parquet(
    parquet_path: Path,
    *,
    default_venue: str = "binance",
    default_quote: str = "USDT",
) -> PartitionKey | None:
    hive = _parse_hive_segments(parquet_path)
    venue = hive.get("venue") or hive.get("exchange") or default_venue
    raw_dataset = hive.get("dataset") or hive.get("table")
    raw_market = hive.get("market_type") or hive.get("product")
    raw_symbol = hive.get("symbol")
    if not raw_symbol and "asset" in hive:
        asset = hive["asset"].upper()
        raw_symbol = asset if asset.endswith(default_quote) else f"{asset}{default_quote}"
    raw_frame = hive.get("frame") or hive.get("interval")

    if not all((raw_dataset, raw_market, raw_symbol)):
        return None

    dataset = normalize_dataset_kind(raw_dataset)
    market_type = normalize_market_type(raw_market)
    symbol = normalize_symbol(raw_symbol)

    if not raw_frame:
        if dataset == "funding":
            raw_frame = "settlement"
        elif dataset == "oi_metrics":
            raw_frame = "5m"
        else:
            pf = pq.ParquetFile(parquet_path)
            if "interval" in pf.schema_arrow.names and pf.metadata.num_rows > 0:
                first_tbl = pf.read_row_group(0, columns=["interval"]).slice(0, 1)
                val = first_tbl.column(0)[0].as_py()
                raw_frame = str(val) if val else None
            elif "frame" in pf.schema_arrow.names and pf.metadata.num_rows > 0:
                first_tbl = pf.read_row_group(0, columns=["frame"]).slice(0, 1)
                val = first_tbl.column(0)[0].as_py()
                raw_frame = str(val) if val else None
    if not raw_frame:
        return None
    frame = normalize_frame(raw_frame, dataset=dataset)
    return PartitionKey(venue, market_type, symbol, dataset, frame)


def _extract_parquet_tags(df: pd.DataFrame) -> dict[str, str]:
    tags: dict[str, str] = {}
    for col in ("schema_version", "qc_flags", "source_id", "raw_sha256", "native_volume_unit"):
        if col in df.columns:
            uniq = [str(x) for x in df[col].dropna().unique()[:3]]
            if uniq:
                tags[col] = ",".join(uniq)
    return tags


def _resolve_parquet_files(
    locator: Path | str | Sequence[Path | str],
    *,
    enforce_research_boundary: bool = True,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> tuple[Path, ...]:
    if isinstance(locator, (str, Path)):
        text = str(locator)
        if any(ch in text for ch in "*?[]"):
            matched = sorted(Path(p) for p in glob.glob(text, recursive=True))
            paths = [
                _check_safe_path(p, enforce_research_boundary=enforce_research_boundary)
                for p in matched
            ]
        else:
            p = _check_safe_path(locator, enforce_research_boundary=enforce_research_boundary)
            if p.is_dir():
                paths = sorted(
                    _check_safe_path(fp, enforce_research_boundary=enforce_research_boundary)
                    for fp in p.rglob("*.parquet")
                )
            elif p.is_file():
                paths = [p]
            else:
                paths = []
    else:
        paths = []
        for item in locator:
            paths.extend(
                _resolve_parquet_files(
                    item,
                    enforce_research_boundary=enforce_research_boundary,
                    start_ms=start_ms,
                    end_ms=end_ms,
                )
            )

    filtered: list[Path] = []
    for p in paths:
        period = _parse_hive_segments(p).get("period")
        if period:
            if enforce_research_boundary and _period_exceeds_holdout(period):
                continue
            bounds = _period_bounds_ms(period)
            if bounds is not None:
                p_start, p_end = bounds
                if start_ms is not None and p_end <= start_ms:
                    continue
                if end_ms is not None and p_start >= end_ms:
                    continue
        filtered.append(p)
    return tuple(dict.fromkeys(filtered))


class ParquetMarketReader:
    """Lightweight PyArrow-backed Parquet reader supporting flat files, globs, and Hive trees."""

    def __init__(
        self,
        root: Path | str | None = None,
        *,
        enforce_research_boundary: bool = True,
    ) -> None:
        self.root = (
            _check_safe_path(root, enforce_research_boundary=enforce_research_boundary)
            if root is not None
            else None
        )
        self.enforce_research_boundary = enforce_research_boundary
        self._discovered: dict[PartitionKey, tuple[Path, ...]] | None = None

    def discover(self) -> dict[PartitionKey, tuple[Path, ...]]:
        if self.root is None:
            return {}
        if self._discovered is not None:
            return dict(self._discovered)
        grouped: dict[PartitionKey, list[Path]] = {}
        for path in _resolve_parquet_files(
            self.root, enforce_research_boundary=self.enforce_research_boundary
        ):
            part = _infer_partition_from_parquet(path)
            if part is not None:
                grouped.setdefault(part, []).append(path)
        self._discovered = {
            k: tuple(sorted(v))
            for k, v in sorted(grouped.items(), key=lambda kv: kv[0].canonical_id)
        }
        return dict(self._discovered)

    def list_partitions(self) -> tuple[PartitionKey, ...]:
        return tuple(self.discover().keys())

    def read_files(
        self,
        locator: Path | str | Sequence[Path | str],
        partition: PartitionKey,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        time_unit: TimeUnit = "auto",
        column_aliases: Mapping[str, str] | None = None,
        availability_basis: str | None = None,
        conservative_lag_ms: int | None = None,
        source_backend: str = "parquet",
        allow_empty: bool = False,
        on_conflict: ConflictPolicy = "raise",
    ) -> NormalizedFrame:
        lo, hi = _resolve_time_bounds(
            start_ms, end_ms, enforce_research_boundary=self.enforce_research_boundary
        )
        files = _resolve_parquet_files(
            locator,
            enforce_research_boundary=self.enforce_research_boundary,
            start_ms=lo,
            end_ms=hi,
        )
        if not files:
            if allow_empty:
                return normalize_dataframe(
                    pd.DataFrame(),
                    partition,
                    source_backend=source_backend,
                    source_paths=(),
                    time_unit=time_unit,
                    on_conflict=on_conflict,
                )
            raise MissingPartitionError(
                f"No Parquet files found for {partition.canonical_id} at {locator!r}"
            )

        tables = [pq.read_table(fp) for fp in files]
        combined = (
            pa.concat_tables(tables, promote_options="default") if len(tables) > 1 else tables[0]
        )
        raw = combined.to_pandas()

        for sym_col in ("symbol", "native_symbol"):
            if sym_col in raw.columns and not raw.empty:
                norm_syms = raw[sym_col].astype(str).map(normalize_symbol)
                raw = raw.loc[norm_syms == partition.symbol]
                break
        if partition.frame in FRAME_MS:
            for frame_col in ("frame", "interval"):
                if frame_col in raw.columns and not raw.empty:
                    raw = raw.loc[raw[frame_col].astype(str).str.lower() == partition.frame]
                    break

        tags = _extract_parquet_tags(raw)
        kwargs: dict[str, Any] = {
            "source_backend": source_backend,
            "source_paths": tuple(str(fp) for fp in files),
            "time_unit": time_unit,
            "column_aliases": column_aliases,
            "inventory_tags": tags,
            "on_conflict": on_conflict,
        }
        if availability_basis is not None:
            kwargs["availability_basis"] = availability_basis
        if conservative_lag_ms is not None and partition.dataset == "oi_metrics":
            kwargs["conservative_lag_ms"] = conservative_lag_ms

        normalized = normalize_dataframe(raw, partition, **kwargs)
        clipped = _slice_normalized_window(normalized, lo, hi, on_conflict=on_conflict)
        if clipped.empty and not allow_empty:
            raise MissingPartitionError(
                f"No Parquet rows remained for {partition.canonical_id} in [{lo}, {hi})"
            )
        return clipped

    def read(
        self,
        partition: PartitionKey,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        allow_empty: bool = False,
        on_conflict: ConflictPolicy = "raise",
        **kwargs: Any,
    ) -> NormalizedFrame:
        mapping = self.discover()
        files = mapping.get(partition)
        if not files:
            raise MissingPartitionError(
                f"Parquet root {self.root} has no partition {partition.canonical_id}"
            )
        return self.read_files(
            files,
            partition,
            start_ms=start_ms,
            end_ms=end_ms,
            allow_empty=allow_empty,
            on_conflict=on_conflict,
            **kwargs,
        )


def _duckdb_available() -> bool:
    try:
        importlib.import_module("duckdb")
        return True
    except ImportError:
        return False


def _cursor_to_dataframe(cursor: Any) -> pd.DataFrame:
    if hasattr(cursor, "fetchdf"):
        return cursor.fetchdf()
    if hasattr(cursor, "df"):
        return cursor.df()
    if hasattr(cursor, "fetch_arrow_table"):
        return cursor.fetch_arrow_table().to_pandas()
    rows = cursor.fetchall()
    cols = [desc[0] for desc in (cursor.description or ())]
    return pd.DataFrame(rows, columns=cols)


class DuckDBMarketReader:
    """Lightweight DuckDB reader over Parquet files or DuckDB tables with optional PyArrow fallback."""

    def __init__(
        self,
        connection: Any | None = None,
        *,
        database: str = ":memory:",
        fallback_to_pyarrow: bool = True,
        enforce_research_boundary: bool = True,
    ) -> None:
        self._external_conn = connection
        self.database = database
        self.fallback_to_pyarrow = fallback_to_pyarrow
        self.enforce_research_boundary = enforce_research_boundary

    @property
    def has_duckdb(self) -> bool:
        return self._external_conn is not None or _duckdb_available()

    @contextmanager
    def _connection(self) -> Iterator[Any]:
        if self._external_conn is not None:
            yield self._external_conn
            return
        try:
            duckdb_mod = importlib.import_module("duckdb")
        except ImportError as exc:
            raise ResearchError(
                "duckdb is not installed in this environment; install duckdb or enable fallback_to_pyarrow=True"
            ) from exc
        conn = duckdb_mod.connect(database=self.database, read_only=(self.database != ":memory:"))
        try:
            yield conn
        finally:
            conn.close()

    def read_parquet(
        self,
        locator: Path | str | Sequence[Path | str],
        partition: PartitionKey,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        time_unit: TimeUnit = "auto",
        column_aliases: Mapping[str, str] | None = None,
        availability_basis: str | None = None,
        conservative_lag_ms: int | None = None,
        allow_empty: bool = False,
        on_conflict: ConflictPolicy = "raise",
    ) -> NormalizedFrame:
        lo, hi = _resolve_time_bounds(
            start_ms, end_ms, enforce_research_boundary=self.enforce_research_boundary
        )
        files = _resolve_parquet_files(
            locator,
            enforce_research_boundary=self.enforce_research_boundary,
            start_ms=lo,
            end_ms=hi,
        )
        if not files:
            if allow_empty:
                return normalize_dataframe(
                    pd.DataFrame(),
                    partition,
                    source_backend="duckdb" if self.has_duckdb else "duckdb_pyarrow_fallback",
                    source_paths=(),
                    time_unit=time_unit,
                    on_conflict=on_conflict,
                )
            raise MissingPartitionError(
                f"No Parquet files found for {partition.canonical_id} at {locator!r}"
            )

        if not self.has_duckdb:
            if not self.fallback_to_pyarrow:
                raise ResearchError("duckdb is unavailable and fallback_to_pyarrow=False")
            return ParquetMarketReader(
                enforce_research_boundary=self.enforce_research_boundary
            ).read_files(
                files,
                partition,
                start_ms=lo,
                end_ms=hi,
                time_unit=time_unit,
                column_aliases=column_aliases,
                availability_basis=availability_basis,
                conservative_lag_ms=conservative_lag_ms,
                source_backend="duckdb_pyarrow_fallback",
                allow_empty=allow_empty,
                on_conflict=on_conflict,
            )

        with self._connection() as conn:
            cursor = conn.execute(
                "SELECT * FROM read_parquet(?, union_by_name=true)",
                [[str(fp) for fp in files]],
            )
            raw = _cursor_to_dataframe(cursor)

        tags = _extract_parquet_tags(raw)
        kwargs: dict[str, Any] = {
            "source_backend": "duckdb",
            "source_paths": tuple(str(fp) for fp in files),
            "time_unit": time_unit,
            "column_aliases": column_aliases,
            "inventory_tags": tags,
            "on_conflict": on_conflict,
        }
        if availability_basis is not None:
            kwargs["availability_basis"] = availability_basis
        if conservative_lag_ms is not None and partition.dataset == "oi_metrics":
            kwargs["conservative_lag_ms"] = conservative_lag_ms

        normalized = normalize_dataframe(raw, partition, **kwargs)
        clipped = _slice_normalized_window(normalized, lo, hi, on_conflict=on_conflict)
        if clipped.empty and not allow_empty:
            raise MissingPartitionError(
                f"No DuckDB rows remained for {partition.canonical_id} in [{lo}, {hi})"
            )
        return clipped

    def read_table(
        self,
        table_name: str,
        partition: PartitionKey,
        *,
        symbol_col: str | None = "symbol",
        frame_col: str | None = None,
        start_ms: int | None = None,
        end_ms: int | None = None,
        time_unit: TimeUnit = "auto",
        column_aliases: Mapping[str, str] | None = None,
        availability_basis: str | None = None,
        conservative_lag_ms: int | None = None,
        allow_empty: bool = False,
        on_conflict: ConflictPolicy = "raise",
    ) -> NormalizedFrame:
        if not _SAFE_IDENT_RE.fullmatch(table_name):
            raise ResearchError(f"Invalid DuckDB table identifier: {table_name!r}")
        for col in (symbol_col, frame_col):
            if col is not None and not _SAFE_IDENT_RE.fullmatch(col):
                raise ResearchError(f"Invalid DuckDB column identifier: {col!r}")

        lo, hi = _resolve_time_bounds(
            start_ms, end_ms, enforce_research_boundary=self.enforce_research_boundary
        )

        clauses: list[str] = []
        params: list[Any] = []
        if symbol_col is not None:
            clauses.append(f"{symbol_col} = ?")
            params.append(partition.symbol)
        if frame_col is not None:
            clauses.append(f"{frame_col} = ?")
            params.append(partition.frame)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM {table_name}{where}"

        with self._connection() as conn:
            cursor = conn.execute(sql, params)
            raw = _cursor_to_dataframe(cursor)

        kwargs: dict[str, Any] = {
            "source_backend": "duckdb",
            "source_paths": (f"duckdb://{self.database}/{table_name}",),
            "time_unit": time_unit,
            "column_aliases": column_aliases,
            "inventory_tags": _extract_parquet_tags(raw),
            "on_conflict": on_conflict,
        }
        if availability_basis is not None:
            kwargs["availability_basis"] = availability_basis
        if conservative_lag_ms is not None and partition.dataset == "oi_metrics":
            kwargs["conservative_lag_ms"] = conservative_lag_ms

        normalized = normalize_dataframe(raw, partition, **kwargs)
        clipped = _slice_normalized_window(normalized, lo, hi, on_conflict=on_conflict)
        if clipped.empty and not allow_empty:
            raise MissingPartitionError(
                f"No DuckDB rows remained for {partition.canonical_id} in [{lo}, {hi})"
            )
        return clipped


@dataclass(frozen=True, slots=True)
class InventoryEntry:
    """Single DATA-01-compatible inventory descriptor binding a PartitionKey to a backend locator."""

    partition: PartitionKey
    backend: str
    locator: str | tuple[str, ...]
    column_aliases: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    time_unit: TimeUnit = "auto"
    availability_basis: str | None = None
    conservative_lag_ms: int | None = None
    metadata: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        backend = self.backend.strip().lower()
        if backend not in {"sqlite", "parquet", "duckdb_parquet", "duckdb_table"}:
            raise ResearchError(f"Unsupported inventory backend: {self.backend!r}")
        object.__setattr__(self, "backend", backend)
        if isinstance(self.locator, (list, tuple)):
            object.__setattr__(self, "locator", tuple(str(x) for x in self.locator))
        else:
            object.__setattr__(self, "locator", str(self.locator))
        object.__setattr__(
            self,
            "column_aliases",
            MappingProxyType({str(k): str(v) for k, v in self.column_aliases.items()}),
        )
        object.__setattr__(
            self,
            "metadata",
            MappingProxyType({str(k): str(v) for k, v in self.metadata.items()}),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "partition": self.partition.as_dict(),
            "backend": self.backend,
            "locator": list(self.locator) if isinstance(self.locator, tuple) else self.locator,
            "column_aliases": dict(self.column_aliases),
            "time_unit": self.time_unit,
            "availability_basis": self.availability_basis,
            "conservative_lag_ms": self.conservative_lag_ms,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> InventoryEntry:
        part_raw = payload["partition"]
        partition = PartitionKey(
            venue=part_raw["venue"],
            market_type=part_raw["market_type"],
            symbol=part_raw["symbol"],
            dataset=part_raw["dataset"],
            frame=part_raw["frame"],
        )
        return cls(
            partition=partition,
            backend=str(payload["backend"]),
            locator=payload["locator"],
            column_aliases=payload.get("column_aliases") or {},
            time_unit=payload.get("time_unit", "auto"),
            availability_basis=payload.get("availability_basis"),
            conservative_lag_ms=payload.get("conservative_lag_ms"),
            metadata=payload.get("metadata") or {},
        )


@dataclass(frozen=True, slots=True)
class InventoryLineageRecord:
    """Lineage and status classification for one row in a DATA-01 coverage manifest."""

    row_index: int
    layer: str
    status: LineageStatus
    reason: str
    venue: str
    market: str
    symbol: str
    family: str
    granularity: str
    path: str
    reuse_status: str
    start_utc: str | None = None
    end_utc: str | None = None
    row_count: int | None = None
    duplicates: int | None = None
    partitions: tuple[PartitionKey, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "row_index": self.row_index,
            "layer": self.layer,
            "status": self.status,
            "reason": self.reason,
            "venue": self.venue,
            "market": self.market,
            "symbol": self.symbol,
            "family": self.family,
            "granularity": self.granularity,
            "path": self.path,
            "reuse_status": self.reuse_status,
            "start_utc": self.start_utc,
            "end_utc": self.end_utc,
            "row_count": self.row_count,
            "duplicates": self.duplicates,
            "partitions": [p.canonical_id for p in self.partitions],
        }


def _strip_path_note(raw_path: str) -> str:
    return _PAREN_NOTE_RE.sub("", raw_path.strip()).strip()


def _has_hive_period_dirs(directory: Path) -> bool:
    try:
        for child in directory.iterdir():
            if child.is_dir() and child.name.startswith("period="):
                return True
    except OSError:
        return False
    return False


def _parse_data01_frames(granularity: str, dataset: str) -> tuple[str, ...]:
    if dataset == "funding":
        return ("settlement",)
    tokens = [tok.strip().lower() for tok in re.split(r"[+,/]", granularity) if tok.strip()]
    frames: list[str] = []
    for tok in tokens:
        if tok in FRAME_MS or tok in {"settlement", "event"}:
            norm = normalize_frame(tok, dataset=dataset)  # type: ignore[arg-type]
            if norm not in frames:
                frames.append(norm)
    return tuple(frames)


def _data01_family_to_dataset(family: str) -> str | None:
    low = family.strip().lower()
    if low.startswith("metrics"):
        return "oi_metrics"
    try:
        return normalize_dataset_kind(low)
    except ResearchError:
        return None


def _is_multi_token(text: str) -> bool:
    return any(ch in text for ch in ("+", "/", ",", "("))


def _row_end_exceeds_holdout(end_utc: str | None) -> bool:
    if not end_utc or end_utc.upper() in {"NONE", "N/A"}:
        return False
    try:
        return to_utc_ms(end_utc) > research_holdout_start_ms()
    except ResearchError:
        return False


def _make_lineage_record(
    idx: int,
    row: Mapping[str, Any],
    status: LineageStatus,
    reason: str,
    partitions: tuple[PartitionKey, ...] = (),
) -> InventoryLineageRecord:
    return InventoryLineageRecord(
        row_index=idx,
        layer=str(row.get("layer", "")).strip(),
        status=status,
        reason=reason,
        venue=str(row.get("venue", "")).strip(),
        market=str(row.get("market", "")).strip(),
        symbol=str(row.get("symbol", "")).strip(),
        family=str(row.get("family", "")).strip(),
        granularity=str(row.get("granularity", "")).strip(),
        path=str(row.get("path", "")).strip(),
        reuse_status=str(row.get("reuse_status", "")).strip(),
        start_utc=None if row.get("start_utc") is None else str(row.get("start_utc")),
        end_utc=None if row.get("end_utc") is None else str(row.get("end_utc")),
        row_count=row.get("row_count") if isinstance(row.get("row_count"), int) else None,
        duplicates=row.get("duplicates") if isinstance(row.get("duplicates"), int) else None,
        partitions=partitions,
    )


def _adapt_data01_coverage_rows(
    payload: Mapping[str, Any],
    *,
    enforce_research_boundary: bool = True,
) -> tuple[list[InventoryEntry], list[InventoryLineageRecord], dict[str, str]]:
    """Adapt DATA-01 ``local_and_official_coverage.json`` rows into explicit entries & lineage."""
    rows = payload.get("coverage_rows")
    if not isinstance(rows, list):
        raise ResearchError("DATA-01 coverage manifest 'coverage_rows' must be a list")

    entries: list[InventoryEntry] = []
    lineage: list[InventoryLineageRecord] = []

    for idx, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise ResearchError(f"DATA-01 coverage_rows[{idx}] must be a JSON object")
        layer = str(row.get("layer", "")).strip()
        symbol = str(row.get("symbol", "")).strip()
        venue = str(row.get("venue", "")).strip()
        market = str(row.get("market", "")).strip()
        family = str(row.get("family", "")).strip()
        granularity = str(row.get("granularity", "")).strip()
        raw_path = str(row.get("path", "")).strip()
        reuse_status = str(row.get("reuse_status", "")).strip()
        end_utc = None if row.get("end_utc") is None else str(row.get("end_utc"))
        duplicates = row.get("duplicates") if isinstance(row.get("duplicates"), int) else None

        clean_path_str = _strip_path_note(raw_path)

        # 1. Planned / missing targets (no local files).
        if (
            layer.upper().startswith("MISSING_")
            or clean_path_str.upper() in {"", "NONE_LOCAL", "NONE"}
            or reuse_status.upper().startswith("BACKFILL_")
        ):
            lineage.append(
                _make_lineage_record(idx, row, "planned_missing", "not_present_locally_backfill_target")
            )
            continue

        # 2. Raw archive ZIP pools (not normalized readable partitions).
        if "RAW_ZIP" in layer.upper() or clean_path_str.lower().endswith(".zip"):
            lineage.append(
                _make_lineage_record(
                    idx, row, "archive_raw", "raw_zip_archive_pool_not_normalized_partition"
                )
            )
            continue

        # 3. Irregular forward capture / non-canonical snapshot tables.
        if (
            layer.upper().endswith("_FORWARD")
            or "forward" in granularity.lower()
            or family.lower() == "derivative_snapshots"
        ):
            lineage.append(
                _make_lineage_record(
                    idx, row, "unsupported_source", "irregular_forward_capture_non_canonical_schema"
                )
            )
            continue

        # 4. External or local QUANT SQLite research store.
        if clean_path_str.lower().endswith((".sqlite", ".sqlite3")):
            sqlite_path = Path(clean_path_str)
            if not (sqlite_path.is_file() and os.access(sqlite_path, os.R_OK)):
                lineage.append(
                    _make_lineage_record(
                        idx, row, "external_unavailable", "sqlite_store_not_accessible_in_current_runtime"
                    )
                )
                continue
            try:
                sql_venue = venue.split()[0].lower() if venue else "binance"
                sql_market = (
                    "perp"
                    if not market or _is_multi_token(market)
                    else normalize_market_type(market)
                )
                sql_reader = SQLiteMarketReader(
                    sqlite_path,
                    venue=sql_venue,
                    market_type=sql_market,
                    enforce_research_boundary=enforce_research_boundary,
                )
                discovered_parts = sql_reader.list_partitions()
            except (ResearchError, OSError) as exc:
                lineage.append(
                    _make_lineage_record(idx, row, "external_unavailable", f"sqlite_unreadable:{exc}")
                )
                continue
            for part in discovered_parts:
                entries.append(
                    InventoryEntry(
                        partition=part,
                        backend="sqlite",
                        locator=str(sql_reader.path),
                        metadata={"layer": layer, "reuse_status": reuse_status},
                    )
                )
            lineage.append(
                _make_lineage_record(
                    idx, row, "readable", "sqlite_dev_store_discovered", discovered_parts
                )
            )
            continue

        # 5. Aggregated multi-symbol / multi-market / multi-family summary descriptions.
        if (
            _is_multi_token(symbol)
            or _is_multi_token(market)
            or _is_multi_token(venue)
            or (
                _is_multi_token(family)
                and not family.strip().lower().startswith("metrics (")
            )
        ):
            lineage.append(
                _make_lineage_record(
                    idx, row, "aggregate", "aggregated_multi_entity_summary_not_single_partition"
                )
            )
            continue

        # 6. Single-entity normalized Parquet partition directory/file.
        dataset = _data01_family_to_dataset(family)
        if dataset is None:
            lineage.append(
                _make_lineage_record(idx, row, "unsupported_source", f"unrecognized_family:{family}")
            )
            continue
        frames = _parse_data01_frames(granularity, dataset)
        if not frames:
            lineage.append(
                _make_lineage_record(
                    idx, row, "unsupported_source", f"unrecognized_granularity:{granularity}"
                )
            )
            continue

        # Conflicts / duplicate-reconciliation gates (e.g., BTC normalized_metrics 40,152 dupes).
        if (duplicates is not None and duplicates > 0) or "REUSE_AFTER_DEDUP" in reuse_status.upper():
            lineage.append(
                _make_lineage_record(
                    idx,
                    row,
                    "needs_reconciliation",
                    f"duplicate_rows_require_reconciliation(duplicates={duplicates})",
                )
            )
            continue

        target_path = Path(clean_path_str)
        if not target_path.exists():
            lineage.append(
                _make_lineage_record(idx, row, "external_unavailable", "parquet_path_not_found_locally")
            )
            continue

        # Guard unpartitioned directories spanning post-holdout dates when boundary is enforced.
        if (
            enforce_research_boundary
            and target_path.is_dir()
            and not _has_hive_period_dirs(target_path)
            and _row_end_exceeds_holdout(end_utc)
        ):
            lineage.append(
                _make_lineage_record(
                    idx,
                    row,
                    "needs_reconciliation",
                    "unpartitioned_parquet_spans_holdout_boundary_requires_period_pruning",
                )
            )
            continue

        try:
            market_norm = normalize_market_type(market)
            symbol_norm = normalize_symbol(symbol)
            built_parts = tuple(
                PartitionKey(venue, market_norm, symbol_norm, dataset, frame)  # type: ignore[arg-type]
                for frame in frames
            )
        except ResearchError as exc:
            lineage.append(
                _make_lineage_record(
                    idx, row, "unsupported_source", f"invalid_partition_metadata:{exc}"
                )
            )
            continue

        pre_files = _resolve_parquet_files(
            target_path, enforce_research_boundary=enforce_research_boundary
        )
        if not pre_files:
            lineage.append(
                _make_lineage_record(
                    idx, row, "external_unavailable", "no_pre_holdout_parquet_files_available"
                )
            )
            continue

        for part in built_parts:
            entries.append(
                InventoryEntry(
                    partition=part,
                    backend="parquet",
                    locator=str(target_path),
                    metadata={
                        "layer": layer,
                        "reuse_status": reuse_status,
                        "data01_row_index": str(idx),
                    },
                )
            )
        lineage.append(
            _make_lineage_record(
                idx, row, "readable", "normalized_parquet_partition_ready", built_parts
            )
        )

    meta: dict[str, str] = {"manifest_format": "DATA01_LOCAL_AND_OFFICIAL_COVERAGE"}
    for key in ("task_id", "as_of_utc"):
        if key in payload and payload[key] is not None:
            meta[key] = str(payload[key])
    return entries, lineage, meta


class DataCatalog:
    """Adaptable multi-backend catalog supporting SQLite, Parquet, DuckDB, and DATA-01 manifests."""

    def __init__(
        self,
        entries: Iterable[InventoryEntry] = (),
        *,
        enforce_research_boundary: bool = True,
        duckdb_connection: Any | None = None,
        lineage: Iterable[InventoryLineageRecord] = (),
        manifest_metadata: Mapping[str, str] | None = None,
    ) -> None:
        self.enforce_research_boundary = enforce_research_boundary
        self._duckdb_connection = duckdb_connection
        self._entries: dict[PartitionKey, InventoryEntry] = {}
        self._lineage: tuple[InventoryLineageRecord, ...] = tuple(lineage)
        self._manifest_metadata: Mapping[str, str] = MappingProxyType(
            {str(k): str(v) for k, v in (manifest_metadata or {}).items()}
        )
        for entry in entries:
            self.register(entry)

    @property
    def lineage(self) -> tuple[InventoryLineageRecord, ...]:
        return self._lineage

    @property
    def manifest_metadata(self) -> Mapping[str, str]:
        return self._manifest_metadata

    def lineage_by_status(self) -> dict[str, tuple[InventoryLineageRecord, ...]]:
        grouped: dict[str, list[InventoryLineageRecord]] = {}
        for rec in self._lineage:
            grouped.setdefault(rec.status, []).append(rec)
        return {k: tuple(v) for k, v in sorted(grouped.items())}

    def register(self, entry: InventoryEntry, *, replace: bool = True) -> None:
        if not replace and entry.partition in self._entries:
            raise ResearchError(f"Partition already registered: {entry.partition.canonical_id}")
        self._entries[entry.partition] = entry

    def register_sqlite(
        self,
        path: Path | str,
        *,
        venue: str = "binance",
        market_type: str = "perp",
        replace: bool = True,
    ) -> tuple[PartitionKey, ...]:
        reader = SQLiteMarketReader(
            path,
            venue=venue,
            market_type=market_type,
            enforce_research_boundary=self.enforce_research_boundary,
        )
        parts = reader.list_partitions()
        for part in parts:
            self.register(
                InventoryEntry(partition=part, backend="sqlite", locator=str(reader.path)),
                replace=replace,
            )
        return parts

    def register_parquet_root(
        self,
        root: Path | str,
        *,
        backend: str = "parquet",
        replace: bool = True,
    ) -> tuple[PartitionKey, ...]:
        reader = ParquetMarketReader(
            root, enforce_research_boundary=self.enforce_research_boundary
        )
        discovered = reader.discover()
        for part, files in discovered.items():
            self.register(
                InventoryEntry(
                    partition=part,
                    backend=backend,
                    locator=tuple(str(fp) for fp in files),
                ),
                replace=replace,
            )
        return tuple(discovered.keys())

    @classmethod
    def from_manifest(
        cls,
        manifest: Path | str | Mapping[str, Any],
        *,
        enforce_research_boundary: bool = True,
        duckdb_connection: Any | None = None,
    ) -> DataCatalog:
        """Load a catalog from canonical ``QUANT_ML_DATA_INVENTORY_V1`` or DATA-01 coverage JSON.

        Rejects unsupported/unrecognized manifest schemas fail-closed rather than returning empty.
        """
        if isinstance(manifest, (Path, str)):
            payload = json.loads(Path(manifest).read_text(encoding="utf-8"))
        else:
            payload = manifest

        if not isinstance(payload, Mapping):
            raise ResearchError(
                f"Unsupported inventory manifest payload type: {type(payload).__name__}"
            )

        if "entries" in payload:
            schema = payload.get("schema_version")
            if schema is not None and schema != _INVENTORY_SCHEMA_V1:
                raise ResearchError(f"Unsupported inventory manifest schema_version: {schema!r}")
            raw_entries = payload["entries"]
            if not isinstance(raw_entries, list):
                raise ResearchError("Inventory manifest 'entries' must be a list")
            entries = [InventoryEntry.from_dict(item) for item in raw_entries]
            return cls(
                entries,
                enforce_research_boundary=enforce_research_boundary,
                duckdb_connection=duckdb_connection,
                manifest_metadata={"manifest_format": _INVENTORY_SCHEMA_V1},
            )

        if "coverage_rows" in payload:
            entries, lineage, meta = _adapt_data01_coverage_rows(
                payload, enforce_research_boundary=enforce_research_boundary
            )
            return cls(
                entries,
                enforce_research_boundary=enforce_research_boundary,
                duckdb_connection=duckdb_connection,
                lineage=lineage,
                manifest_metadata=meta,
            )

        keys_preview = ", ".join(sorted(str(k) for k in payload)[:6])
        raise ResearchError(
            "Unsupported inventory manifest schema: expected 'entries' "
            f"({_INVENTORY_SCHEMA_V1}) or DATA-01 'coverage_rows'; found keys [{keys_preview}]"
        )

    def to_manifest(self) -> dict[str, Any]:
        return {
            "schema_version": _INVENTORY_SCHEMA_V1,
            "entry_count": len(self._entries),
            "entries": [
                entry.as_dict()
                for _, entry in sorted(self._entries.items(), key=lambda kv: kv[0].canonical_id)
            ],
        }

    def has(self, partition: PartitionKey) -> bool:
        return partition in self._entries

    def list_partitions(
        self,
        *,
        venue: str | None = None,
        market_type: str | None = None,
        symbol: str | None = None,
        dataset: str | None = None,
        frame: str | None = None,
    ) -> tuple[PartitionKey, ...]:
        v_filter = venue.strip().lower() if venue else None
        m_filter = normalize_market_type(market_type) if market_type else None
        s_filter = normalize_symbol(symbol) if symbol else None
        d_filter = normalize_dataset_kind(dataset) if dataset else None
        f_filter = frame.strip().lower() if frame else None

        matched = [
            part
            for part in self._entries
            if (v_filter is None or part.venue == v_filter)
            and (m_filter is None or part.market_type == m_filter)
            and (s_filter is None or part.symbol == s_filter)
            and (d_filter is None or part.dataset == d_filter)
            and (f_filter is None or part.frame == f_filter)
        ]
        return tuple(sorted(matched, key=lambda p: p.canonical_id))

    def read(
        self,
        partition: PartitionKey,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        optional: bool = False,
        allow_empty: bool = False,
        on_conflict: ConflictPolicy = "raise",
    ) -> NormalizedFrame | None:
        entry = self._entries.get(partition)
        if entry is None:
            if optional:
                return None
            raise MissingPartitionError(
                f"Partition not present in catalog inventory: {partition.canonical_id}"
            )
        if entry.backend == "sqlite":
            reader = SQLiteMarketReader(
                str(entry.locator),
                venue=partition.venue,
                market_type=partition.market_type,
                enforce_research_boundary=self.enforce_research_boundary,
            )
            return reader.read(
                partition,
                start_ms=start_ms,
                end_ms=end_ms,
                allow_empty=allow_empty,
                on_conflict=on_conflict,
            )
        if entry.backend == "parquet":
            reader = ParquetMarketReader(enforce_research_boundary=self.enforce_research_boundary)
            return reader.read_files(
                entry.locator,
                partition,
                start_ms=start_ms,
                end_ms=end_ms,
                time_unit=entry.time_unit,
                column_aliases=entry.column_aliases,
                availability_basis=entry.availability_basis,
                conservative_lag_ms=entry.conservative_lag_ms,
                allow_empty=allow_empty,
                on_conflict=on_conflict,
            )
        if entry.backend == "duckdb_parquet":
            reader = DuckDBMarketReader(
                connection=self._duckdb_connection,
                enforce_research_boundary=self.enforce_research_boundary,
            )
            return reader.read_parquet(
                entry.locator,
                partition,
                start_ms=start_ms,
                end_ms=end_ms,
                time_unit=entry.time_unit,
                column_aliases=entry.column_aliases,
                availability_basis=entry.availability_basis,
                conservative_lag_ms=entry.conservative_lag_ms,
                allow_empty=allow_empty,
                on_conflict=on_conflict,
            )
        if entry.backend == "duckdb_table":
            reader = DuckDBMarketReader(
                connection=self._duckdb_connection,
                enforce_research_boundary=self.enforce_research_boundary,
            )
            return reader.read_table(
                str(entry.locator),
                partition,
                symbol_col=entry.metadata.get("symbol_col", "symbol"),
                frame_col=entry.metadata.get("frame_col"),
                start_ms=start_ms,
                end_ms=end_ms,
                time_unit=entry.time_unit,
                column_aliases=entry.column_aliases,
                availability_basis=entry.availability_basis,
                conservative_lag_ms=entry.conservative_lag_ms,
                allow_empty=allow_empty,
                on_conflict=on_conflict,
            )
        raise ResearchError(f"Unsupported backend: {entry.backend!r}")

    def coverage_summary(self) -> dict[str, Any]:
        by_dataset: dict[str, int] = {}
        symbols: set[str] = set()
        venues: set[str] = set()
        backends: set[str] = set()
        for part, entry in self._entries.items():
            by_dataset[part.dataset] = by_dataset.get(part.dataset, 0) + 1
            symbols.add(part.symbol)
            venues.add(part.venue)
            backends.add(entry.backend)
        summary: dict[str, Any] = {
            "total_partitions": len(self._entries),
            "venues": sorted(venues),
            "symbols": sorted(symbols),
            "backends": sorted(backends),
            "by_dataset": dict(sorted(by_dataset.items())),
        }
        if self._lineage:
            status_counts: dict[str, int] = {}
            for rec in self._lineage:
                status_counts[rec.status] = status_counts.get(rec.status, 0) + 1
            summary["lineage_total"] = len(self._lineage)
            summary["lineage_by_status"] = dict(sorted(status_counts.items()))
        return summary
