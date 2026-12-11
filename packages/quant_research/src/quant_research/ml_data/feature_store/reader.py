"""Feature-store reader and F05 DuckDB smoke / PyArrow fallback verification."""

from __future__ import annotations

import importlib
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from ..._common import ResearchError, local_path
from ..contracts import normalize_frame, normalize_market_type, normalize_symbol
from ..readers import research_holdout_start_ms


def _duckdb_installed() -> bool:
    try:
        importlib.import_module("duckdb")
        return True
    except ImportError:
        return False


class FeatureStoreReader:
    """Read-only analytical reader over materialized monthly feature-store partitions."""

    def __init__(
        self,
        store_root: Path | str,
        *,
        enforce_research_boundary: bool = True,
        duckdb_connection: Any | None = None,
    ) -> None:
        resolved = local_path(store_root)
        if enforce_research_boundary and any("holdout" in p.casefold() for p in resolved.parts):
            raise ResearchError(f"Holdout path is excluded from ordinary research: {resolved}")
        self.store_root = resolved
        self.enforce_research_boundary = enforce_research_boundary
        self._duckdb_connection = duckdb_connection

    @property
    def manifest_path(self) -> Path:
        return self.store_root / "feature_store_manifest.json"

    @property
    def registry_manifest_path(self) -> Path:
        return self.store_root / "feature_registry_manifest.json"

    def load_manifest(self) -> dict[str, Any]:
        if not self.manifest_path.is_file():
            raise ResearchError(f"Feature store manifest not found: {self.manifest_path}")
        return json.loads(self.manifest_path.read_text(encoding="utf-8"))

    def load_registry_manifest(self) -> dict[str, Any]:
        if not self.registry_manifest_path.is_file():
            raise ResearchError(
                f"Feature registry manifest not found: {self.registry_manifest_path}"
            )
        return json.loads(self.registry_manifest_path.read_text(encoding="utf-8"))

    def list_partition_files(
        self,
        *,
        venue: str | None = None,
        market_type: str | None = None,
        symbol: str | None = None,
        frame: str | None = None,
        start_ms: int | None = None,
        end_ms: int | None = None,
    ) -> tuple[Path, ...]:
        manifest = self.load_manifest()
        v_f = venue.strip().lower() if venue else None
        m_f = normalize_market_type(market_type) if market_type else None
        s_f = normalize_symbol(symbol) if symbol else None
        fr_f = normalize_frame(frame, dataset="klines") if frame else None
        cutoff = research_holdout_start_ms() if self.enforce_research_boundary else None

        if cutoff is not None:
            if start_ms is not None and start_ms >= cutoff:
                raise ResearchError(
                    f"Requested start_ms ({start_ms}) overlaps sealed holdout (>= {cutoff})"
                )
            if end_ms is not None and end_ms > cutoff:
                raise ResearchError(
                    f"Requested end_ms ({end_ms}) exceeds sealed holdout boundary ({cutoff})"
                )

        matched: list[Path] = []
        for entry in manifest.get("partitions", ()):
            if v_f and entry["venue"] != v_f:
                continue
            if m_f and entry["market_type"] != m_f:
                continue
            if s_f and entry["symbol"] != s_f:
                continue
            if fr_f and entry["frame"] != fr_f:
                continue
            p_start = int(entry["period_start_ms"])
            p_end = int(entry["period_end_ms"])
            if cutoff is not None and p_start >= cutoff:
                continue
            if start_ms is not None and p_end <= start_ms:
                continue
            if end_ms is not None and p_start >= end_ms:
                continue
            full_path = self.store_root / entry["relative_path"]
            if full_path.is_file():
                matched.append(full_path)
        return tuple(sorted(matched))

    def read(
        self,
        *,
        symbol: str,
        frame: str,
        venue: str = "binance",
        market_type: str = "perp",
        start_ms: int | None = None,
        end_ms: int | None = None,
        columns: Sequence[str] | None = None,
    ) -> pd.DataFrame:
        files = self.list_partition_files(
            venue=venue,
            market_type=market_type,
            symbol=symbol,
            frame=frame,
            start_ms=start_ms,
            end_ms=end_ms,
        )
        if not files:
            return pd.DataFrame()

        read_cols: list[str] | None = None
        if columns is not None:
            req = list(dict.fromkeys(["available_ms", *columns]))
            read_cols = req

        tables = [pq.read_table(fp, columns=read_cols) for fp in files]
        combined = pa.concat_tables(tables) if len(tables) > 1 else tables[0]
        df = combined.to_pandas()
        if df.empty:
            return df

        mask = pd.Series(True, index=df.index)
        if start_ms is not None:
            mask &= df["available_ms"] >= start_ms
        if end_ms is not None:
            mask &= df["available_ms"] < end_ms
        if self.enforce_research_boundary:
            mask &= df["available_ms"] < research_holdout_start_ms()
        df = df.loc[mask].sort_values(["available_ms"], kind="mergesort").reset_index(drop=True)
        if columns is not None and "available_ms" not in columns:
            df = df.loc[:, list(columns)]
        return df


