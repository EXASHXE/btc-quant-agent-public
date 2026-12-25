"""Trusted DEV file manifest loading, building, and pre-open partition authorization."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pyarrow.compute as pc
import pyarrow.parquet as pq

from .scope import (
    DEFAULT_MANIFEST_PATH,
    DEV_CUTOFF_MS,
    DISCOVERY_END_MS,
    SELECTION_END_MS,
    TIMESTAMP_COL_BY_DATASET,
    ConsumedDevScope,
    HoldoutBoundaryError,
    ScopeAuthorizationError,
    Tier,
    TierAccessError,
    _assert_symbol_dev_24,
    _avail_offset_ms,
    _check_lexical,
    _classify_tier,
    _is_under_canonical_roots,
    _lexical_normpath,
    assert_safe_dev_path,
)

_MANIFEST_CACHE: dict[tuple[str, int, int], dict[str, dict[str, Any]]] = {}


def _manifest_path(manifest_path: Path | str | None) -> Path:
    if manifest_path is not None:
        return Path(_lexical_normpath(manifest_path))
    return Path(_lexical_normpath(os.environ.get("QUANT_DEV_MANIFEST", str(DEFAULT_MANIFEST_PATH))))


def get_manifest_digest(manifest_path: Path | str | None = None) -> str:
    """Return SHA-256 hex digest of the trusted DEV file manifest."""
    path = _manifest_path(manifest_path)
    if not path.is_file():
        raise HoldoutBoundaryError(f"Trusted DEV manifest missing: {path}")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_dev_manifest(manifest_path: Path | str | None = None) -> dict[str, dict[str, Any]]:
    """Load and cache the trusted DEV-only file manifest keyed by canonical absolute path."""
    path = _manifest_path(manifest_path)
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


def _validate_manifest_entry_pre_open(
    resolved_key: str,
    entry: dict[str, Any] | None,
    *,
    is_default_manifest: bool,
    enforce_dev_24: bool,
    strict_partition_avail_lt_wall: bool,
    expected_sha256: str | None = None,
) -> tuple[int, int, int]:
    """Validate trusted manifest metadata BEFORE any target filesystem I/O."""
    if entry is None:
        raise HoldoutBoundaryError(f"File not in trusted DEV manifest: {resolved_key}")
    if is_default_manifest and not _is_under_canonical_roots(resolved_key):
        raise HoldoutBoundaryError(
            f"Path escapes canonical ALLOWED_DEV_ROOTS: {resolved_key}"
        )
    if entry.get("status") != "authorized":
        raise HoldoutBoundaryError(
            f"Manifest rejected file {resolved_key}: status={entry.get('status')}"
        )

    for req_key in ("min_ts_ms", "max_ts_ms", "max_available_ms", "size_bytes", "symbol", "dataset"):
        if req_key not in entry or entry[req_key] is None:
            raise HoldoutBoundaryError(
                f"Unbounded or malformed manifest entry (missing '{req_key}'): {resolved_key}"
            )

    sym = str(entry["symbol"])
    if enforce_dev_24:
        _assert_symbol_dev_24(sym)

    min_ts = int(entry["min_ts_ms"])
    max_ts = int(entry["max_ts_ms"])
    max_av = int(entry["max_available_ms"])
    if min_ts > max_ts:
        raise HoldoutBoundaryError(
            f"Malformed manifest bounds min_ts_ms={min_ts} > max_ts_ms={max_ts}: {resolved_key}"
        )
    # Mandatory pre-open denial of ANY partition whose max source OR availability reaches >= W,
    # regardless of optional flags (zero target I/O before realpath/stat/open/footer/mmap).
    _ = strict_partition_avail_lt_wall
    if min_ts >= DEV_CUTOFF_MS or max_ts >= DEV_CUTOFF_MS or max_av >= DEV_CUTOFF_MS:
        raise HoldoutBoundaryError(
            f"Manifest wall violation {resolved_key}: min_ts_ms={min_ts} "
            f"max_ts_ms={max_ts} max_available_ms={max_av} W={DEV_CUTOFF_MS}"
        )

    # Reject wall-only or malformed min_available_ms partitions pre-open as well.
    min_av = entry.get("min_available_ms")
    if min_av is not None and int(min_av) >= DEV_CUTOFF_MS:
        raise HoldoutBoundaryError(
            f"Partition has zero observations with available_ms < W: {resolved_key}"
        )
    if (
        expected_sha256 is not None
        and entry.get("sha256") is not None
        and str(entry["sha256"]) != str(expected_sha256)
    ):
        raise HoldoutBoundaryError(
            f"Manifest digest mismatch for {resolved_key}: "
            f"manifest={entry['sha256']} expected={expected_sha256}"
        )
    return min_ts, max_ts, max_av


def _verify_authorized_file_on_disk(
    safe: Path,
    resolved_key: str,
    entry: dict[str, Any],
    *,
    is_default_manifest: bool,
    expected_sha256: str | None = None,
) -> None:
    """Post-authorization on-disk integrity check (runs ONLY after pre-open auth succeeds)."""
    real = os.path.realpath(str(safe))
    _check_lexical(real)
    if is_default_manifest and not _is_under_canonical_roots(real):
        raise HoldoutBoundaryError(f"Symlink escape outside ALLOWED_DEV_ROOTS: {safe} -> {real}")
    if not safe.is_file() or safe.stat().st_size != int(entry["size_bytes"]):
        raise HoldoutBoundaryError(f"Manifest size mismatch or missing file: {resolved_key}")
    digest_ref = expected_sha256 or entry.get("sha256")
    if digest_ref is not None:
        actual_sha = hashlib.sha256(safe.read_bytes()).hexdigest()
        if actual_sha != str(digest_ref):
            raise HoldoutBoundaryError(
                f"File SHA-256 mismatch for {resolved_key}: actual={actual_sha} expected={digest_ref}"
            )


def _authorize_dev_file(
    path: Path | str,
    *,
    tier: Tier,
    allow_selection: bool,
    allow_frozen_internal_audit: bool,
    manifest_path: Path | str | None = None,
    enforce_dev_24: bool = True,
    strict_partition_avail_lt_wall: bool = True,
    expected_sha256: str | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Single fail-closed pre-open authorization gate for all DEV parquet reads (ZERO I/O on deny)."""
    safe = assert_safe_dev_path(path)
    resolved_key = str(safe)
    mf_path = _manifest_path(manifest_path)
    is_default_mf = str(mf_path) == _lexical_normpath(DEFAULT_MANIFEST_PATH)
    manifest = load_dev_manifest(mf_path)
    entry = manifest.get(resolved_key)

    _min_ts, max_ts, max_av = _validate_manifest_entry_pre_open(
        resolved_key,
        entry,
        is_default_manifest=is_default_mf,
        enforce_dev_24=enforce_dev_24,
        strict_partition_avail_lt_wall=strict_partition_avail_lt_wall,
        expected_sha256=expected_sha256,
    )
    assert entry is not None

    if tier == "discovery" and (max_ts >= DISCOVERY_END_MS or max_av > DISCOVERY_END_MS):
        raise TierAccessError(
            f"tier='discovery' denied for {resolved_key} (max_ts={max_ts}, max_av={max_av})"
        )
    if tier == "selection" and (
        not allow_selection or max_ts >= SELECTION_END_MS or max_av > SELECTION_END_MS
    ):
        raise TierAccessError(
            f"tier='selection' denied for {resolved_key} (max_ts={max_ts}, max_av={max_av})"
        )
    if tier == "internal_audit" and not allow_frozen_internal_audit:
        raise TierAccessError(f"tier='internal_audit' denied for {resolved_key}")

    _verify_authorized_file_on_disk(
        safe,
        resolved_key,
        entry,
        is_default_manifest=is_default_mf,
        expected_sha256=expected_sha256,
    )
    return safe, entry