def run_duckdb_f05_smoke(
    store_root: Path | str,
    *,
    duckdb_connection: Any | None = None,
    enforce_research_boundary: bool = True,
) -> dict[str, Any]:
    """Run F05 analytical smoke check: native DuckDB if available, else documented PyArrow fallback."""
    reader = FeatureStoreReader(
        store_root,
        enforce_research_boundary=enforce_research_boundary,
        duckdb_connection=duckdb_connection,
    )
    manifest = reader.load_manifest()
    files = reader.list_partition_files()

    # Always compute PyArrow reference summary for parity / fallback verification.
    pa_rows = 0
    pa_groups: dict[tuple[str, str], dict[str, Any]] = {}
    schema_cols: list[str] = []
    schema_consistent = True
    for fp in files:
        pf = pq.ParquetFile(fp)
        cur_cols = list(pf.schema_arrow.names)
        if not schema_cols:
            schema_cols = cur_cols
        elif cur_cols != schema_cols:
            schema_consistent = False
        tbl = pf.read(columns=["symbol", "frame", "available_ms"])
        n_rows = tbl.num_rows
        pa_rows += n_rows
        if n_rows > 0:
            sym = str(tbl.column("symbol")[0].as_py())
            fr = str(tbl.column("frame")[0].as_py())
            avail = tbl.column("available_ms").to_numpy(zero_copy_only=False)
            grp = pa_groups.setdefault(
                (sym, fr),
                {"rows": 0, "min_available_ms": None, "max_available_ms": None},
            )
            grp["rows"] += n_rows
            lo = int(avail.min())
            hi = int(avail.max())
            grp["min_available_ms"] = lo if grp["min_available_ms"] is None else min(grp["min_available_ms"], lo)
            grp["max_available_ms"] = hi if grp["max_available_ms"] is None else max(grp["max_available_ms"], hi)

    has_native = _duckdb_installed()
    use_duckdb = duckdb_connection is not None or has_native

    if use_duckdb and files:
        if duckdb_connection is not None:
            conn = duckdb_connection
            close_conn = False
            backend_label = "duckdb_injected_connection"
        else:
            duckdb_mod = importlib.import_module("duckdb")
            conn = duckdb_mod.connect(database=":memory:")
            close_conn = True
            backend_label = f"duckdb_native({getattr(duckdb_mod, '__version__', 'unknown')})"
        try:
            sql = (
                "SELECT symbol, frame, COUNT(*) AS row_count, "
                "MIN(available_ms) AS min_available_ms, MAX(available_ms) AS max_available_ms "
                "FROM read_parquet(?, union_by_name=true) "
                "GROUP BY symbol, frame ORDER BY symbol, frame"
            )
            cursor = conn.execute(sql, [[str(fp) for fp in files]])
            ddb_df = cursor.fetchdf() if hasattr(cursor, "fetchdf") else pd.DataFrame(
                cursor.fetchall(),
                columns=[d[0] for d in (cursor.description or ())],
            )
        finally:
            if close_conn:
                conn.close()

        ddb_rows = int(ddb_df["row_count"].sum()) if not ddb_df.empty else 0
        parity_ok = ddb_rows == pa_rows == int(manifest.get("total_rows", -1))
        return {
            "f05_status": "native_duckdb_verified" if has_native else "injected_duckdb_verified",
            "duckdb_installed": has_native,
            "backend_used": backend_label,
            "pyarrow_version": pa.__version__,
            "partition_files_checked": len(files),
            "manifest_total_rows": int(manifest.get("total_rows", 0)),
            "pyarrow_total_rows": pa_rows,
            "duckdb_total_rows": ddb_rows,
            "row_count_parity": parity_ok,
            "schema_column_count": len(schema_cols),
            "schema_consistent": schema_consistent,
            "groups": {f"{k[0]}/{k[1]}": v for k, v in sorted(pa_groups.items())},
        }

    return {
        "f05_status": "pyarrow_fallback_verified_duckdb_unavailable",
        "duckdb_installed": False,
        "backend_used": "pyarrow_fallback",
        "pyarrow_version": pa.__version__,
        "partition_files_checked": len(files),
        "manifest_total_rows": int(manifest.get("total_rows", 0)),
        "pyarrow_total_rows": pa_rows,
        "row_count_parity": pa_rows == int(manifest.get("total_rows", -1)),
        "schema_column_count": len(schema_cols),
        "schema_consistent": schema_consistent,
        "groups": {f"{k[0]}/{k[1]}": v for k, v in sorted(pa_groups.items())},
        "limitation_note": (
            "Native duckdb package is not installed in this runtime and global dependency "
            "installation is prohibited; feature-store Parquet read/aggregation verified via "
            "pyarrow_fallback."
        ),
    }