def authorize_scoped_dev_file(
    path: Path | str,
    *,
    scope: ConsumedDevScope,
    manifest_path: Path | str | None = None,
    expected_sha256: str | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Pre-open partition authorization against an explicit ConsumedDevScope (ZERO I/O on deny)."""
    safe = assert_safe_dev_path(path)
    resolved_key = str(safe)
    mf_path = _manifest_path(manifest_path)
    is_default_mf = str(mf_path) == _lexical_normpath(DEFAULT_MANIFEST_PATH)
    manifest = load_dev_manifest(mf_path)
    entry = manifest.get(resolved_key)

    min_ts, max_ts, max_av = _validate_manifest_entry_pre_open(
        resolved_key,
        entry,
        is_default_manifest=is_default_mf,
        enforce_dev_24=True,
        strict_partition_avail_lt_wall=scope.strict_partition_avail_lt_wall,
        expected_sha256=expected_sha256,
    )
    assert entry is not None

    scope.assert_symbol_allowed(str(entry["symbol"]))
    max_tier_ceil = scope.max_authorized_tier_ceiling()
    if max_ts >= max_tier_ceil or max_av > max_tier_ceil:
        raise TierAccessError(
            f"Partition {resolved_key} exceeds scope ceiling {max_tier_ceil} "
            f"(max_ts={max_ts}, max_av={max_av})"
        )
    if not scope.allows_timestamp_interval(min_ts, max_ts):
        raise TierAccessError(
            f"Partition {resolved_key} [{min_ts}, {max_ts}] falls outside authorized "
            f"scope tiers {scope.tiers}"
        )
    if max_ts < scope.start_ms or min_ts >= scope.end_ms:
        raise ScopeAuthorizationError(
            f"Partition {resolved_key} [{min_ts}, {max_ts}] disjoint from scope "
            f"[{scope.start_ms}, {scope.end_ms})"
        )

    _verify_authorized_file_on_disk(
        safe,
        resolved_key,
        entry,
        is_default_manifest=is_default_mf,
        expected_sha256=expected_sha256,
    )
    return safe, entry


def build_dev_file_manifest(
    candidates: Iterable[dict[str, Any]],
    *,
    output_path: Path | str | None = None,
    strict: bool = True,
    strict_available_lt_wall: bool = True,
) -> dict[str, Any]:
    """Offline helper: scan pre-cutoff DEV candidate dicts and emit trusted dev_file_manifest.json.

    Each candidate dict requires: path, root_id, dataset, symbol, period, market_type, frame.
    Unconditionally fails closed (raises HoldoutBoundaryError if strict=True, else marks
    status='rejected_cutoff') whenever max_ts_ms >= DEV_CUTOFF_MS or max_available_ms >= DEV_CUTOFF_MS.
    """
    _ = strict_available_lt_wall
    files: dict[str, dict[str, Any]] = {}
    authorized, rejected = 0, 0
    for spec in candidates:
        safe = assert_safe_dev_path(spec["path"])
        resolved = Path(os.path.realpath(str(safe)))
        _check_lexical(str(resolved))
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
        offset = _avail_offset_ms(dataset, frame)
        min_av = (
            int(pc.min(tbl["available_ms"]).as_py())
            if has_avail
            else min_ts + offset
        )
        max_av = (
            int(pc.max(tbl["available_ms"]).as_py())
            if has_avail
            else max_ts + offset
        )
        tier_label = _classify_tier(min_ts, max_ts, max_av)
        wall_fail = (
            tier_label == "blocked_holdout"
            or min_av >= DEV_CUTOFF_MS
            or max_av >= DEV_CUTOFF_MS
        )
        status = "rejected_cutoff" if wall_fail else "authorized"
        if status != "authorized":
            rejected += 1
            if strict:
                raise HoldoutBoundaryError(
                    f"Refusing to authorize {resolved}: max_ts_ms={max_ts}, "
                    f"min_available_ms={min_av}, max_available_ms={max_av}"
                )
        else:
            authorized += 1
        files[str(resolved)] = {
            "root_id": str(spec["root_id"]),
            "dataset": dataset,
            "symbol": str(spec["symbol"]),
            "period": str(spec["period"]),
            "market_type": str(spec.get("market_type", "perp")),
            "frame": frame,
            "ts_col": ts_col,
            "has_avail": has_avail,
            "min_ts_ms": min_ts,
            "max_ts_ms": max_ts,
            "min_available_ms": min_av,
            "max_available_ms": max_av,
            "tier": tier_label,
            "row_count": n_rows,
            "size_bytes": int(resolved.stat().st_size),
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
        "max_ts_ms_authorized": max(
            (v["max_ts_ms"] for v in files.values() if v["status"] == "authorized"), default=None
        ),
        "max_available_ms_authorized": max(
            (v["max_available_ms"] for v in files.values() if v["status"] == "authorized"),
            default=None,
        ),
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
            lines.append(
                f"    {json.dumps(fk)}: {json.dumps(manifest['files'][fk], separators=(',', ':'))}{comma}"
            )
        lines.append("  }\n}")
        out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return manifest
